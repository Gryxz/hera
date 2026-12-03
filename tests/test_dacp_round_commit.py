"""T23 screening, provenance and checkpoint commit through real fake-worker deliveries."""
from __future__ import annotations

from array import array
from dataclasses import replace
import hashlib
import json

import pytest

from hera.artifacts import index, manifest
from hera.dacp import aggregate, checkpoints, localrun, records, rounds, store as dstore, tensorfile
from hera.dacp.localrun import LocalConfig
from hera.dacp.trainer import fake_backend
from hera.dhca import reliability
from hera.experiments import records as experiment_records
from hera.experiments import store as experiment_store
from test_dacp_job_create import JOB_ID
from test_dacp_round_dispatch import certs, world  # noqa: F401


LOCAL = LocalConfig(backend="fake", gpu=None, model_dir=None, allow_unsandboxed=True)


def start(world, monkeypatch, **overrides):
    params = world.params
    monkeypatch.setattr(world, "params", lambda **kw: params(**(kw | overrides)))
    before = dstore.canonical_head(world.conn, JOB_ID)
    assert before is None
    return world.driver()


def finish(driver, round_no=1):
    return driver.finish_round(driver.run_training(round_no), LOCAL)


def experiment_id(world):
    return dstore.get_job(world.conn, JOB_ID)["experiment_id"]


def head(world):
    h = dstore.canonical_head(world.conn, JOB_ID)
    return h, checkpoints.load(world.objects, h)


def slot_rows(world, round_no=1):
    return world.conn.execute(
        "SELECT * FROM dacp_slots s WHERE job_id=? AND round=? AND attempt=("
        "SELECT MAX(t.attempt) FROM dacp_slots t WHERE t.job_id=s.job_id AND t.lineage=s.lineage "
        "AND t.round=s.round AND t.slot=s.slot) ORDER BY slot",
        (JOB_ID, round_no)).fetchall()


def fault(world, monkeypatch, worker_id, transform=None, *, replay=None):
    service = world.bridges[worker_id].svc
    original = service.runtime.run

    def changed(argv, **kwargs):
        result = original(argv, **kwargs)
        if "--entry" not in argv or argv[argv.index("--entry") + 1] != "train" or result["status"] != "ok":
            return result
        tree = world.tmp / f"rewritten-{worker_id}"
        service.store.materialize(result["output_manifest_hash"], tree)
        delta_path, receipt_path = tree / "out/delta.hdt", tree / "out/receipt.json"
        if replay is None:
            delta, _ = tensorfile.decode(delta_path.read_bytes())
            updated = tensorfile.encode(transform(delta))
            receipt = records.decode(receipt_path.read_bytes(), kind="dacp/receipt")
            delta_path.write_bytes(updated)
            receipt_path.write_bytes(records.encode(replace(receipt, delta=hashlib.sha256(updated).hexdigest())))
        else:
            delta_path.write_bytes(replay[0])
            receipt_path.write_bytes(replay[1])
        new_tree = service.store.put_tree(tree)
        entries = manifest.load_tree(service.store, new_tree)
        return dict(result, output_manifest_hash=new_tree,
                    outputs=[{"path": entry["path"], "hash": entry["sha256"], "size": entry["size"]}
                             for entry in entries])

    monkeypatch.setattr(service.runtime, "run", changed)


def nan_delta(tensors):
    damaged = {}
    for name, (shape, values) in tensors.items():
        damaged[name] = (shape, array("f", [float("nan"), *values[1:]]))
    return damaged


def test_honest_round_commits_and_loss_drops(world):
    driver = world.driver()
    before_hash, genesis = head(world)
    initial = tensorfile.decode(world.objects.get(genesis.state))[0]
    baseline = fake_backend.loss_e6(driver.manifest, initial)
    round_ = finish(driver)
    after_hash, after = head(world)
    assert round_.state is rounds.RoundState.COMMITTED
    assert after.predecessor == before_hash and after_hash != before_hash
    assert after.probe_loss_e6 < baseline
    assert after.steps_total == 2 * driver.manifest.steps_h
    assert index.pins(world.conn, after_hash)[0][0] == f"dacp:{JOB_ID}:head"


def test_identical_deltas_keep_per_worker_contributions(world):
    driver = world.driver()
    training = driver.run_training(1)
    delivered = world.delivered()
    assert len(delivered) == 2 and delivered[0]["delta_hash"] == delivered[1]["delta_hash"]

    final = driver.finish_round(training, LOCAL)
    assert final.state is rounds.RoundState.COMMITTED
    contributions = experiment_records.contributions(world.conn, experiment_id(world))
    assert len(contributions) == 2
    for slot, row in zip(delivered, contributions):
        assert (row["worker_id"], row["lease_id"], row["input_hash"]) == (
            slot["worker_id"], slot["lease_job_id"], slot["round_spec"])
        output = row["output_hash"]
        assert index.get(world.conn, output)["origin"] == f"worker:{slot['worker_id']}"
        if output != slot["delta_hash"]:
            assert output == slot["receipt_hash"]
            receipt = records.decode(world.objects.get(output), kind="dacp/receipt")
            assert receipt.delta == slot["delta_hash"] and receipt.round_spec == slot["round_spec"]


def test_delta_identical_to_local_genesis_uses_authenticated_receipt(world, monkeypatch):
    driver = world.driver()
    _, genesis = head(world)
    fault(world, monkeypatch, "pc-1",
          lambda d: tensorfile.zeros_like(tuple((name, shape) for name, (shape, _) in d.items())))
    training = driver.run_training(1)
    slot = world.delivered()[0]
    assert slot["delta_hash"] == genesis.state
    local_origin = index.get(world.conn, genesis.state)["origin"]
    assert local_origin.startswith("local:")

    final = driver.finish_round(training, LOCAL)
    assert final.state is rounds.RoundState.COMMITTED
    contribution = experiment_records.contributions(world.conn, experiment_id(world))[0]
    assert contribution["worker_id"] == slot["worker_id"]
    assert contribution["output_hash"] == slot["receipt_hash"]
    assert index.get(world.conn, genesis.state)["origin"] == local_origin


@pytest.mark.parametrize("field", ["lease_job_id", "receipt_hash"])
def test_mismatched_delivery_has_no_attributed_output(world, field):
    driver = world.driver()
    driver.run_training(1)
    first, second = world.delivered()
    world.conn.execute(f"UPDATE dacp_slots SET {field}=? WHERE job_id=? AND round=1 AND slot=1",
                       (first[field], JOB_ID))
    current = dstore.load_round(world.conn, JOB_ID, 0, 1)

    final = driver.finish_round(current, LOCAL)
    assert final.slots[1].state is rounds.SlotState.REJECTED
    assert final.slots[1].reason == "receipt"
    second_rows = [row for row in experiment_records.contributions(world.conn, experiment_id(world))
                   if row["worker_id"] == second["worker_id"]]
    assert len(second_rows) == 1 and second_rows[0]["output_hash"] is None
    assert second_rows[0]["lease_id"] is None


def test_nan_delta_rejected_at_screen_even_in_calibration_mode(world, monkeypatch):
    driver = start(world, monkeypatch, enforce=False)
    fault(world, monkeypatch, "pc-1", nan_delta)
    result = finish(driver)
    assert result.slots[0].state is rounds.SlotState.REJECTED
    assert result.slots[0].reason == "finite"
    assert slot_rows(world)[0]["would_reject"] == 0


@pytest.mark.parametrize("enforce", [True, False])
def test_flipped_delta_is_rejected_or_flagged_by_probe(world, monkeypatch, enforce):
    driver = start(world, monkeypatch, enforce=enforce)
    fault(world, monkeypatch, "pc-1", lambda d: aggregate.scale(d, -10))
    result = finish(driver)
    assert result.slots[0].state is (rounds.SlotState.REJECTED if enforce else rounds.SlotState.ACCEPTED)
    assert result.slots[0].reason == "probe"
    assert slot_rows(world)[0]["would_reject"] == int(not enforce)


def test_label_flip_delta_rejected_by_probe_or_canary(world, monkeypatch):
    driver = world.driver()
    fault(world, monkeypatch, "pc-1", lambda d: aggregate.scale(d, -1))
    result = finish(driver)
    assert result.slots[0].state is rounds.SlotState.REJECTED
    assert result.slots[0].reason in ("probe", "canary")


def test_replayed_delta_and_receipt_are_rejected(world, monkeypatch):
    driver = world.driver()
    assert finish(driver).state is rounds.RoundState.COMMITTED
    prior = slot_rows(world)[0]
    fault(world, monkeypatch, "pc-1", replay=(world.objects.get(prior["delta_hash"]),
                                             world.objects.get(prior["receipt_hash"])))
    result = finish(driver, 2)
    assert result.slots[0].state is rounds.SlotState.REJECTED
    assert result.slots[0].reason == "receipt"


def test_all_rejected_leave_head_unchanged(world, monkeypatch):
    driver = world.driver()
    for worker in ("pc-1", "pc-2"):
        fault(world, monkeypatch, worker, nan_delta)
    old, _ = head(world)
    result = finish(driver)
    assert result.state is rounds.RoundState.ABANDONED
    assert head(world)[0] == old
    assert len(experiment_records.contributions(world.conn, experiment_id(world))) == 2


def roll_back(driver, monkeypatch, round_no):
    def bad(theta, velocity, deltas, job):
        delta = next(iter(deltas.values()))
        theta_bad = aggregate.sub(theta, aggregate.scale(delta, 10))
        return theta_bad, velocity, {"cos_e6": [0] * len(deltas)}

    with monkeypatch.context() as m:
        m.setattr(aggregate, "aggregate_round", bad)
        return finish(driver, round_no)


def test_bad_aggregate_rolls_back_without_moving_head_or_pin(world, monkeypatch):
    driver = world.driver()
    old, old_record = head(world)

    result = roll_back(driver, monkeypatch, 1)
    assert result.state is rounds.RoundState.ROLLED_BACK
    assert head(world) == (old, old_record)
    assert index.pins(world.conn, old)[0][0] == f"dacp:{JOB_ID}:head"
    events = experiment_store.events(world.conn, experiment_id(world))
    assert any(e["type"] == "note" and json.loads(e["payload_json"])["event"] == "rolled_back"
               for e in events)


def test_round_after_rollback_resets_momentum_and_recomputes(world, monkeypatch):
    driver = world.driver()
    assert finish(driver, 1).state is rounds.RoundState.COMMITTED
    before_hash, before = head(world)
    momentum = tensorfile.decode(world.objects.get(before.momentum))[0]
    assert aggregate.norm(momentum) > 0
    assert roll_back(driver, monkeypatch, 2).state is rounds.RoundState.ROLLED_BACK
    assert head(world)[0] == before_hash
    assert finish(driver, 3).state is rounds.RoundState.COMMITTED
    _, after_rollback = head(world)
    assert after_rollback.momentum_reset
    assert checkpoints.recompute(world.objects, driver.manifest, before, after_rollback)
    assert finish(driver, 4).state is rounds.RoundState.COMMITTED
    _, following = head(world)
    assert not following.momentum_reset
    assert checkpoints.recompute(world.objects, driver.manifest, after_rollback, following)


def test_commit_writes_round_metrics_and_ledger_chain(world, monkeypatch):
    driver = start(world, monkeypatch, eval_every=1)
    assert finish(driver).state is rounds.RoundState.COMMITTED
    current, checkpoint = head(world)
    exp_id = experiment_id(world)
    links = experiment_store.links(world.conn, exp_id, "output")
    assert any(row["name"] == "checkpoint" and row["hash"] == current for row in links)
    events = experiment_store.events(world.conn, exp_id)
    assert sum(row["type"] == "checkpoint" for row in events) == 1
    metrics = [json.loads(row["payload_json"]) for row in events if row["type"] == "metric"]
    values = {m["name"]: m["value"] for m in metrics}
    assert set(values) == {"probe_loss_e6", "accepted", "rejected", "wire_bytes", "heldout_correct", "heldout_n"}
    assert values["heldout_n"] == checkpoint.heldout_n
    assert values["heldout_correct"] == checkpoint.heldout_correct
    sent = world.conn.execute("SELECT SUM(bytes) FROM transmissions WHERE task_id=? AND decision='sent'",
                              (driver.task_id,)).fetchone()[0]
    downloaded = sum(row["delta_bytes"] + index.get(world.conn, row["receipt_hash"])["size"]
                     for row in slot_rows(world))
    assert values["wire_bytes"] == checkpoint.wire_bytes_total == sent + downloaded
    assert len(experiment_records.contributions(world.conn, exp_id)) == 2
    assert experiment_store.verify(world.conn) == (True, None)
    assert not world.conn.execute("SELECT 1 FROM evaluations").fetchall()
    assert not world.conn.execute("SELECT 1 FROM decisions").fetchall()


def test_screen_fault_is_recorded_under_the_accepted_lease(world, monkeypatch):
    driver = world.driver()
    fault(world, monkeypatch, "pc-1", nan_delta)
    result = finish(driver)
    lease = result.slots[0].lease_job_id
    accepted_epoch = world.conn.execute("SELECT epoch FROM job_results WHERE job_id=?", (lease,)).fetchone()[0]
    details = [json.loads(row[0]) for row in world.conn.execute(
        "SELECT detail_json FROM task_events WHERE task_id=? AND kind=?",
        (driver.task_id, reliability.OUTCOME_KIND))]
    assert any(d["worker_id"] == "pc-1" and d["job_id"] == lease and d["epoch"] == accepted_epoch
               and d["outcome"] == reliability.FAULT for d in details)


def test_failed_evaluation_rolls_back_accounting_and_can_be_retried(world, monkeypatch):
    driver = world.driver()
    training = driver.run_training(1)
    old, _ = head(world)
    exp_id = experiment_id(world)

    def fail(*args, **kw):
        raise localrun.LocalRunError("simulated local evaluation failure")

    with monkeypatch.context() as m:
        m.setattr(localrun, "evaluate", fail)
        with pytest.raises(localrun.LocalRunError):
            driver.finish_round(training, LOCAL)

    assert head(world)[0] == old
    assert not experiment_records.contributions(world.conn, exp_id)
    assert all(row["state"] == "DELIVERED" for row in slot_rows(world))
    assert driver.finish_round(training, LOCAL).state is rounds.RoundState.COMMITTED
    assert len(experiment_records.contributions(world.conn, exp_id)) == 2
