"""Open bugs in reading a task's event log back (`agent/orchestrator.py` `fold`) when another component
writes under the same task id. Each test is marked xfail(strict=True) until the bug is fixed. The
providers are scripted 127.0.0.1 servers and the worker runs in process; every byte is invented."""
from __future__ import annotations

import dataclasses

from hera.agent.orchestrator import continue_task, fold, load_events
from hera.config import Budget
from scripted_llm import step

from test_dhca_dispatch import FakeClock, one  # noqa: F401  (an in-process worker, pc-1)
from test_gateway_worker import certs  # noqa: F401
from test_orchestrator import BAD, DIAGNOSIS, GOOD, cached_baseline, rig  # noqa: F401

# Every kind the DHCA modules log under a job's task (leases.coordinator_step through Dispatcher._log,
# scheduler.accept_result, reliability.record_outcome, Dispatcher._release), and the orchestrator's own notices.
WORKER_KINDS = ("lease_offered", "lease_started", "lease_declined", "lease_renewed", "lease_expired", "stale_reply",
                "attempt_failed", "result_accepted", "result_rejected", "result_rejected_stale", "job_failed",
                "job_requeued", "budget_censored", "worker_outcome", "accepted_release_observed")
NOTICES = ("routing_table_invalid", "summary_override", "review_not_recorded", "decision_not_recorded",
           "human_judgement")


# ---------------------------------------------------------------- TASKLOG-1

def test_a_worker_check_after_a_stop_at_the_diagnosis_leaves_the_diagnosis_to_continue(rig, one):
    rig.budget = Budget(strong_tier_max_share=0.0)            # no strong-tier spending: the diagnosis is refused
    rig.add("default", "openai", BAD + BAD + GOOD)
    strong = rig.add("strong", "openai", [step(DIAGNOSIS)])
    assert rig.run().status == "BUDGET_CENSORED" and strong.requests == []
    assert rig.events("diagnosis")[0]["skipped"] == "budget_censored"
    # `hera verify --task toy --worker pc-1` now: run_visible_checks files every job under the task, so the
    # dispatcher logs its lease events in the task's log (docs/DHCA-v2.md section 4)
    c, *_ = one
    job = dataclasses.replace(c.job(), task_id="toy")
    assert c.dispatcher(FakeClock()).run_job(job).state == "ACCEPTED"
    kinds = rig.kinds()
    assert {"lease_offered", "lease_started", "result_accepted"} <= set(kinds[kinds.index("stopped") + 1:])
    rig.ledger.budget = Budget()
    out = continue_task(rig.conn, "toy", spec=rig.spec(), providers=rig.providers, policy=rig.policy)
    kinds = rig.kinds()
    assert kinds[kinds.index("continued") + 1] == "diagnosis", kinds[kinds.index("continued"):]
    assert out.status == "PASSED" and len(strong.requests) == 1


def test_no_notice_or_worker_event_ends_a_stalled_diagnosis_but_a_step_does(rig):
    rig.budget = Budget(strong_tier_max_share=0.0)
    rig.add("default", "openai", BAD + BAD)
    rig.add("strong", "openai", [])                           # never called: the cap refuses the diagnosis
    assert rig.run().status == "BUDGET_CENSORED"
    events = load_events(rig.conn, "toy")
    stop = [e["kind"] for e in events].index("stopped")
    assert events[stop - 1]["kind"] == "diagnosis" and events[stop - 1]["detail"]["skipped"] == "budget_censored"
    spec = rig.spec()
    cont = {"seq": 0, "at": 0.0, "kind": "continued",
            "detail": {"reason": "budget", "from_status": "BUDGET_CENSORED", "stopped_reason": ""}}

    def next_after(log):                                     # what continue_ computes before it logs anything
        return fold([*log, cont], spec.limits, spec.rules).pending.kind

    assert next_after(events) == "diagnose"
    for kind in (*WORKER_KINDS, *NOTICES):
        other = {"seq": 0, "at": 0.0, "kind": kind, "detail": {}}
        for at in (stop, stop + 1):                          # before the stop, and between it and the continue
            assert next_after([*events[:at], other, *events[at:]]) == "diagnose", (kind, at)
    plan = {"seq": 0, "at": 0.0, "kind": "retry", "detail": {"attempt": 3}}
    assert next_after([*events[:stop], plan, *events[stop:]]) == "retry"       # a step still ends the stall
