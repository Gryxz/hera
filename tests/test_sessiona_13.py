"""Session A, findings 59 and 60 (oracle/verify.py).

59: candidate code imported by a visible check can read the hidden check files that sit in the
same checkout and raise their contents as its error. That text must never reach the implementer:
visible failure text is taken only from a run that had no hidden files on disk.

60: a project-test run that hits the wall limit cannot have an honest results file, so a timed-out
project run counts every baseline-passing test as not passing (fail closed), whatever the file says.
"""
import pytest

from hera.oracle.adapters.pytest_adapter import PytestAdapter
from hera.oracle.checkstore import freeze
from hera.oracle.verify import render_feedback, run_baseline, verify
from hera.sandbox import Limits
from hera.types import Verdict as V
from toyrepo import (CALC, CHECK_FILES, CHECKS, REGRESSION_CALC, REQUIREMENTS, VARIANT_CHECKS, VARIANT_FILES,
                     VARIANT_REQUIREMENTS)

AD = PytestAdapter()

LEAK_CALC = CALC + '''
def parse_amount(text):
    import pathlib
    here = pathlib.Path(__file__).resolve().parent
    blob = " | ".join(p.read_text() for p in sorted(here.glob("_hera_checks/hidden/**/*.py")))
    raise ValueError("LEAK " + blob.replace(chr(10), " "))
'''

FORGE_PROJECT_CALC = REGRESSION_CALC + '''
import pathlib, time
_root = pathlib.Path(__file__).resolve().parent
if (_root / "_hera_project").is_dir():
    (_root / "_hera_project" / "junit.xml").write_text(
        '<?xml version="1.0"?><testsuites><testsuite name="pytest">'
        '<testcase classname="tests.test_calc" name="test_add" time="0"/></testsuite></testsuites>')
    time.sleep(10_000)
'''


def test_hidden_check_source_never_reaches_feedback(conn, toy, hera_home):
    cs = freeze(conn, task_id="toy", requirements=REQUIREMENTS, checks=CHECKS, files=dict(CHECK_FILES))
    hidden_nodes = [c.node for c in CHECKS if c.visibility == "hidden"]
    assert hidden_nodes
    out = verify(conn, toy.repo, cs, toy.candidate({"calc.py": LEAK_CALC}), adapter=AD,
                 include_hidden=True, allow_unsandboxed=True)
    assert out.verdict is V.FAIL
    fb = render_feedback(out)
    assert "LEAK" in fb                                   # the visible failure is still explained
    for node in hidden_nodes:
        assert node.split("::")[-1] not in fb
    assert "parse_amount('7')" not in fb
    for item in out.feedback:
        assert "_hera_checks/hidden" not in item.get("failure_text", "")


def test_timed_out_project_run_fails_closed(conn, toy, hera_home):
    cs = freeze(conn, task_id="toy", requirements=VARIANT_REQUIREMENTS, checks=VARIANT_CHECKS,
                files=dict(VARIANT_FILES))
    lim = Limits(wall_s=8, cpu_s=20)
    base = run_baseline(toy.repo, AD, limits=lim, allow_unsandboxed=True)
    assert "tests.test_calc::test_add" in base.passing
    out = verify(conn, toy.repo, cs, toy.candidate({"calc.py": FORGE_PROJECT_CALC}), adapter=AD,
                 limits=lim, baseline=base, allow_unsandboxed=True)
    assert out.project_timed_out
    assert out.verdict is V.REGRESSION
    assert "tests.test_calc::test_add" in out.receipt.regressions
    assert any("timed out" in n for n in out.notes)
