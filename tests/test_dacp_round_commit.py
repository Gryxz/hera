"""T23: verify, aggregate and commit outputs from fake workers."""
import array
import dataclasses
import hashlib
import json

import pytest

from hera.artifacts import index
from hera.dacp import aggregate, checkpoints, records, rounds, tensorfile
from hera.dacp import store as dstore
from hera.experiments import store as experiments
from test_dacp_localrun import local_cfg
from test_dacp_round_dispatch import certs, env, job_args, world  # noqa: F401 (fixtures)


def head(driver):
    digest = dstore.canonical_head(driver.conn, driver.manifest.job_id)
    return digest, checkpoints.load(driver.store, digest)


def test_honest_round_commits_with_complete_ledger(world):
    driver, _, _, _ = world
    genesis_hash, genesis = head(driver)
    result = driver.finish_round(driver.run_training(1), local_cfg())
    digest, checkpoint = head(driver)
    assert result.state is rounds.RoundState.COMMITTED
    assert checkpoint.predecessor == genesis_hash and checkpoint.steps_total == 2
    assert checkpoint.accepted_slots == (0, 1) and checkpoint.rejected_slots == ()
    report = records.decode(driver.store.get(checkpoint.eval_report), kind="dacp/eval-report")
    assert report.scores[1].probe_loss_e6 < report.scores[0].probe_loss_e6
    assert checkpoints.recompute(driver.store, driver.manifest, genesis, checkpoint)
    assert any(name == f"dacp:{driver.manifest.job_id}:head" for name, *_ in index.pins(driver.conn, digest))
    events = experiments.events(driver.conn, driver.job["experiment_id"])
    assert sum(event["type"] == "contribution" for event in events) == 2
    assert sum(event["type"] == "checkpoint" for event in events) == 1
    assert {json.loads(row["payload_json"])["name"] for row in events if row["type"] == "metric"} >= {
        "probe_loss_e6", "accepted", "rejected", "wire_bytes"}
    assert experiments.verify(driver.conn) == (True, None)


def test_rollback_preserves_the_head_and_resets_the_next_round(world, monkeypatch):
    driver, _, _, _ = world
    genesis_hash, genesis = head(driver)
    original = aggregate.aggregate_round

    def wrong_direction(theta, velocity, deltas, manifest):
        _, _, details = original(theta, velocity, deltas, manifest)
        return aggregate.sub(theta, aggregate.scale(deltas[min(deltas)], 10)), velocity, details

    monkeypatch.setattr(aggregate, "aggregate_round", wrong_direction)
    first = driver.finish_round(driver.run_training(1), local_cfg())
    assert first.state is rounds.RoundState.ROLLED_BACK
    assert head(driver) == (genesis_hash, genesis)
    monkeypatch.setattr(aggregate, "aggregate_round", original)
    second = driver.finish_round(driver.run_training(2), local_cfg())
    assert second.state is rounds.RoundState.COMMITTED
    _, checkpoint = head(driver)
    assert checkpoint.momentum_reset and checkpoints.recompute(driver.store, driver.manifest, genesis, checkpoint)


def test_nonfinite_delta_and_mismatched_receipt_are_rejected(world):
    driver, _, _, _ = world
    genesis_hash, genesis = head(driver)
    trained = driver.run_training(1)
    rows = driver.conn.execute("SELECT delta_hash, receipt_hash FROM dacp_slots "
                               "WHERE state='DELIVERED' ORDER BY slot").fetchall()
    tensors = tensorfile.decode(driver.store.get(rows[0][0]))[0]
    name = next(iter(tensors))
    shape, values = tensors[name]
    tensors[name] = (shape, array.array("f", [float("nan"), *values[1:]]))
    malformed = tensorfile.encode(tensors)
    digest = driver.store.put(malformed)
    assert digest == hashlib.sha256(malformed).hexdigest()
    index.record(driver.conn, driver.store, digest, kind="worker-output", label="public", origin="worker:pc-1")
    dstore.upsert_slot(driver.conn, driver.manifest.job_id, 0, 1, trained.slots[0], delta_hash=digest)
    dstore.upsert_slot(driver.conn, driver.manifest.job_id, 0, 1, trained.slots[1], receipt_hash=rows[0][1])
    result = driver.finish_round(trained, local_cfg())
    assert result.state is rounds.RoundState.ABANDONED
    assert [slot.reason for slot in result.slots] == ["finite", "receipt"]
    assert head(driver) == (genesis_hash, genesis)
    faults = driver.conn.execute("SELECT COUNT(*) FROM task_events WHERE task_id=? AND kind='worker_outcome' "
                                 "AND json_extract(detail_json, '$.outcome')='fault'", (driver.task_id,)).fetchone()[0]
    assert faults == 2


@pytest.mark.parametrize("world", [{"params": {"enforce": True}}, {"params": {"enforce": False}}], indirect=True)
def test_probe_checks_bad_direction_in_enforcement_and_calibration(world):
    driver, _, _, _ = world
    trained = driver.run_training(1)
    slot = trained.slots[0]
    row = driver.conn.execute("SELECT delta_hash, receipt_hash FROM dacp_slots "
                              "WHERE slot=0 AND state='DELIVERED'").fetchone()
    delta = aggregate.scale(tensorfile.decode(driver.store.get(row[0]))[0], -10)
    data = tensorfile.encode(delta)
    digest = driver.store.put(data)
    receipt = records.decode(driver.store.get(row[1]), kind="dacp/receipt")
    receipt_hash = driver.store.put(records.encode(dataclasses.replace(receipt, delta=digest)))
    for output in (digest, receipt_hash):
        index.record(driver.conn, driver.store, output, kind="worker-output", label="public", origin="worker:pc-1")
    dstore.upsert_slot(driver.conn, driver.manifest.job_id, 0, 1, slot, delta_hash=digest, receipt_hash=receipt_hash)
    done = driver.finish_round(trained, local_cfg())
    row = driver.conn.execute("SELECT would_reject, reason FROM dacp_slots WHERE slot=0 AND attempt=1").fetchone()
    assert row[0] == 1 and row[1] in ("probe", "canary")
    expected = rounds.SlotState.REJECTED if driver.manifest.enforce else rounds.SlotState.ACCEPTED
    assert done.slots[0].state is expected
