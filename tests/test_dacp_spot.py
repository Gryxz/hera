"""T24 spot checks through the coordinator and in-process fake workers."""
from __future__ import annotations

import hashlib
import json
import sqlite3

import pytest

from hera.artifacts import index, manifest
from hera.dacp import checkpoints, localrun, rounds, seeds, store as dstore, tensorfile
from hera.dacp.coordinator import RoundDriver
from hera.dhca import reliability
from hera.store import db
from test_dacp_job_create import JOB_ID, SPOT_KEY
from test_dacp_round_commit import LOCAL, fault, finish, head, slot_rows, start
from test_dacp_round_dispatch import TASK_ID, certs, world  # noqa: F401
from test_dacp_store import add_experiment


def spot(world):
    return world.conn.execute(
        "SELECT slot,evaluator_delta,rel_l2_e6,verdict FROM dacp_spot_checks WHERE job_id=? AND round=1",
        (JOB_ID,)).fetchone()


@pytest.fixture
def draw_first(monkeypatch):
    def draw(_key, _job_id, _round, candidates, _num, _den):
        assert 0 in candidates
        return 0

    monkeypatch.setattr(seeds, "spot_draw", draw)


def zero_delta(delta):
    return tensorfile.zeros_like(tuple((name, shape) for name, (shape, _) in delta.items()))


def fault_count(world):
    rows = world.conn.execute(
        "SELECT detail_json FROM task_events WHERE task_id=? AND kind=?",
        (TASK_ID, reliability.OUTCOME_KIND)).fetchall()
    return sum(json.loads(r[0])["outcome"] == reliability.FAULT for r in rows)


def test_draw_happens_after_collection(world, monkeypatch):
    driver = start(world, monkeypatch, spot_num=1, spot_den=1)
    original = seeds.spot_draw
    calls = []

    def draw(key, job_id, round_no, eligible, num, den):
        stored = dstore.load_round(world.conn, job_id, 0, round_no)
        assert stored.state is rounds.RoundState.SCREENING
        assert {s.state for s in stored.slots} <= {rounds.SlotState.ACCEPTED, rounds.SlotState.REJECTED,
                                                  rounds.SlotState.DROPPED}
        assert list(eligible) == [0, 1]
        calls.append(round_no)
        return original(key, job_id, round_no, eligible, num, den)

    monkeypatch.setattr(seeds, "spot_draw", draw)
    assert finish(driver).state is rounds.RoundState.COMMITTED
    assert calls == [1]


def test_honest_slot_passes_with_zero_rel_l2_after_recreating_driver(world, monkeypatch, draw_first):
    driver = start(world, monkeypatch, spot_num=1, spot_den=1)
    driver.run_training(1)
    bridge = world.bridges["pc-1"]
    training = [world.spec_for("pc-1", offer) for offer in bridge.requests if offer.KIND == "offer"]
    sent_tree = next(spec.inputs[0] for spec in training if spec.params["entry"] == "train")
    result = next(reply for reply in bridge.replies if reply.KIND == "result/reply" and len(reply.outputs) == 5)
    assert result.output_manifest_hash != sent_tree
    assert world.objects.get(sent_tree) == bridge.svc.store.get(sent_tree)
    original = localrun.recompute_slot
    seen = []

    def capture(conn, store, gateway, round_tree_id, cfg, *, work_root):
        seen.append(round_tree_id)
        paths = {entry["path"] for entry in manifest.load_tree(store, round_tree_id)}
        assert paths == {"job.json", "round.json", "state.hdt", "a.hdt", "shard.tok"}
        return original(conn, store, gateway, round_tree_id, cfg, work_root=work_root)

    monkeypatch.setattr(localrun, "recompute_slot", capture)
    fresh = RoundDriver(world.conn, world.objects, world.gateway, world.dispatcher, world.job_hash,
                        clock_ms=world.clock, wall=driver.wall, backend_for=driver.backend_for)
    persisted = dstore.load_round(world.conn, JOB_ID, 0, 1)
    final = fresh.finish_round(persisted, LOCAL)
    assert final.state is rounds.RoundState.COMMITTED
    assert seen == [sent_tree]
    measured = spot(world)
    assert (measured["slot"], measured["rel_l2_e6"], measured["verdict"]) == (0, 0, "ok")
    assert measured["evaluator_delta"] == slot_rows(world)[0]["delta_hash"]
    assert index.get(world.conn, measured["evaluator_delta"])["origin"] == "worker:pc-1"
    assert fault_count(world) == 0


def test_lazy_zero_delta_is_caught_when_drawn(world, monkeypatch, draw_first):
    driver = start(world, monkeypatch, spot_num=1, spot_den=1)
    _, base = head(world)
    fault(world, monkeypatch, "pc-1", zero_delta)
    final = finish(driver)
    assert final.state is rounds.RoundState.COMMITTED and rounds.replaced(final) == [0]
    old = world.conn.execute(
        "SELECT state,reason,delta_hash FROM dacp_slots WHERE job_id=? AND round=1 AND slot=0 AND attempt=1",
        (JOB_ID,)).fetchone()
    measured = spot(world)
    assert (old["state"], old["reason"]) == ("REJECTED", "spot")
    assert measured["verdict"] == "spot" and measured["rel_l2_e6"] > 0
    assert measured["evaluator_delta"] != old["delta_hash"]
    assert slot_rows(world)[0]["delta_hash"] == measured["evaluator_delta"]
    assert slot_rows(world)[0]["lease_job_id"] is None
    assert index.get(world.conn, measured["evaluator_delta"])["origin"] in ("local:dacp", "worker:pc-2")
    _, accepted = head(world)
    assert accepted.accepted_slots == (0, 1) and accepted.rejected_slots == ()
    bundle = checkpoints.bundle_decode(tensorfile.decode(world.objects.get(accepted.bundle))[0])
    assert bundle[0] == tensorfile.decode(world.objects.get(measured["evaluator_delta"]))[0]
    assert checkpoints.recompute(world.objects, driver.manifest, base, accepted)
    assert fault_count(world) == 1


def test_lazy_zero_delta_passes_the_probe_alone(world, monkeypatch):
    driver = start(world, monkeypatch, spot_num=0)
    fault(world, monkeypatch, "pc-1", zero_delta)
    final = finish(driver)
    assert final.state is rounds.RoundState.COMMITTED
    assert final.slots[0].worker_id == "pc-1" and final.slots[0].state is rounds.SlotState.ACCEPTED
    assert spot(world) is None and fault_count(world) == 0


def test_calibration_records_spot_mismatch_without_replacing(world, monkeypatch, draw_first):
    driver = start(world, monkeypatch, spot_num=1, spot_den=1, enforce=False)
    fault(world, monkeypatch, "pc-1", zero_delta)
    final = finish(driver)
    assert final.state is rounds.RoundState.COMMITTED and not rounds.replaced(final)
    slot = slot_rows(world)[0]
    assert slot["worker_id"] == "pc-1" and slot["state"] == "ACCEPTED" and slot["would_reject"] == 1
    assert slot["reason"] == "spot"
    assert spot(world)["verdict"] == "spot" and spot(world)["evaluator_delta"] != slot["delta_hash"]
    assert fault_count(world) == 0


def test_recompute_unavailable_has_no_evaluator_delta_and_retains_worker(world, monkeypatch, draw_first):
    def unavailable(*args, **kwargs):
        raise localrun.LocalRunError("invented local failure")

    monkeypatch.setattr(localrun, "recompute_slot", unavailable)
    driver = start(world, monkeypatch, spot_num=1, spot_den=1)
    final = finish(driver)
    assert final.state is rounds.RoundState.COMMITTED and not rounds.replaced(final)
    assert final.slots[0].worker_id == "pc-1" and final.slots[0].state is rounds.SlotState.ACCEPTED
    assert tuple(spot(world)) == (0, None, None, "unavailable")
    assert fault_count(world) == 0


def test_spot_key_never_leaves(world, monkeypatch):
    driver = start(world, monkeypatch, spot_num=1, spot_den=1)
    assert finish(driver).state is rounds.RoundState.COMMITTED and spot(world) is not None
    texts = bytes.fromhex(SPOT_KEY), SPOT_KEY.encode("ascii")
    payload_hashes = {hashlib.sha256(value).hexdigest() for value in texts}
    assert not payload_hashes.intersection(r[0] for r in world.conn.execute("SELECT payload_hash FROM transmissions"))
    for row in world.conn.execute("SELECT hash FROM artifacts"):
        data = world.objects.get(row[0])
        assert not any(value in data for value in texts)


def test_v15_migration_preserves_measured_spots_and_guards_unavailable(tmp_path, monkeypatch, world):
    path = tmp_path / "spot-v15.sqlite"
    run_script = db._run_script

    def scripts_through_v15(conn, sql):
        if "PRAGMA user_version=16" not in sql:
            run_script(conn, sql)

    with monkeypatch.context() as m:
        m.setattr(db, "_run_script", scripts_through_v15)
        old = db.connect(path)
    assert old.execute("PRAGMA user_version").fetchone()[0] == 15
    config = world.objects.put(b"invented fixture config")
    delta = world.objects.put(b"invented measured delta")
    index.record(old, world.objects, config, kind="config", label="public", origin="local:test")
    index.record(old, world.objects, delta, kind="checkpoint", label="public", origin="local:test")
    exp = add_experiment(old, config)
    dstore.insert_job(old, job_id=JOB_ID, manifest_hash=config, experiment_id=exp, task_id=TASK_ID,
                      spot_key=SPOT_KEY, at=1.0)
    dstore.insert_spot_check(old, JOB_ID, 0, 1, 0, delta, 3, "ok")
    measured = tuple(old.execute("SELECT * FROM dacp_spot_checks").fetchone())
    old.close()

    current = db.connect(path)
    try:
        assert current.execute("PRAGMA user_version").fetchone()[0] == 16
        assert tuple(current.execute("SELECT * FROM dacp_spot_checks").fetchone()) == measured
        dstore.insert_spot_check(current, JOB_ID, 0, 2, 1, None, None, "unavailable")
        assert not current.execute("PRAGMA foreign_key_check").fetchall()
        with pytest.raises(sqlite3.IntegrityError):
            dstore.insert_spot_check(current, JOB_ID, 0, 3, 1, None, None, "ok")
        with pytest.raises(sqlite3.IntegrityError):
            dstore.insert_spot_check(current, JOB_ID, 0, 3, 1, "f" * 64, 3, "ok")
        with pytest.raises(sqlite3.IntegrityError):
            current.execute("UPDATE dacp_spot_checks SET verdict='ok' WHERE round=2")
        with pytest.raises(sqlite3.IntegrityError):
            current.execute("DELETE FROM dacp_spot_checks WHERE round=2")
        with pytest.raises(sqlite3.IntegrityError):
            current.execute("INSERT OR REPLACE INTO dacp_spot_checks SELECT * FROM dacp_spot_checks WHERE round=2")
    finally:
        current.close()
