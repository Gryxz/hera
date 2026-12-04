"""T22 round dispatch using the real gateway, dispatcher and in-process fake trainers."""
from __future__ import annotations

import dataclasses
import json

import pytest

from hera.artifacts import index, manifest
from hera.dacp import checkpoints, labels as dacp_labels, records, rounds, seeds, store as dstore, tensorfile
from hera.dhca import protocol as P
from hera.dhca import reliability
from hera.inference import parse_job_spec
from hera.privacy.gateway import Destination, Gateway
from hera.privacy.grants import GrantStore
from hera.privacy.labels import LabelStore
from hera.privacy.scanners import BLOCKING, default_scanners
from hera.types import RepoClass
from hera.worker.server import local_probe
from test_dacp_job_create import JOB_ID, SEED, World
from test_dacp_worker import service
from test_dhca_dispatch import FAST, NOW, FakeClock, Router, _SERVICES, add_worker
from test_dhca_transfer import Bridge
from test_gateway_worker import LAN, certs, endpoint  # noqa: F401

WORKERS = ("pc-1", "pc-2", "pc-3")
TASK_ID = "dacp-" + JOB_ID


class RoundWorld(World):
    def __init__(self, conn, tmp_path, certs):
        super().__init__(conn, tmp_path)
        self.tmp = tmp_path
        self.clock = FakeClock()
        models = tmp_path / "base"
        models.mkdir()
        (models / "weights").write_bytes(b"invented offline weights")
        self.base_hash = self.artifact("base tree", kind="weights",
                                       data=self.objects.get(self.objects.put_tree(models)))
        self.base_members = {row["sha256"] for row in manifest.load_tree(self.objects, self.base_hash)}
        self.bridges = {}
        destinations = {}
        for worker in WORKERS:
            root = tmp_path / worker
            root.mkdir()
            def probe(worker_id=worker):
                return dataclasses.replace(local_probe(worker_id, 'bwrap', sandbox_ok=True),
                                           total_ram_bytes=16 * 2 ** 30, free_ram_bytes_at_probe=8 * 2 ** 30)

            svc = service(root, worker_id=worker, probe=probe)
            (root / "models" / self.base_hash).mkdir()
            self.bridges[worker] = Bridge(svc)
            _SERVICES.add(svc)
            url = f"https://{worker}.lan.invented:8443/v1/dhca"
            destinations[worker] = Destination(worker, url, worker=endpoint(certs))
            add_worker(conn, worker, url)
        self.router = Router({f"{worker}.lan.invented": bridge for worker, bridge in self.bridges.items()})
        self.gateway = Gateway(conn, LabelStore(conn), GrantStore(conn), destinations,
                               scanners=default_scanners(), blocking=BLOCKING, resolver=lambda *_: [LAN],
                               worker_connector=self.router, clock=lambda: NOW)

    def driver(self, *, participants=WORKERS[:2], deadline=10_000):
        from hera.dacp.coordinator import RoundDriver
        from hera.dhca.dispatch import Dispatcher

        self.job_hash = self.create(params=self.params(slots=2, steps_h=2, min_steps=1,
                                                       batch=2, round_deadline_ms=deadline),
                                    base_model=self.base_hash, participants=participants)
        self.dispatcher = Dispatcher(
            self.conn, self.gateway, self.objects, clock_ms=self.clock, wall=lambda: NOW,
            sleep=self.clock.sleep, staging_dir=self.tmp / "staging",
            lease_config=dataclasses.replace(FAST, ttl_ms=1_000, max_lease_total_ms=deadline, max_attempts=1))
        return RoundDriver(self.conn, self.objects, self.gateway, self.dispatcher, self.job_hash,
                           clock_ms=self.clock, wall=lambda: NOW,
                           backend_for=dict.fromkeys(participants, "fake"))

    def spec_for(self, worker, message):
        return parse_job_spec(self.bridges[worker].svc.store.get(message.job_spec_hash))

    def delivered(self):
        return self.conn.execute(
            "SELECT slot,worker_id,round_spec,delta_hash,receipt_hash,lease_job_id FROM dacp_slots "
            "WHERE job_id=? AND state='DELIVERED' ORDER BY slot", (JOB_ID,)).fetchall()


@pytest.fixture
def world(conn, tmp_path, certs):
    w = RoundWorld(conn, tmp_path, certs)
    yield w
    for bridge in w.bridges.values():
        assert bridge.svc.wait_idle(10)


def test_round_with_two_honest_workers_delivers_two_slots(world):
    driver = world.driver()
    done = driver.run_training(1)
    assert done.state == rounds.RoundState.SCREENING
    assert [s.state for s in done.slots] == [rounds.SlotState.DELIVERED] * 2, done
    assert dstore.load_round(world.conn, JOB_ID, 0, 1).state == rounds.RoundState.SCREENING
    delivered = world.delivered()
    assert [row["worker_id"] for row in delivered] == list(WORKERS[:2])
    for row in delivered:
        delta = index.get(world.conn, row["delta_hash"])
        assert delta["kind"] == "worker-output" and delta["label"] == "public"
        assert delta["origin"] in ("worker:pc-1", "worker:pc-2")
        receipt = records.decode(world.objects.get(row["receipt_hash"]), kind="dacp/receipt")
        assert receipt.delta == row["delta_hash"] and receipt.round_spec == row["round_spec"]


def test_slot_data_is_the_seeded_window(world):
    driver = world.driver()
    driver.run_training(1)
    job = records.decode(world.objects.get(world.job_hash), kind="dacp/job")
    train = tensorfile.decode_tokens(world.objects.get(job.train_set))[0]["train"]
    delivered = world.delivered()
    assert len(delivered) == 2
    for row in delivered:
        spec = records.decode(world.objects.get(row["round_spec"]), kind="dacp/round")
        worker_store = world.bridges[row["worker_id"]].svc.store
        shard = tensorfile.decode_tokens(worker_store.get(spec.shard))[0]["train"]
        expected = seeds.slot_window(bytes.fromhex(SEED), len(train), round=1, slot=row["slot"],
                                     slots=2, steps_h=2, batch=2)
        assert shard == tensorfile.select(train, sorted(expected))
        assert spec.steps_h == job.steps_h and spec.attempt == 0


def test_worker_dies_mid_round_slot_is_reopened_for_another_worker(world):
    driver = world.driver(participants=WORKERS)
    first = world.bridges["pc-1"]

    def die_on_train_poll(msg):
        if msg.KIND == "poll" and any(
                offer.job_id == msg.job_id and world.spec_for("pc-1", offer).params["entry"] == "train"
                for offer in first.requests if offer.KIND == "offer"):
            first.after = None
            world.router.dead.add("pc-1.lan.invented")
            raise ConnectionResetError("invented worker death")

    first.after = die_on_train_poll
    driver.run_training(1)
    assert [(r["slot"], r["worker_id"]) for r in world.delivered()] == [(0, "pc-3"), (1, "pc-2")]
    old_attempt = world.conn.execute(
        "SELECT state, reason FROM dacp_slots WHERE job_id=? AND round=1 AND slot=0 AND attempt=1", (JOB_ID,)).fetchone()
    assert tuple(old_attempt) == ("OPEN", "expired")
    details = [json.loads(row[0]) for row in world.conn.execute(
        "SELECT detail_json FROM task_events WHERE task_id=? AND kind=?", (TASK_ID, reliability.OUTCOME_KIND))]
    assert sum(r["outcome"] == reliability.LOST and r["worker_id"] == "pc-1" for r in details) == 1


def test_deadline_drops_a_slow_slot_and_releases_its_lease(world):
    driver = world.driver(deadline=1_000)
    slow = world.bridges["pc-1"]

    def keep_running(msg, out):
        if msg.KIND == "poll" and any(
                offer.job_id == msg.job_id and world.spec_for("pc-1", offer).params["entry"] == "train"
                for offer in slow.requests if offer.KIND == "offer"):
            reply = P.unframe(out)[0]
            return P.frame(P.encode(dataclasses.replace(reply, status="running", reason="none")))
        return out

    slow.rewrite = keep_running
    done = driver.run_training(1)
    assert done.state == rounds.RoundState.SCREENING
    assert done.slots[0].state == rounds.SlotState.DROPPED
    releases = [r for r in slow.requests if r.KIND == "release" and r.job_id == done.slots[0].lease_job_id]
    assert len(releases) == 1


def test_worker_without_preflight_gets_no_slot(world):
    driver = world.driver(participants=WORKERS)
    (world.tmp / "pc-1" / "models" / world.base_hash).rmdir()
    driver.run_training(1)
    assert [r["worker_id"] for r in world.delivered()] == ["pc-2", "pc-3"]
    offers = [r for r in world.bridges["pc-1"].requests if r.KIND == "offer"]
    assert [world.spec_for("pc-1", r).params["entry"] for r in offers] == ["preflight"]


def test_busy_worker_slot_goes_to_the_next_worker(world):
    driver = world.driver(participants=WORKERS)
    world.bridges["pc-1"].svc.eligible = lambda: False
    driver.run_training(1)
    assert {r["worker_id"] for r in world.delivered()} == {"pc-2", "pc-3"}
    assert any(r.KIND == "offer/reply" and r.status == "busy" for r in world.bridges["pc-1"].replies)


def test_oversized_delta_is_a_mismatch_before_download(world):
    driver = world.driver()
    bridge = world.bridges["pc-1"]
    delta_hashes = []

    def alter_size(msg, out):
        reply = P.unframe(out)[0]
        if not isinstance(reply, P.ResultReply) or len(reply.outputs) != 5:
            return out
        delta = reply.outputs[3]
        delta_hashes.append(delta.hash)
        changed = dataclasses.replace(delta, size=delta.size + 50_000)
        return P.frame(P.encode(dataclasses.replace(reply, outputs=(*reply.outputs[:3], changed, *reply.outputs[4:]))))

    bridge.rewrite = alter_size
    driver.run_training(1)
    assert delta_hashes
    assert all(r.hash not in delta_hashes for r in bridge.requests if r.KIND == "blob/get")
    assert not any(r["worker_id"] == "pc-1" for r in world.delivered())


def test_only_public_artifacts_are_sent(world):
    driver = world.driver()
    driver.run_training(1)
    rows = world.conn.execute(
        "SELECT task_id,artefacts_json FROM transmissions WHERE decision='sent'").fetchall()
    assert any(row["task_id"] == TASK_ID for row in rows)
    labels = LabelStore(world.conn)
    for row in rows:
        for artefact in json.loads(row["artefacts_json"]):
            assert artefact["repo_class"] == "public"
            assert labels.get(artefact["id"]).repo_class is RepoClass.PUBLIC


def test_the_base_model_is_never_uploaded(world, monkeypatch):
    driver = world.driver()
    uploads = []
    start = world.dispatcher.start

    def capture(job):
        uploads.extend(job.uploads)
        return start(job)

    monkeypatch.setattr(world.dispatcher, "start", capture)
    driver.run_training(1)
    excluded = world.base_members | {world.base_hash}
    assert uploads and excluded.isdisjoint(uploads)
    messages = [m for bridge in world.bridges.values() for m in bridge.requests if m.KIND in ("blob/put", "blob/has")]
    assert messages and excluded.isdisjoint(m.hash for m in messages)


@pytest.mark.parametrize("exhaust", [False, True])
def test_tree_scan_refusal_retries_round_spec_salt_and_fails_closed(world, monkeypatch, exhaust):
    driver = world.driver()
    head_hash = dstore.canonical_head(world.conn, JOB_ID)
    head = checkpoints.load(world.objects, head_hash)
    seen = []
    scan = dacp_labels.scan

    def reject_tree(conn, store, gateway, content_hash):
        data = store.get(content_hash)
        if data.startswith(b'{"entries":'):
            entries = {e["path"]: e["sha256"] for e in manifest.parse_manifest(data)}
            if "round.json" in entries:
                spec = records.decode(store.get(entries["round.json"]), kind="dacp/round")
                seen.append((spec.salt, content_hash))
                if exhaust or len(seen) == 1:
                    raise dacp_labels.Unsendable(content_hash)
        return scan(conn, store, gateway, content_hash)

    monkeypatch.setattr(dacp_labels, "scan", reject_tree)
    slot = rounds.Slot(0, rounds.SlotState.OPEN, worker_id="pc-1")
    if exhaust:
        with pytest.raises(dacp_labels.Unsendable):
            driver.build_slot(1, slot, 0, head, head_hash)
        assert len(seen) == 64
    else:
        job, spec_hash, tree_hash = driver.build_slot(1, slot, 0, head, head_hash)
        assert len(seen) == 2 and seen[-1][1] == tree_hash
        assert spec_hash in job.uploads and tree_hash in job.uploads
        assert index.get(world.conn, tree_hash)["scanned_at"] is not None
    assert [s for s, _ in seen] == sorted({s for s, _ in seen})
    assert all(not bridge.requests for bridge in world.bridges.values())



def test_preflight_refuses_an_indexed_input_with_no_current_label(world):
    driver = world.driver()
    a_file = records.decode(world.objects.get(world.job_hash), kind="dacp/job").a_file
    assert index.get(world.conn, a_file)["scanned_at"] is not None
    world.conn.execute("DELETE FROM labels WHERE artefact_id=?", (index.label_id(a_file),))

    assert driver.preflight("pc-1") is None
    assert not world.bridges["pc-1"].requests


def test_round_deadline_refuses_a_late_dispatcher_acceptance(world, monkeypatch):
    from hera.dhca.dispatch import JobOutcome

    driver = world.driver(deadline=1_000)
    assert all(driver.preflight(worker) for worker in WORKERS[:2])
    original = world.dispatcher.advance

    def advance(run):
        result = original(run)
        if isinstance(result, JobOutcome) and result.state == "ACCEPTED":
            world.clock.t += 1_000
        return result

    monkeypatch.setattr(world.dispatcher, "advance", advance)
    done = driver.run_training(1)
    assert [s.state for s in done.slots] == [rounds.SlotState.DROPPED] * 2
    assert not world.delivered()


def test_preflight_refuses_a_job_whose_data_derives_from_worker_output(world):
    raw = world.objects.put(b"invented output")
    index.record(world.conn, world.objects, raw, kind="worker-output", label="public", origin="worker:pc-2")
    train, _ = tensorfile.decode_tokens(world.objects.get(world.inputs["train_set"]))
    world.inputs["train_set"] = dacp_labels.record_public(
        world.conn, world.objects, tensorfile.encode_tokens(train, salt=1), kind="dataset",
        parents=(index.label_id(raw),))
    driver = world.driver()

    assert driver.preflight("pc-1") is None
    assert not world.bridges["pc-1"].requests


def test_slot_refuses_an_unverified_checkpoint(world):
    driver = world.driver()
    genesis = dstore.canonical_head(world.conn, JOB_ID)
    head = dataclasses.replace(checkpoints.load(world.objects, genesis), coordinator_id="other")
    head_hash, head = dacp_labels.put_record(
        world.conn, world.objects, world.gateway, head, kind="checkpoint", parents=(index.label_id(genesis),))
    slot = rounds.Slot(0, rounds.SlotState.OPEN, worker_id="pc-1")

    with pytest.raises(ValueError, match="verified checkpoint"):
        driver.build_slot(1, slot, 0, head, head_hash)
    assert not world.bridges["pc-1"].requests
