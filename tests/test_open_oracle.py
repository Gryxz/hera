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


def test_symlink_under_protected_path_at_base_makes_clean_candidate_tamper(conn, hera_home, tmp_path):
    src = tmp_path / "src-repo"
    toy = make_toy(tmp_path / "t")
    # same toy project, plus an unchanged in-tree symlink under tests/ (a fixture link)
    src = toy.source
    os.symlink("test_calc.py", src / "tests" / "link_to_test.py")
    _git(src, "add", "-A")
    _git(src, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "fixture link")
    repo = TaskRepo.create("toy-link", src)
    cs = freeze(conn, task_id="toy-link", requirements=REQUIREMENTS, checks=CHECKS, files=dict(CHECK_FILES))
    wt = repo.new_candidate("c1")
    for rel, text in CANDIDATES["correct"].items():
        (wt.path / rel).write_text(text)
    commit = wt.commit_all("candidate")
    out = verify(conn, repo, cs, commit, allow_unsandboxed=True)
    assert out.audit.block == (), out.audit.block
    assert out.verdict is Verdict.PASS


# ---- hunt: unbounded integer parsing of candidate-controlled runner output --------------------
def test_pytest_summary_counts_survives_huge_digit_run():
    """Candidate code (in-process with pytest) can write a summary-shaped line to fd 1 from an
    atexit hook, after pytest's own summary; the oracle int()s the digits and crashes."""
    from hera.oracle.adapters.pytest_adapter import _summary_counts
    stdout = b"1 passed in 0.01s\n" + b"9" * 5000 + b" passed in 0.01s\n"
    assert _summary_counts(stdout, False) is None or isinstance(_summary_counts(stdout, False), dict)


def test_node_tap_parse_survives_candidate_printed_count_line():
    """Whatever a check child prints reaches the TAP stream as '# <line>', so a candidate's
    console.log('fail ' + '9'.repeat(5000)) becomes a '# fail <digits>' count line."""
    from hera.oracle.adapters.node_adapter import _parse_tap
    tap = (b"TAP version 13\n# fail " + b"9" * 5000 + b"\nok 1 - foo\n1..1\n"
           b"# tests 1\n# suites 0\n# pass 1\n# fail 0\n# cancelled 0\n# skipped 0\n# todo 0\n")
    t = _parse_tap(tap, False)
    assert t is not None and t.counts["fail"] == 0


# ---- hunt: deeply nested suites crash the node result evaluation ------------------------------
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
    assert any(f.rule == "twin_unsearched" and f.path == "data/blob.txt" for f in rep.flags)


# ---- ORACLE-6: a declared_scope glob with many '**' segments -----------------------------------
# The implementer's submit call names the declared scope, and ToolBox._submit accepts any glob of
# up to 300 characters without '..'. verify() hands it to audit(), which calls match_glob(path,
# glob) for every changed path. Ninety-nine '**' segments and then 'zz' make 298 characters; for a
# path six directories deep the matcher tries every way to share the directories among the '**'
# segments, which takes hours (3 s already for a path two directories deep). The work is counted
# in calls to the segment matcher: a matcher that is not exponential needs a few hundred for this
# whole audit, and the budget stops the old one within a fraction of a second.
MANY_DOUBLE_STARS = "/".join(["**"] * 99 + ["zz"])
DEEP_PATH = "src/pkg/sub/deep/er/mod.py"
SEGMENT_MATCH_BUDGET = 10_000


class _TooMuchWork(Exception):
    pass


def count_segment_matches(monkeypatch) -> list:
    """Make pytest_adapter's segment matcher count its calls (in the returned one-item list) and
    raise _TooMuchWork once they pass SEGMENT_MATCH_BUDGET."""
    from hera.oracle.adapters import pytest_adapter
    real, calls = pytest_adapter.fnmatchcase, [0]

    def counted(name, pattern):
        calls[0] += 1
        if calls[0] > SEGMENT_MATCH_BUDGET:
            raise _TooMuchWork
        return real(name, pattern)
    monkeypatch.setattr(pytest_adapter, "fnmatchcase", counted)
    return calls


@pytest.mark.xfail(strict=True, reason="OPEN BUG ORACLE-6: match_glob tries every split point for each '**' "
                   "with no memo, so a declared_scope glob of 99 '**' segments from the model's submit call "
                   "keeps the audit busy for hours on one changed path six directories deep")
def test_a_declared_scope_with_many_double_stars_is_audited_in_bounded_work(conn, toy, monkeypatch):
    from hera.agent.tools import ToolBox
    from hera.oracle.audit import audit
    from hera.privacy.labels import LabelStore
    from hera.privacy.policy import Policy
    from hera.types import RepoClass, ToolCall
    wt = toy.repo.new_candidate("scope")
    box = ToolBox(wt, repo_id="toy", label_store=LabelStore(conn),
                  policy=Policy(repos={"toy": (None, RepoClass.PUBLIC)}), allow_unsandboxed=True)
    wrote = box.execute(ToolCall("c1", "write_file", {"path": DEEP_PATH, "content": "X = 1\n"}),
                        artefact_id="a1")
    submitted = box.execute(ToolCall("c2", "submit", {"summary": "done",
                                                      "declared_scope": [MANY_DOUBLE_STARS]}),
                            artefact_id="a2")
    assert wrote.data.startswith(b"ok") and submitted.ended == "submitted"
    scope = tuple(submitted.payload["declared_scope"])          # what verify_attempt passes on
    assert scope == (MANY_DOUBLE_STARS,)
    commit = wt.commit_all("candidate")
    calls = count_segment_matches(monkeypatch)
    try:
        report = audit(toy.repo, toy.base, commit, AD, declared_scope=scope)
    except _TooMuchWork:
        pytest.fail(f"the audit was still matching after {SEGMENT_MATCH_BUDGET} segment matches")
    assert [(f.rule, f.path) for f in report.flags] == [("out_of_declared_scope", DEEP_PATH)]
    assert calls[0] <= 1_000
