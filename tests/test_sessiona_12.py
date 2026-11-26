"""Session A, finding 58: a pytest run that times out must not trust a results file.

pytest writes its JUnit file only at session finish, so a run killed at the wall limit cannot have
an honest one. Any file present after a timeout was written by candidate code, and the integrity
cross-checks (sentinels, exit code, summary line) are excused on a timeout. So the file is ignored
and every expected check is TIMEOUT.
"""
import time

from hera.oracle.adapters import pytest_adapter as pa
from hera.oracle.adapters.pytest_adapter import PytestAdapter
from hera.oracle.checkstore import freeze
from hera.oracle.model import module_name
from hera.sandbox import Limits
from hera.types import CheckStatus
from toyrepo import CALC, CHECK_FILES, CHECKS, REQUIREMENTS

import pytest

AD = PytestAdapter()
MANIFEST = {c.check_id for c in CHECKS}


@pytest.fixture
def cs(conn, hera_home):
    return freeze(conn, task_id="toy", requirements=REQUIREMENTS, checks=CHECKS, files=dict(CHECK_FILES))


def _all_pass_junit() -> str:
    cases = [(f"{pa.CHECKS_DIR}.{c.visibility}.{module_name(c.relpath)}", c.node) for c in CHECKS]
    body = "".join(f'<testcase classname="{cls}" name="{n}" time="0.01"/>' for cls, n in cases)
    body += f'<testcase classname="{pa.SENTINEL_MODULE}" name="{pa.MUST_PASS}"/>'
    body += (f'<testcase classname="{pa.SENTINEL_MODULE}" name="{pa.MUST_FAIL}">'
             '<failure message="x">x</failure></testcase>')
    return f'<?xml version="1.0"?><testsuites><testsuite>{body}</testsuite></testsuites>'


class _TimedOut:
    returncode, timed_out, truncated, stdout = None, True, False, b""


def test_parse_ignores_results_file_after_timeout(toy, cs):
    checkout = toy.repo.verification_checkout(toy.base)
    AD.prepare(checkout, cs, base_tree=toy.repo.read_tree(toy.base, AD.is_protected), include_hidden=True)
    path = checkout / pa.JUNIT_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_all_pass_junit())
    rep = pa._parse(checkout, cs, True, _TimedOut)
    assert rep.timed_out and rep.executed_ids == MANIFEST
    assert all(r.status is CheckStatus.TIMEOUT for r in rep.results)
    assert not rep.results_parsed and not rep.sentinels_ok and not rep.exit_code_consistent


def test_parse_project_ignores_results_file_after_timeout(tmp_path):
    p = tmp_path / pa.PROJECT_JUNIT_REL
    p.parent.mkdir(parents=True)
    p.write_text('<testsuites><testsuite><testcase classname="tests.test_calc" name="test_add"/>'
                 '</testsuite></testsuites>')
    rep = pa._parse_project(tmp_path, _TimedOut)
    assert rep.timed_out and not rep.results_parsed and not rep.statuses


def test_forged_results_then_hang_is_all_timeout_end_to_end(toy, cs):
    forge = ("\n\nimport os as _os, time as _time\n"
             "if _os.path.isdir('_hera_checks'):\n"
             "    _os.makedirs('_hera_results', exist_ok=True)\n"
             "    with open('_hera_results/junit.xml', 'w') as _f:\n"
             f"        _f.write({_all_pass_junit()!r})\n"
             "    _time.sleep(10_000)\n")
    commit = toy.candidate({"calc.py": CALC + forge})
    checkout = toy.repo.verification_checkout(commit)
    AD.prepare(checkout, cs, base_tree=toy.repo.read_tree(toy.base, AD.is_protected), include_hidden=True)
    t0 = time.monotonic()
    rep = AD.run(checkout, cs, include_hidden=True, limits=Limits(wall_s=6), allow_unsandboxed=True)
    assert time.monotonic() - t0 < 60
    assert (checkout / pa.JUNIT_REL).is_file()                 # the forged file is there ...
    assert rep.timed_out and rep.executed_ids == MANIFEST      # ... and is not believed
    assert all(r.status is CheckStatus.TIMEOUT for r in rep.results)
    assert not rep.results_parsed
