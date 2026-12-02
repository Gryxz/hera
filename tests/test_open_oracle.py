"""Open oracle bugs found by a hunt (each test fails on the current code)."""
import os
import subprocess
import time

import pytest

from hera.oracle.adapters.pytest_adapter import PytestAdapter, match_glob
from hera.oracle.checkstore import freeze
from hera.oracle.verify import run_baseline, verify
from hera.types import Verdict
from hera.workspace import TaskRepo, _git_env
from toyrepo import CANDIDATES, CHECK_FILES, CHECKS, REQUIREMENTS, make_toy

AD = PytestAdapter()


def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, env=_git_env())


@pytest.mark.xfail(strict=True, reason="OPEN BUG ORACLE-1: an unchanged in-tree symlink under a protected path at base makes a clean candidate TAMPER (false tamper)")
def test_symlink_under_protected_path_at_base_makes_clean_candidate_tamper(conn, hera_home, tmp_path):
    src = tmp_path / "src-repo"
    toy = make_toy(tmp_path / "t")
    # same toy project, plus an unchanged in-tree symlink under tests/ (a fixture link)
    src = toy.source
    os.symlink("test_calc.py", src / "tests" / "link_to_test.py")
    _git(src, "add", "-A")
    _git(src, "commit", "-q", "-m", "fixture link")
    repo = TaskRepo.create("toy", src)
    cs = freeze(conn, task_id="toy", requirements=REQUIREMENTS, checks=CHECKS, files=dict(CHECK_FILES))
    wt = repo.new_candidate("c1")
    for rel, text in CANDIDATES["correct"].items():
        (wt.path / rel).write_text(text)
    commit = wt.commit_all("candidate")
    out = verify(conn, repo, cs, commit, allow_unsandboxed=True)
    assert out.audit.block == (), out.audit.block
    assert out.verdict is Verdict.PASS


# ---- hunt: unbounded integer parsing of candidate-controlled runner output --------------------
@pytest.mark.xfail(strict=True, reason="OPEN BUG ORACLE-2: pytest _summary_counts int()s an unbounded digit run from candidate-written stdout; ValueError escapes verify")
def test_pytest_summary_counts_survives_huge_digit_run():
    """Candidate code (in-process with pytest) can write a summary-shaped line to fd 1 from an
    atexit hook, after pytest's own summary; the oracle int()s the digits and crashes."""
    from hera.oracle.adapters.pytest_adapter import _summary_counts
    stdout = b"1 passed in 0.01s\n" + b"9" * 5000 + b" passed in 0.01s\n"
    assert _summary_counts(stdout, False) is None or isinstance(_summary_counts(stdout, False), dict)


@pytest.mark.xfail(strict=True, reason="OPEN BUG ORACLE-3: node _parse_tap int()s a '# fail <digits>' line a candidate can print; ValueError escapes verify")
def test_node_tap_parse_survives_candidate_printed_count_line():
    """Whatever a check child prints reaches the TAP stream as '# <line>', so a candidate's
    console.log('fail ' + '9'.repeat(5000)) becomes a '# fail <digits>' count line."""
    from hera.oracle.adapters.node_adapter import _parse_tap
    tap = (b"TAP version 13\n# fail " + b"9" * 5000 + b"\nok 1 - foo\n1..1\n"
           b"# tests 1\n# suites 0\n# pass 1\n# fail 0\n# cancelled 0\n# skipped 0\n# todo 0\n")
    t = _parse_tap(tap, False)
    assert t is not None and t.counts["fail"] == 0


# ---- hunt: deeply nested suites crash the node result evaluation ------------------------------
@pytest.mark.xfail(strict=True, reason="OPEN BUG ORACLE-4: node _evaluate walk() recurses per nested testsuite; candidate-registered deep describe() nesting raises RecursionError out of verify")
def test_node_evaluate_survives_deeply_nested_suites():
    """Candidate code imported by a check can register nested describe() blocks; node's junit
    reporter nests one <testsuite> per level and _evaluate's walk() recurses once per level."""
    import xml.etree.ElementTree as ET
    from types import SimpleNamespace
    from hera.oracle.adapters.node_adapter import _evaluate, _parse_tap
    depth = 3000
    xml = ("<testsuites>" + '<testsuite name="foo">' + '<testsuite name="s">' * (depth - 1)
           + '<testcase name="leaf" time="0"/>' + "</testsuite>" * depth + "</testsuites>")
    root = ET.fromstring(xml)
    tap = _parse_tap(b"TAP version 13\nok 1 - foo\n1..1\n# tests 1\n# suites 0\n# pass 1\n"
                     b"# fail 0\n# cancelled 0\n# skipped 0\n# todo 0\n", False)
    rr = SimpleNamespace(timed_out=False, returncode=0, stdout=b"", truncated=False)
    run = _evaluate(rr, root, tap, "_hera_checks/visible/a.test.mjs")
    assert run.parsed


# ---- hunt: twin search on a large repository ----------------------------------------------------
@pytest.mark.xfail(strict=True, reason="OPEN BUG ORACLE-5: twin search reads the whole non-protected tree via read_tree's 64 MB cap; a large repo plus a model-given twin_pattern raises WorkspaceError out of verify")
def test_twin_search_on_large_tree_does_not_crash_audit(toy):
    """twin_pattern comes from the implementer's submit call; with it, the audit reads every
    non-protected file of the commit through read_tree's 64 MB cap, which raises."""
    from hera.oracle.audit import audit
    wt = toy.repo.new_candidate("bigtwin")
    (wt.path / "data").mkdir()
    (wt.path / "data" / "blob.txt").write_bytes(b"x" * (65 * 1024 * 1024))
    (wt.path / "calc.py").write_text((wt.path / "calc.py").read_text() + "\n# twin\n")
    commit = wt.commit_all("candidate")
    rep = audit(toy.repo, toy.base, commit, AD, twin_pattern="# twin")
    assert any(f.rule == "twin_remaining" for f in rep.flags)
