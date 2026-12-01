import time
import pytest

from hera.agent.orchestrator import TaskConfigError, _append, continue_task, load_events
from hera.config import Budget
from hera.ledger import Ledger
from scripted_llm import step
from test_orchestrator import GOOD, OBJECTIVE, rig  # noqa: F401

BIG = step("", ("list_files", {}), usage=(10000, 2000))


@pytest.mark.xfail(strict=True, reason="OPEN BUG ORCH-1: resumed continuation skips max_usd validation (orchestrator.continue_)")
@pytest.mark.parametrize("bad", [0.0])
def test_resumed_continuation_validates_max_usd(rig, conn, monkeypatch, bad):
    rig.budget = Budget(per_task_usd=0.1, per_day_usd=100, per_month_usd=1000)
    default = rig.add("default", "openai", [BIG, BIG])
    assert rig.run().status == "BUDGET_CENSORED"
    # a continuation that was logged but interrupted before it finished
    _append(conn, "toy", "continued", {"from_status": "BUDGET_CENSORED", "stopped_reason": "", "reason": "budget"})
    default.script.extend(GOOD)
    seen = []
    orig = Ledger.check

    def spy(self, **kw):
        seen.append(self.budget.per_task_usd)
        return orig(self, **kw)
    monkeypatch.setattr(Ledger, "check", spy)
    try:
        continue_task(conn, "toy", spec=rig.spec(), providers=rig.providers, policy=rig.policy, max_usd=bad)
    except Exception:
        pass
    # an invalid cap must be refused, never installed as the per-task cap
    assert seen, "no ledger check ran"
    assert not any(x != x or x <= 0 for x in seen), seen


@pytest.mark.xfail(strict=True, reason="OPEN BUG ORCH-2: run() does not refuse a spec whose repo_id differs from the stored task")
def test_run_refuses_spec_whose_repo_id_differs_from_the_stored_task(rig, conn):
    conn.execute("INSERT INTO tasks(id, repo_id, objective, status, created_at, updated_at) VALUES(?,?,?,?,?,?)",
                 ("toy", "secret-repo", OBJECTIVE, "new", time.time(), time.time()))
    rig.add("default", "openai", GOOD)
    with pytest.raises(TaskConfigError):
        rig.run()
