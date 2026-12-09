"""Open bugs in reading a task's event log back (`agent/orchestrator.py` `fold`) when another component
writes under the same task id. Each test is marked xfail(strict=True) until the bug is fixed. The
providers are scripted 127.0.0.1 servers and the worker runs in process; every byte is invented."""
from __future__ import annotations

import dataclasses

import pytest

from hera.agent.orchestrator import continue_task
from hera.config import Budget
from scripted_llm import step

from test_dhca_dispatch import FakeClock, one  # noqa: F401  (an in-process worker, pc-1)
from test_gateway_worker import certs  # noqa: F401
from test_orchestrator import BAD, DIAGNOSIS, GOOD, cached_baseline, rig  # noqa: F401


# ---------------------------------------------------------------- TASKLOG-1

@pytest.mark.xfail(strict=True, reason="OPEN BUG TASKLOG-1: fold() clears a stalled diagnosis on every event kind "
                   "except stopped, continued and routing_table_invalid, so the lease events `hera verify --worker` "
                   "logs under the task make `hera task continue` retry instead of running the diagnosis")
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
