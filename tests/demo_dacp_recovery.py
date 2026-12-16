"""Run with python -m pytest -q -s -p no:cacheprovider -o pythonpath=src tests/demo_dacp_recovery.py."""
from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from time import perf_counter

import pytest

from hera.dacp import coordinator, records, rounds
from hera.dhca import reliability
from hera.experiments import store as experiment_store
from test_dacp_job_create import JOB_ID
from test_dacp_round_commit import LOCAL, head, slot_rows
from test_dacp_round_dispatch import TASK_ID, WORKERS, RoundWorld, certs, world  # noqa: F401
from test_dacp_run import event_payloads, train_offers
from test_dhca_dispatch import NOW, Crash


def test_worker_drop_and_resume_demo(world: RoundWorld, hera_home: Path,
                                     monkeypatch: pytest.MonkeyPatch) -> None:
    setup_started = perf_counter()
    params = world.params
    monkeypatch.setattr(world, "params", lambda **kw: params(
        **(kw | {"rounds_max": 2, "spot_num": 0, "enforce": True})))
    world.driver(participants=WORKERS)
    genesis, _ = head(world)
    dropped_worker = world.bridges["pc-1"]

    def disconnect_on_train_poll(message):
        if message.KIND == "poll" and any(
            offer.KIND == "offer" and offer.job_id == message.job_id
            and world.spec_for("pc-1", offer).params["entry"] == "train"
            for offer in dropped_worker.requests
        ):
            dropped_worker.after = None
            world.router.dead.add("pc-1.lan.invented")
            raise ConnectionResetError("simulated worker disconnect")

    dropped_worker.after = disconnect_on_train_poll

    def interrupt_before_screening(driver, round_, cfg):
        assert round_.state is rounds.RoundState.SCREENING
        raise Crash()

    def run_one_round() -> str:
        return coordinator.run_job(
            world.conn, world.objects, world.gateway, world.dispatcher, JOB_ID,
            replace(LOCAL, allow_unsandboxed=False), max_rounds=1, clock_ms=world.clock,
            wall=lambda: NOW + world.clock() / 1000, sleep=world.clock.sleep)

    started = perf_counter()
    with monkeypatch.context() as patch:
        patch.setattr(coordinator.RoundDriver, "finish_round", interrupt_before_screening)
        with pytest.raises(Crash):
            run_one_round()

    deliveries = [(row["slot"], row["worker_id"]) for row in world.delivered()]
    assert deliveries == [(0, "pc-3"), (1, "pc-2")]
    lost_attempt = world.conn.execute(
        "SELECT worker_id, state, reason FROM dacp_slots WHERE job_id=? AND round=1 AND slot=0 AND attempt=1",
        (JOB_ID,)).fetchone()
    assert tuple(lost_attempt) == ("pc-1", "OPEN", "expired")
    outcomes = [json.loads(row[0]) for row in world.conn.execute(
        "SELECT detail_json FROM task_events WHERE task_id=? AND kind=?", (TASK_ID, reliability.OUTCOME_KIND))]
    assert sum(row["worker_id"] == "pc-1" and row["outcome"] == reliability.LOST for row in outcomes) == 1
    offers_before_resume = train_offers(world)
    assert head(world)[0] == genesis and event_payloads(world, "checkpoint") == []

    assert run_one_round() == "running"
    elapsed = perf_counter() - started
    assert train_offers(world) == offers_before_resume
    checkpoint_hash, checkpoint = head(world)
    assert checkpoint.round == 1 and checkpoint.predecessor == genesis
    assert [tuple(row) for row in world.conn.execute(
        "SELECT round, state FROM dacp_rounds WHERE job_id=?", (JOB_ID,))] == [(1, "COMMITTED")]
    assert [tuple(row) for row in world.conn.execute(
        "SELECT round, checkpoint_hash FROM dacp_checkpoints WHERE job_id=? AND round>0",
        (JOB_ID,))] == [(1, checkpoint_hash)]
    checkpoint_events = event_payloads(world, "checkpoint")
    assert checkpoint_events == [{"round": 1, "hash": checkpoint_hash, "steps_total": checkpoint.steps_total}]
    assert experiment_store.verify(world.conn) == (True, None)

    print("\nHERA DACP recovery demo | invented inputs, fake workers, in-process transport")
    print("Worker outcome: pc-1 LOST. Slot 0, attempt 1: OPEN (expired).")
    print("Replacement: pc-3 delivered slot 0. pc-2 delivered slot 1.")
    print("Coordinator interrupted at SCREENING, then resumed without sending new training offers.")
    for row in slot_rows(world):
        assert row["state"] == "ACCEPTED" and row["verdict"] == "ok" and not row["would_reject"]
        receipt = records.decode(world.objects.get(row["receipt_hash"]), kind="dacp/receipt")
        print(f"Slot {row['slot']}, {row['worker_id']}: {row['state']} "
              f"(delivery screening and probe/canary checks passed; "
              f"probe_loss_e6={row['probe_loss_e6']}, canary_loss_e6={row['canary_loss_e6']}).")
        print(f"  Receipt: {receipt.steps_done} steps, wall_ms={receipt.wall_ms}, "
              f"peak_mem_mb={receipt.peak_mem_mb} (fake backend).")

    metrics = coordinator.metrics(world.conn, JOB_ID, store=world.objects)
    print("Aggregate gate passed. Spot sampling was disabled for this demo.")
    print("Ledger chain verified. Exactly one checkpoint event:")
    print(json.dumps(checkpoint_events[0], sort_keys=True))
    print(f"Demo-only measurements: setup={started - setup_started:.3f}s, "
          f"start to commit={elapsed:.3f}s, accepted steps/min={metrics['steps_total'] * 60 / elapsed:.1f}")
    timing_keys = ("train_wall_ms", "scan_wall_ms", "verify_wall_ms", "idle_ms")
    print("HERA timing counters (fixture clock / fake receipts): "
          + ", ".join(f"{key}={metrics[key]}" for key in timing_keys))
    print(f"HERA wire bytes={metrics['wire_bytes_total']} (in-process protocol accounting).")
    print("Transfer elapsed time: unavailable. Physical worker peak memory: unavailable.")
