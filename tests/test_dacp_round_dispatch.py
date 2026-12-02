"""T22 round dispatch through the real coordinator gateway and in-process fake trainers."""
import dataclasses
import json

import pytest

from hera.artifacts import index, manifest
from hera.dacp import checkpoints, coordinator, records, rounds, seeds, tensorfile
from hera.dacp import store as dstore
from hera.dhca import dispatch, protocol as P
from hera.privacy.labels import LabelStore
from hera.types import RepoClass
from test_dacp_job_create import job_args, put  # noqa: F401 (fixture)
from test_dacp_labels import env  # noqa: F401 (fixture)
from test_dhca_dispatch import FAST, Coord, FakeClock, Router, service
from test_dhca_transfer import Bridge
from test_gateway_worker import certs  # noqa: F401 (fixture)


@pytest.fixture
def world(conn, certs, env, job_args, tmp_path, request, hera_home):  # noqa: F811
    options = getattr(request, "param", {})
    count = options if isinstance(options, int) else options.get("workers", 2)
    workers = tuple(f"pc-{i + 1}" for i in range(count))
    services = {wid: service(tmp_path, wid, train_enabled=True, train_backends=("fake",),
                             models_root=str(tmp_path / wid / "models"), control_dir=str(tmp_path / wid / "control"))
                for wid in workers}
    bridges = {wid: Bridge(services[wid]) for wid in workers}
    cloud = Coord(conn, certs, tmp_path, Router({f"{wid}.lan.invented": bridge for wid, bridge in bridges.items()}),
                  workers=workers)
    cloud.store = env[1]
    weights = tmp_path / "base"
    weights.mkdir()
    (weights / "weights").write_bytes(b"local-only base weights")
    weight_hash = put(env, b"local-only base weights", kind="weights")
    base_model = put(env, env[1].get(env[1].put_tree(weights)), kind="weights")
    examples = tuple(tensorfile.Example(100 + i, i % 2, (i + 10,)) for i in range(16))
    train = put(env, tensorfile.encode_tokens({"train": examples}))
    params = dict(job_args["params"], slots=2, min_accept=1, round_deadline_ms=30_000, spot_num=0)
    if isinstance(options, dict):
        params.update(options.get("params", {}))
    job_hash = coordinator.create_job(conn, cloud.store, cloud.gw, **dict(
        job_args, participants=workers, mirrors=(), base_model=base_model, train_set=train, params=params))
    clock = FakeClock()
    cfg = dataclasses.replace(FAST, max_lease_total_ms=30_000, max_attempts=1)
    dispatcher = dispatch.Dispatcher(conn, cloud.gw, cloud.store, clock_ms=clock, sleep=clock.sleep,
                                     wall=lambda: 1_999_999_999.0, lease_config=cfg,
                                     staging_dir=tmp_path / "staging")
    driver = coordinator.RoundDriver(conn, cloud.store, cloud.gw, dispatcher, job_hash, clock_ms=clock,
                                     wall=lambda: 1_999_999_999.0, backend_for=dict.fromkeys(workers, "fake"))
    yield driver, bridges, examples, {base_model, weight_hash}
    for svc in services.values():
        svc.wait_idle(10)


def test_two_workers_deliver_and_only_public_inputs_are_sent(world):
    driver, bridges, _, excluded = world
    result = driver.run_training(1)
    assert result.state == rounds.RoundState.SCREENING
    assert [slot.state for slot in result.slots] == [rounds.SlotState.DELIVERED] * 2
    assert [slot.worker_id for slot in result.slots] == ["pc-1", "pc-2"]
    rows = driver.conn.execute("SELECT delta_hash, receipt_hash, worker_id FROM dacp_slots "
                               "WHERE state='DELIVERED' ORDER BY slot").fetchall()
    assert len(rows) == 2
    origins = {f"worker:{worker}" for _, _, worker in rows}
    for delta, receipt, worker in rows:
        assert index.get(driver.conn, delta)["origin"] in origins  # identical deltas share a store entry
        assert index.get(driver.conn, receipt)["origin"] == f"worker:{worker}"
        assert index.label_of(driver.conn, delta) is RepoClass.PUBLIC
        assert records.decode(driver.store.get(receipt), kind="dacp/receipt").delta == delta
    for bridge in bridges.values():
        assert all(not (set(getattr(req, "hashes", ())) | {getattr(req, "hash", None)}) & excluded
                   for req in bridge.requests if req.KIND in ("blob/has", "blob/put"))
    logs = driver.conn.execute("SELECT artefacts_json FROM transmissions WHERE task_id=? AND decision='sent'",
                               (driver.task_id,)).fetchall()
    assert logs
    label_store = LabelStore(driver.conn)
    assert all(label["repo_class"] == "public" and label_store.get(label["id"]).repo_class is RepoClass.PUBLIC
               for (encoded,) in logs for label in json.loads(encoded))


def test_slot_contains_only_its_seeded_window(world):
    driver, _, examples, excluded = world
    head_hash = dstore.canonical_head(driver.conn, driver.manifest.job_id)
    head = checkpoints.load(driver.store, head_hash)
    slot = rounds.Slot(1, rounds.SlotState.OPEN, worker_id="pc-2")
    job, spec_hash, tree = driver.build_slot(1, slot, 1, head, head_hash)
    assert job.pin_worker == "pc-2" and not (set(job.uploads) & excluded)
    entries = {e["path"]: e["sha256"] for e in manifest.load_tree(driver.store, tree)}
    shard = tensorfile.decode_tokens(driver.store.get(entries["shard.tok"]))[0]["train"]
    window = seeds.slot_window(bytes.fromhex(driver.manifest.seed), len(examples), round=1, slot=1, slots=2,
                               steps_h=driver.manifest.steps_h, batch=driver.manifest.batch)
    assert [item.tokens for item in shard] == [examples[i].tokens for i in window]
    assert records.decode(driver.store.get(spec_hash), kind="dacp/round").shard == entries["shard.tok"]


def test_worker_without_preflight_is_not_assigned(world, monkeypatch):
    driver, _, _, _ = world
    preflight = driver.preflight
    monkeypatch.setattr(driver, "preflight", lambda worker_id: None if worker_id == "pc-1" else preflight(worker_id))
    result = driver.run_training(1)
    assert [slot.state for slot in result.slots] == [rounds.SlotState.DELIVERED, rounds.SlotState.DROPPED]
    assert result.slots[0].worker_id == "pc-2"


def test_result_arriving_at_the_round_deadline_is_not_delivered(world, monkeypatch):
    driver, bridges, _, _ = world
    advance = driver.dispatcher.advance

    def crosses_deadline(run):
        outcome = advance(run)
        if len(run.job.expect_sizes) == 2 and isinstance(outcome, dispatch.JobOutcome):
            driver.clock_ms.t += driver.manifest.round_deadline_ms
        return outcome

    monkeypatch.setattr(driver.dispatcher, "advance", crosses_deadline)
    result = driver.run_training(1)
    assert all(slot.state is rounds.SlotState.DROPPED for slot in result.slots)
    assert driver.conn.execute("SELECT COUNT(*) FROM dacp_slots WHERE delta_hash IS NOT NULL").fetchone()[0] == 0
    assert any(msg.KIND == "release" and msg.job_id == result.slots[1].lease_job_id
               for msg in bridges["pc-2"].requests)


@pytest.mark.parametrize("world", [3], indirect=True)
@pytest.mark.parametrize("failure", ["busy", "lost"])
def test_failed_slot_moves_to_the_next_available_worker(world, failure):
    driver, bridges, _, _ = world
    assert all(driver.preflight(worker) is not None for worker in bridges)
    if failure == "busy":
        bridges["pc-1"].svc.eligible = lambda: False
    else:
        def unreachable(message):
            if message.KIND == "poll":
                raise ConnectionResetError("worker disconnected")
        bridges["pc-1"].before = unreachable
    result = driver.run_training(1)
    assert [slot.state for slot in result.slots] == [rounds.SlotState.DELIVERED] * 2
    assert [slot.worker_id for slot in result.slots] == ["pc-3", "pc-2"]
    assert result.slots[0].excluded == ("pc-1",)
    if failure == "lost":
        losses = driver.conn.execute(
            "SELECT COUNT(*) FROM task_events WHERE task_id=? AND kind='worker_outcome' "
            "AND json_extract(detail_json, '$.worker_id')='pc-1' AND json_extract(detail_json, '$.outcome')='lost'",
            (driver.task_id,)).fetchone()[0]
        assert losses == 1


def test_oversized_delta_is_not_downloaded(world):
    driver, bridges, _, _ = world
    assert all(driver.preflight(worker) is not None for worker in bridges)
    incorrect = set()

    def wrong_size(request, raw):
        if request.KIND != "result":
            return raw
        reply, _ = P.unframe(raw)
        if reply.status != "ok":
            return raw
        entries = list(reply.outputs)
        delta = entries[3]
        incorrect.add(delta.hash)
        entries[3] = dataclasses.replace(delta, size=delta.size + 1)
        return P.frame(P.encode(dataclasses.replace(reply, outputs=tuple(entries))))

    bridge = bridges["pc-1"]
    bridge.rewrite = wrong_size
    result = driver.run_training(1)
    assert result.slots[0].state is rounds.SlotState.DROPPED
    assert incorrect and all(req.hash not in incorrect for req in bridge.requests if req.KIND == "blob/get")
