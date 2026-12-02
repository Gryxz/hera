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
