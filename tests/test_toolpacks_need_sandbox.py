"""TP.9: a task with tool packs is refused when there is no sandbox (docs/TOOLS.md, limit 8)."""
import pytest

import pathlib

from hera.agent import orchestrator as orch
from hera.agent.orchestrator import TaskConfigError
from test_orchestrator import BAD, GOOD, rig, tp_add, tp_command  # noqa: F401  (rig is a fixture)


def _mech(monkeypatch, value):
    monkeypatch.setattr(orch, "_tools_sandbox_mechanism", lambda: value)


@pytest.mark.parametrize("allow", [True, False])
def test_tools_without_a_sandbox_are_refused_and_nothing_is_recorded(rig, conn, monkeypatch, allow):
    h = tp_add(conn, tp_command())
    rig.add("default", "openai", BAD + GOOD)
    _mech(monkeypatch, "none")
    spec = rig.spec(tools=(h,))
    from dataclasses import replace
    from hera.agent.orchestrator import run_task
    spec = replace(spec, allow_unsandboxed=allow)
    with pytest.raises(TaskConfigError, match="need a sandbox"):
        run_task(conn, spec, providers=rig.providers, policy=rig.policy, on_event=None)
    assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM attempt_tools").fetchone()[0] == 0
    assert rig.kinds() == []


def test_no_tools_and_no_sandbox_behaves_as_before(rig, monkeypatch):
    rig.add("default", "openai", BAD + GOOD)
    _mech(monkeypatch, "none")
    assert rig.run().status == "PASSED"
    assert rig.run(tools=()).status == "PASSED"


def test_tools_with_a_real_mechanism_proceed(rig, conn, monkeypatch):
    """The fake mechanism cannot run jobs on this machine, so check the task is accepted (the _Run builds)."""
    from hera.agent.orchestrator import _Run
    h = tp_add(conn, tp_command())
    rig.add("default", "openai", BAD + GOOD)
    _mech(monkeypatch, "bwrap")
    run = _Run(conn, rig.spec(tools=(h,)), rig.providers, rig.policy, None)
    assert run.spec.tools == (h,)


def test_the_helper_is_referenced_only_by_the_check_and_tests():
    root = pathlib.Path(__file__).resolve().parent.parent / "src"
    hits = [(str(p.relative_to(root)), n) for p in root.rglob("*.py")
            for n, line in enumerate(p.read_text().splitlines(), 1) if "_tools_sandbox_mechanism" in line]
    assert [h[0] for h in hits] == ["hera/agent/orchestrator.py"] * 2        # its definition and the one check
    src = (root / "hera/agent/orchestrator.py").read_text()
    assert src.count("_tools_sandbox_mechanism()") == 2 and "if spec.tools and _tools_sandbox_mechanism()" in src
