"""W4.2b: the reliability estimator (`hera.dhca.reliability`) and the outcomes `hera.dhca.dispatch` records.

Pure tests feed invented records to `outcomes_from_records` / `estimate`; the dispatch tests reuse the
in-process worker harness of tests/test_dhca_dispatch.py (invented hosts, bytes and commands)."""
from __future__ import annotations

import ast
import dataclasses
import json
import random
import time
from pathlib import Path

import pytest

from hera.dhca import dispatch as D
from hera.dhca import reliability as R
from hera.dhca import transfer as T

from test_dhca_dispatch import FAST, FakeClock, LocalRT, _kill_after_first_poll, _rewrite_result, kinds, one, results  # noqa: F401
from test_gateway_worker import certs  # noqa: F401

ONE_TRY = dataclasses.replace(FAST, max_attempts=1)


# ================================================================ invented records

def ev(n, outcome, job="j1", epoch=1, worker="pc-1", task="t1", seq=None, kind=R.OUTCOME_KIND, **extra):
    d = {"job_id": job, "epoch": epoch, "worker_id": worker, "attempt": 1, "outcome": outcome, "n": n, **extra}
    return (task, seq if seq is not None else n, kind, json.dumps(d))


class Log:
    """Invented records: a lease row per job and `job_results` for accepted ones, as dispatch leaves them."""

    def __init__(self):
        self.events, self.results, self.leases = [], [], {}

    def add(self, outcome, worker="pc-1", task="t1"):
        n = len(self.events) + 1
        job = f"j{n}"
        self.events.append(ev(n, outcome, job=job, worker=worker, task=task))
        if outcome == R.ACCEPTED:
            self.results.append((job, 1))
            self.leases[job] = (job, task, worker, 1, "ACCEPTED")
        else:
            self.leases[job] = (job, task, worker, 1, "FAILED")
        return self

    def outcomes(self):
        return R.outcomes_from_records(self.events, self.results, tuple(self.leases.values()))

    def est(self, worker="pc-1"):
        return R.estimate(self.outcomes(), worker)


def streak(k, worker="pc-1"):
    log = Log()
    for _ in range(k):
        log.add(R.ACCEPTED, worker)
    return log


# ================================================================ DONE 1: Beta estimates as per-mille integers

def test_no_outcome_gives_the_priors():
    e = R.prior_estimate("pc-1")
    assert (e.a_permille, e.c_permille, e.r_permille, e.c_lower_permille) == (888, 250, 222, 0)   # 8/9, 1/4
    assert (e.accepted, e.faults, e.lost) == (0, 0, 0)


def test_hand_computed_posteriors():
    one_ok = streak(1).est()
    assert (one_ok.a_permille, one_ok.c_permille, one_ok.r_permille) == (900, 400, 360)   # 9/10, 2/5
    two_ok = streak(2).est()                         # evidence 1 * 0.95 + 1 = 1.95 on both axes
    assert (two_ok.a_permille, two_ok.c_permille) == (908, 495)                           # 9.95/10.95, 2.95/5.95
    fault = Log().add(R.FAULT).est()                 # available (a result came back), but beta_c += 25
    assert (fault.a_permille, fault.c_permille, fault.r_permille) == (900, 34, 31)         # 9/10, 1/29
    lost = Log().add(R.LOST).est()                   # a lost attempt: a_i only
    assert (lost.a_permille, lost.c_permille, lost.r_permille) == (800, 250, 200)          # 8/10
    assert (lost.accepted, lost.faults, lost.lost) == (0, 0, 1)


def test_every_value_is_an_int_in_range():
    log = streak(30)
    for o in (R.FAULT, R.LOST, R.ACCEPTED, R.LOST):
        log.add(o)
    e = log.est()
    for v in (e.a_permille, e.c_permille, e.r_permille, e.c_lower_permille):
        assert type(v) is int and 0 <= v <= 1000
    assert e.c_lower_permille <= e.c_permille and e.r_permille <= min(e.a_permille, e.c_permille)


def test_more_successes_tighten_the_lower_bound():
    assert streak(40).est().c_lower_permille > streak(5).est().c_lower_permille > 0


def test_estimates_are_per_worker():
    log = streak(3, "pc-1").add(R.FAULT, "pc-2")
    est = R.estimate_all(log.outcomes(), ["pc-3", "local"])
    assert list(est) == ["pc-1", "pc-2", "pc-3"]                    # `local` is never estimated
    assert est["pc-1"].faults == 0 and est["pc-2"].faults == 1
    assert est["pc-3"] == R.prior_estimate("pc-3")


# ================================================================ DONE 2: replay, purity

def test_replaying_the_same_records_gives_identical_values():
    log = streak(12)
    for o in (R.LOST, R.FAULT, R.ACCEPTED, R.LOST, R.ACCEPTED):
        log.add(o)
    log.add(R.ACCEPTED, "pc-2")
    first = R.estimate_all(log.outcomes())
    shuffled = list(log.events)
    random.Random(7).shuffle(shuffled)                               # row order does not matter, `n` does
    again = R.estimate_all(R.outcomes_from_records(shuffled, list(reversed(log.results)),
                                                   list(reversed(list(log.leases.values())))))
    assert again == first == R.estimate_all(log.outcomes())


def test_order_is_by_the_recorded_sequence_number():
    # the same multiset of outcomes in another order gives another (deterministic) value: forgetting
    a = Log().add(R.FAULT)
    for _ in range(30):
        a.add(R.ACCEPTED)
    b = streak(30).add(R.FAULT)
    assert a.est().c_permille > b.est().c_permille


def test_the_estimator_reads_no_clock_and_imports_none(monkeypatch):
    src = Path(R.__file__).read_text(encoding="utf-8")
    names = set()
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Import):
            names |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names.add(node.module.split(".")[0])
    assert not names & {"time", "datetime", "random", "socket", "secrets", "uuid", "os"}

    def boom(*a, **k):
        raise AssertionError("clock read")
    for name in ("time", "monotonic", "monotonic_ns", "time_ns", "perf_counter"):
        monkeypatch.setattr(time, name, boom)
    log = streak(4).add(R.FAULT).add(R.LOST)
    outs = log.outcomes()
    assert R.estimate_all(outs) == R.estimate_all(outs)


def test_inputs_are_not_mutated():
    log = streak(3).add(R.LOST)
    events, results, leases = list(log.events), list(log.results), list(log.leases.values())
    before = (list(events), list(results), list(leases))
    outs = R.outcomes_from_records(events, results, leases)
    R.estimate(outs, "pc-1")
    assert (events, results, leases) == before


# ================================================================ DONE 3: one failed check outweighs a streak

def test_the_fault_weight_exceeds_the_largest_possible_streak_weight():
    num, den = R.DECAY
    assert R.FAULT_WEIGHT * (den - num) > den                       # W > 1 / (1 - gamma) = 20


@pytest.mark.parametrize("k", [0, 1, 5, 20, 50, 200, 1000])
def test_one_mismatch_after_any_success_streak_drops_correctness_below_even(k):
    before = streak(k).est()
    after = streak(k).add(R.FAULT).est()
    assert after.c_permille < 500
    assert after.c_permille < before.c_permille
    assert after.c_lower_permille < after.c_permille


def test_a_mismatch_is_forgiven_only_slowly():
    before = streak(1000).est().c_permille
    recover = streak(1000).add(R.FAULT)
    for _ in range(20):                                             # 20 more accepted results
        recover.add(R.ACCEPTED)
    assert recover.est().c_permille < before
    assert recover.est().faults == 1 and recover.est().accepted == 1020


# ================================================================ DONE 4: only coordinator-measured outcomes

def test_an_accepted_outcome_without_the_coordinators_acceptance_is_ignored():
    leases = [("j1", "t1", "pc-1", 1, "COLLECTING"), ("j2", "t1", "pc-1", 1, "ACCEPTED"),
              ("j3", "t1", "pc-1", 2, "ACCEPTED")]
    events = [ev(1, R.ACCEPTED, job="j1"),                     # no job_results row: the worker only said "ok"
              ev(2, R.ACCEPTED, job="j2", worker="pc-2"),      # accepted, but from another worker
              ev(3, R.ACCEPTED, job="j3", epoch=1)]            # the acceptance was at another epoch
    results = [("j2", 1), ("j3", 2)]
    assert R.outcomes_from_records(events, results, leases) == ()


def test_worker_reported_statuses_and_other_event_kinds_are_ignored():
    leases = [("j1", "t1", "pc-1", 1, "COLLECTING")]
    events = [("t1", 1, "lease_started", json.dumps({"job_id": "j1", "epoch": 1, "worker_id": "pc-1"})),
              ("t1", 2, "poll_reply", json.dumps({"status": "done", "worker_id": "pc-1"})),
              ("t1", 3, "result_reply", json.dumps({"status": "ok", "exit_code": 0, "worker_id": "pc-1"})),
              ("t1", 4, "result_accepted", json.dumps({"job_id": "j1", "epoch": 1, "worker_id": "pc-1"})),
              ("t1", 5, "worker_reliability", json.dumps({"worker_id": "pc-1", "a_permille": 1000})),
              ev(6, R.ACCEPTED, job="j1", self_reported=True),           # any extra field: not ours
              ("t1", 7, R.OUTCOME_KIND, "not json"),
              ev(8, "perfect", job="j1"),
              ev(9, R.ACCEPTED, job="j1", worker="local")]
    assert R.outcomes_from_records(events, [], leases) == ()
    assert R.estimate((), "pc-1") == R.prior_estimate("pc-1")


def test_failures_are_checked_against_the_lease_rows_too():
    leases = [("j1", "t1", "pc-2", 2, "RUNNING"), ("j2", "t1", "pc-1", 1, "ACCEPTED"),
              ("j3", "t1", None, 1, "QUEUED")]
    events = [ev(1, R.LOST, job="j1", epoch=1, worker="pc-1"),   # an earlier epoch: kept
              ev(2, R.LOST, job="j1", epoch=2, worker="pc-1"),   # the current epoch names pc-2: dropped
              ev(3, R.FAULT, job="j1", epoch=3, worker="pc-2"),  # an epoch that never existed: dropped
              ev(4, R.FAULT, job="j2", worker="pc-1"),           # contradicts the acceptance: dropped
              ev(5, R.ACCEPTED, job="j2", worker="pc-1"),
              ev(6, R.LOST, job="j3", worker="pc-1", task="t2"), # another task's lease: dropped
              ev(7, R.LOST, job="j3", worker="pc-1"),            # requeued (no worker now): kept
              ev(8, R.LOST, job="j3", worker="pc-1"),            # a second outcome for (j3, 1): dropped
              ev(9, R.LOST, job="nope", worker="pc-1")]
    outs = R.outcomes_from_records(events, [("j2", 1)], leases)
    assert [(o.n, o.job_id, o.outcome) for o in outs] == [(1, "j1", "lost"), (5, "j2", "accepted"), (7, "j3", "lost")]


# ================================================================ DONE 5: dispatch records them, atomically

def outcomes(conn):
    return [(d["worker_id"], d["outcome"], d["epoch"]) for (d,) in
            ((json.loads(r[0]),) for r in conn.execute(
                "SELECT detail_json FROM task_events WHERE kind=? ORDER BY rowid", (R.OUTCOME_KIND,)))]


def test_an_accepted_remote_job_records_one_accepted_outcome(one):
    c, *_ = one
    out = c.dispatcher(FakeClock()).run_job(c.job())
    assert out.state == "ACCEPTED" and out.worker_id == "pc-1"
    assert outcomes(c.conn) == [("pc-1", "accepted", 1)]
    est = R.estimates(c.conn)["pc-1"]
    assert (est.accepted, est.faults, est.lost, est.c_permille) == (1, 0, 0, 400)
    ev_kinds = kinds(c.conn)
    assert ev_kinds.index("result_accepted") + 1 == ev_kinds.index(R.OUTCOME_KIND)


def test_the_accepted_outcome_commits_with_the_acceptance_or_not_at_all(one, monkeypatch):
    c, *_ = one
    job = c.job()

    def fail(*a, **k):
        raise RuntimeError("invented: crash while recording the outcome")
    monkeypatch.setattr(R, "record_outcome", fail)
    with pytest.raises(RuntimeError):
        c.dispatcher(FakeClock()).run_job(job)
    assert results(c.conn) == [] and "result_accepted" not in kinds(c.conn)
    assert c.conn.execute("SELECT state FROM job_leases WHERE job_id=?", (job.job_id,)).fetchone()[0] == "COLLECTING"
    monkeypatch.undo()
    out = c.dispatcher(FakeClock()).run_job(job)               # a restart completes it, counted once
    assert out.state == "ACCEPTED" and outcomes(c.conn) == [("pc-1", "accepted", 1)]


def test_a_worker_claiming_success_with_a_result_that_does_not_verify_is_a_fault(one):
    c, _svc, bridge, _ = one
    bridge.rewrite = _rewrite_result("exit")                   # the worker says ok, its record says otherwise
    out = c.dispatcher(FakeClock(), lease_config=ONE_TRY).run_job(c.job())
    assert out.state == "FAILED" and results(c.conn) == []
    assert outcomes(c.conn) == [("pc-1", "fault", 1)]
    est = R.estimates(c.conn)["pc-1"]
    assert est.accepted == 0 and est.faults == 1 and est.c_permille < R.prior_estimate("pc-1").c_permille


def test_the_fault_commits_with_the_failed_attempt_or_not_at_all(one, monkeypatch):
    c, _svc, bridge, _ = one
    bridge.rewrite = _rewrite_result("tree")
    job = c.job()

    def fail(*a, **k):
        raise RuntimeError("invented: crash while recording the outcome")
    monkeypatch.setattr(R, "record_outcome", fail)
    with pytest.raises(RuntimeError):
        c.dispatcher(FakeClock(), lease_config=ONE_TRY).run_job(job)
    row = c.conn.execute("SELECT state FROM job_leases WHERE job_id=?", (job.job_id,)).fetchone()
    assert row[0] == "COLLECTING" and "result_rejected" not in kinds(c.conn) and outcomes(c.conn) == []


def test_a_worker_that_dies_records_a_lost_attempt_and_the_local_run_none(one):
    c, _svc, bridge, router = one
    _kill_after_first_poll(router, bridge)
    out = c.dispatcher(FakeClock(), local_runtime=LocalRT(c.store)).run_job(c.job())
    assert (out.state, out.worker_id) == ("ACCEPTED", "local")
    assert outcomes(c.conn) == [("pc-1", "lost", 1)]
    est = R.estimates(c.conn)
    assert list(est) == ["pc-1"] and est["pc-1"].a_permille == 800 and est["pc-1"].c_permille == 250


def test_a_worker_reporting_failed_is_a_lost_attempt_never_a_success(one):
    c, *_ = one
    out = c.dispatcher(FakeClock(), lease_config=ONE_TRY).run_job(c.job(argv=["/nonexistent-invented/program"]))
    assert out.state == "FAILED" and outcomes(c.conn) == [("pc-1", "lost", 1)]


def test_a_transfer_the_coordinator_refuses_is_not_counted_against_the_worker(one, monkeypatch):
    c, *_ = one

    def refuse(*a, **k):
        raise T.TransferRefused("invented: destination not permitted")
    monkeypatch.setattr(T, "upload", refuse)
    out = c.dispatcher(FakeClock(), lease_config=ONE_TRY).run_job(c.job())
    assert out.state != "ACCEPTED" and "lease_expired" in kinds(c.conn)
    assert outcomes(c.conn) == []


def test_a_coordinator_restart_mid_lease_is_not_counted_against_the_worker(one):
    c, _svc, bridge, router = one
    job = c.job()
    clock = FakeClock()

    class Crash(Exception):
        pass

    def crash_when_running():
        row = c.conn.execute("SELECT state FROM job_leases WHERE job_id=?", (job.job_id,)).fetchone()
        if row is not None and row[0] == "RUNNING":
            router.dead.add("pc-1.lan.invented")                 # and the worker goes away meanwhile
            raise Crash()
    clock.hooks.append(crash_when_running)
    with pytest.raises(Crash):
        c.dispatcher(clock, lease_config=ONE_TRY).run_job(job)
    out = c.dispatcher(FakeClock(start=3), lease_config=ONE_TRY).run_job(job)
    assert out.state == "FAILED" and "lease_expired" in kinds(c.conn)
    assert outcomes(c.conn) == []


def test_outcome_sequence_numbers_order_replay_across_tasks(one):
    c, *_ = one
    d = c.dispatcher(FakeClock())
    for _ in range(3):
        assert d.run_job(c.job()).state == "ACCEPTED"
    ns = [json.loads(r[0])["n"] for r in c.conn.execute(
        "SELECT detail_json FROM task_events WHERE kind=? ORDER BY rowid", (R.OUTCOME_KIND,))]
    assert ns == [1, 2, 3]
    assert R.estimates(c.conn) == R.estimates(c.conn)
    assert R.estimates(c.conn)["pc-1"].accepted == 3


def test_record_outcome_refuses_outside_a_transaction_and_an_unbacked_acceptance(conn):
    with pytest.raises(ValueError, match="inside the transaction"):
        R.record_outcome(conn, task_id="t", job_id="j", epoch=1, worker_id="pc-1", attempt=1,
                         outcome=R.LOST, at=1.0)
    conn.execute("BEGIN")
    try:
        with pytest.raises(ValueError, match="job_results"):
            R.record_outcome(conn, task_id="t", job_id="j", epoch=1, worker_id="pc-1", attempt=1,
                             outcome=R.ACCEPTED, at=1.0)
        with pytest.raises(ValueError, match="remote workers"):
            R.record_outcome(conn, task_id="t", job_id="j", epoch=1, worker_id="local", attempt=1,
                             outcome=R.LOST, at=1.0)
    finally:
        conn.execute("ROLLBACK")


def test_dispatch_writes_outcomes_only_through_record_outcome():
    src = Path(D.__file__).read_text(encoding="utf-8")
    assert src.count("R.record_outcome(") == 2 and src.count("INSERT INTO task_events") == 1   # `_log` only
