"""T24: recompute a sampled slot locally and preserve worker attribution."""
import dataclasses
import hashlib

import pytest

from hera.artifacts import index
from hera.dacp import checkpoints, localrun, records, rounds, seeds, tensorfile
from hera.dacp import store as dstore
from hera.store import db
from test_dacp_localrun import local_cfg
from test_dacp_round_dispatch import certs, env, job_args, world  # noqa: F401 (fixtures)


def spot(driver):
    return driver.conn.execute("SELECT * FROM dacp_spot_checks").fetchone()


@pytest.mark.parametrize("world", [{"params": {"spot_num": 1, "spot_den": 1}}], indirect=True)
def test_honest_slot_matches_exactly_and_the_key_stays_local(world, monkeypatch):
    driver, _, _, _ = world
    draw = seeds.spot_draw

    def checked_draw(*args):
        assert driver.conn.execute("SELECT COUNT(*) FROM dacp_slots WHERE state IN ('ACCEPTED','REJECTED')").fetchone()[0] == 2
        return draw(*args)

    monkeypatch.setattr(seeds, "spot_draw", checked_draw)
    trained = driver.run_training(1)
    assert spot(driver) is None
    done = driver.finish_round(trained, local_cfg())
    assert done.state is rounds.RoundState.COMMITTED and not rounds.replaced(done)
    check = spot(driver)
    assert check["verdict"] == "ok" and check["rel_l2_e6"] == 0
    key = driver.job["spot_key"].encode("ascii")
    raw = bytes.fromhex(key.decode("ascii"))
    forbidden = {hashlib.sha256(data).hexdigest() for data in (key, raw)}
    transmitted = {row[0] for row in driver.conn.execute("SELECT payload_hash FROM transmissions")}
    assert not forbidden.intersection(transmitted)
    for path in driver.store.objects_dir.glob("*/*"):
        data = path.read_bytes()
        assert key not in data and raw not in data


def zero_out(driver, trained):
    for slot in trained.slots:
        row = driver.conn.execute("SELECT delta_hash, receipt_hash FROM dacp_slots "
                                  "WHERE slot=? AND state='DELIVERED'", (slot.slot,)).fetchone()
        shape = tensorfile.layout(driver.store.get(row[0]))
        delta = driver.store.put(tensorfile.encode(tensorfile.zeros_like(shape)))
        receipt = records.decode(driver.store.get(row[1]), kind="dacp/receipt")
        receipt_hash = driver.store.put(records.encode(dataclasses.replace(receipt, delta=delta)))
        for h in (delta, receipt_hash):
            index.record(driver.conn, driver.store, h, kind="worker-output", label="public", origin=f"worker:{slot.worker_id}")
        dstore.upsert_slot(driver.conn, driver.manifest.job_id, 0, 1, slot,
                           delta_hash=delta, receipt_hash=receipt_hash)


@pytest.mark.parametrize("world", [
    {"params": {"spot_num": 1, "spot_den": 1, "enforce": True}},
    {"params": {"spot_num": 1, "spot_den": 1, "enforce": False}},
    {"params": {"spot_num": 0, "spot_den": 1, "enforce": True}},
], indirect=True)
def test_zero_delta_is_replaced_only_when_spot_check_is_enforced(world):
    driver, _, _, _ = world
    trained = driver.run_training(1)
    zero_out(driver, trained)
    result = driver.finish_round(trained, local_cfg())
    assert result.state is rounds.RoundState.COMMITTED
    check = spot(driver)
    if not driver.manifest.spot_num:
        assert check is None and not rounds.replaced(result) and rounds.accepted(result) == [0, 1]
        return
    assert check["verdict"] == "mismatch" and check["rel_l2_e6"] > 0
    selected = check["slot"]
    if not driver.manifest.enforce:
        assert not rounds.replaced(result)
        assert result.slots[selected].reason == "spot"
        return
    assert rounds.replaced(result) == [selected]
    attempts = driver.conn.execute("SELECT state, reason, worker_id FROM dacp_slots WHERE slot=? AND attempt>0 "
                                   "ORDER BY attempt", (selected,)).fetchall()
    assert tuple(attempts[0])[:2] == ("REJECTED", "spot") and tuple(attempts[1]) == ("ACCEPTED", "spot", "local")
    checkpoint = checkpoints.load(driver.store, dstore.canonical_head(driver.conn, driver.manifest.job_id))
    assert checkpoint.accepted_slots == (0, 1) and checkpoint.rejected_slots == ()
    assert driver.conn.execute("SELECT COUNT(*) FROM task_events WHERE task_id=? AND kind='worker_outcome' "
                               "AND json_extract(detail_json, '$.outcome')='fault'", (driver.task_id,)).fetchone()[0] == 1


@pytest.mark.parametrize("world", [{"params": {"spot_num": 1, "spot_den": 1}}], indirect=True)
def test_unavailable_spot_check_records_no_delta(world, monkeypatch):
    driver, _, _, _ = world

    def unavailable(*args, **kwargs):
        raise localrun.LocalRunError("mock local trainer failure")

    monkeypatch.setattr(localrun, "recompute_slot", unavailable)
    result = driver.finish_round(driver.run_training(1), local_cfg())
    assert result.state is rounds.RoundState.COMMITTED and not rounds.replaced(result)
    assert spot(driver)["verdict"] == "unavailable" and spot(driver)["evaluator_delta"] is None


@pytest.mark.parametrize("world", [{"params": {"spot_num": 1, "spot_den": 1}}], indirect=True)
def test_spot_migration_preserves_an_existing_delta(world):
    driver, _, _, _ = world
    driver.finish_round(driver.run_training(1), local_cfg())
    before = tuple(spot(driver))
    assert before[4] is not None
    driver.conn.execute("PRAGMA user_version=15")
    db.migrate(driver.conn)
    assert tuple(spot(driver)) == before
    assert driver.conn.execute("PRAGMA foreign_key_check").fetchall() == []
