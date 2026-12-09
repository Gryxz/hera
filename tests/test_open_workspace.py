"""Open bugs found in hera.workspace: removing a tree that candidate code wrote into. Invented data only.

Each test is marked xfail(strict=True) with an "OPEN BUG WORKSPACE-<n>" reason: it fails on the current
code and must start passing once the bug is fixed (then remove the marker).
"""
from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from hera.oracle.adapters.pytest_adapter import PytestAdapter
from hera.oracle.checkstore import freeze
from hera.oracle.contract_runner import _force_rm
from hera.oracle.verify import run_baseline, verify
from hera.types import Verdict as V
from hera.workspace import TaskRepo, _rm_tree
from toyrepo import CHECK_FILES, CHECKS, CORRECT_CALC, REQUIREMENTS

# Root ignores permission bits: a folder taken to 0o500 or 0 locks nothing, so the bugs cannot show.
needs_non_root = pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0,
                                    reason="root ignores permission bits")
REMOVERS = pytest.mark.parametrize("remove", [_rm_tree, _force_rm], ids=["_rm_tree", "_force_rm"])
_BASELINE = []


def _mode(p) -> int:
    return stat.S_IMODE(os.stat(p).st_mode)


def _victims(tmp_path):
    """A file and a folder outside every tree removed below, both kept read-only on purpose."""
    outside = tmp_path / "outside"
    outside.mkdir()
    f = outside / "keep.txt"
    f.write_text("invented, read-only on purpose\n")
    os.chmod(f, 0o400)
    d = outside / "frozen"
    d.mkdir()
    os.chmod(d, 0o500)
    return f, d


def _baseline(toy):
    """The base commit of every toy is identical, so the baseline is computed once per session."""
    if not _BASELINE:
        _BASELINE.append(run_baseline(toy.repo, PytestAdapter(), allow_unsandboxed=True))
    return _BASELINE[0]


# ---- WORKSPACE-1 --------------------------------------------------------------------------------
@needs_non_root
@REMOVERS
def test_removal_never_chmods_through_a_symlink_in_the_tree(tmp_path, remove):
    f, d = _victims(tmp_path)
    for name, target in (("a", f), ("b", d)):    # one link per folder: each is the first to fail there
        planted = tmp_path / "tree" / name
        planted.mkdir(parents=True)
        os.symlink(target, planted / "link")
        os.chmod(planted, 0o500)                 # the link cannot be unlinked until the folder is opened up
    remove(tmp_path / "tree")
    assert not os.path.lexists(tmp_path / "tree")
    assert (oct(_mode(f)), oct(_mode(d))) == (oct(0o400), oct(0o500))


@needs_non_root
@REMOVERS
def test_removal_never_chmods_a_hard_link_to_a_file_outside_the_tree(tmp_path, remove):
    f, _d = _victims(tmp_path)
    planted = tmp_path / "tree" / "a"
    planted.mkdir(parents=True)
    os.link(f, planted / "same-file")            # one inode: a chmod of the link is a chmod of f
    os.chmod(planted, 0o500)
    remove(tmp_path / "tree")
    assert not os.path.lexists(tmp_path / "tree")
    assert oct(_mode(f)) == oct(0o400)


@needs_non_root
def test_a_symlink_given_as_the_tree_is_neither_followed_nor_removed(tmp_path):
    _f, d = _victims(tmp_path)
    os.symlink(d, tmp_path / "link")
    _rm_tree(tmp_path / "link")                  # rmtree refuses a link; nothing may be chmodded through it
    assert os.path.islink(tmp_path / "link") and oct(_mode(d)) == oct(0o500)


PLANT = ("import os\n"
         "for name, target in (('a', {file!r}), ('b', {folder!r})):\n"
         "    os.mkdir(name)\n"
         "    os.symlink(target, name + '/link')\n"
         "    os.chmod(name, 0o500)\n")


@needs_non_root
def test_verify_cleanup_leaves_files_outside_the_checkouts_alone(conn, toy, tmp_path):
    f, d = _victims(tmp_path)
    cs = freeze(conn, task_id="toy", requirements=REQUIREMENTS, checks=CHECKS, files=dict(CHECK_FILES))
    commit = toy.candidate({"calc.py": PLANT.format(file=str(f), folder=str(d)) + CORRECT_CALC})
    # cleanup=False keeps the checkouts, to show the candidate's code (run under the sandbox where
    # there is one) planted its links; they are then removed exactly as verify()'s finally does.
    out = verify(conn, toy.repo, cs, commit, allow_unsandboxed=True, baseline=_baseline(toy), cleanup=False)
    assert out.verdict is V.PASS
    checkouts = sorted((toy.repo.root / "verify").iterdir())
    assert len(checkouts) == 3 and all(os.path.islink(c / n / "link") for c in checkouts for n in "ab")
    for c in checkouts:
        toy.repo.cleanup_verification(c)
    assert list((toy.repo.root / "verify").iterdir()) == []
    assert (oct(_mode(f)), oct(_mode(d))) == (oct(0o400), oct(0o500))


# ---- WORKSPACE-2 --------------------------------------------------------------------------------
def _unlock(root) -> None:
    """Test cleanup only: owner rwx back on every real folder under ``root``, so tmp_path can go."""
    if not os.path.isdir(root) or os.path.islink(root):
        return
    os.chmod(root, 0o700)
    for dirpath, dirnames, _files in os.walk(root):
        for n in dirnames:
            if not os.path.islink(os.path.join(dirpath, n)):
                os.chmod(os.path.join(dirpath, n), 0o700)


@needs_non_root
@REMOVERS
@pytest.mark.parametrize("locked", ["inner", "top"])
def test_a_folder_with_no_permissions_does_not_stop_removal(tmp_path, remove, locked):
    tree = tmp_path / "tree"
    (tree / "d" / "e").mkdir(parents=True)
    (tree / "d" / "e" / "f.txt").write_text("invented\n")
    os.chmod(tree / "d" if locked == "inner" else tree, 0)
    try:
        remove(tree)
        assert not os.path.lexists(tree)
    finally:
        _unlock(tree)


@needs_non_root
def test_locked_folders_at_every_depth_and_a_link_among_them(tmp_path):
    f, _d = _victims(tmp_path)
    tree = tmp_path / "tree"
    deep = tree / "a" / "b" / "c"
    deep.mkdir(parents=True)
    (deep / "f.txt").write_text("invented\n")
    os.symlink(f, deep / "link")
    os.chmod(deep, 0o300)                        # cannot be listed
    os.chmod(tree / "a" / "b", 0)
    os.chmod(tree / "a", 0o100)                  # can be passed through, not listed
    try:
        _rm_tree(tree)
        assert not os.path.lexists(tree) and oct(_mode(f)) == oct(0o400)
    finally:
        _unlock(tree)


@needs_non_root
def test_the_folder_holding_the_tree_is_opened_when_removing_the_tree_needs_it(tmp_path):
    holder = tmp_path / "checkout"               # candidate code may take write access off its own cwd
    (holder / "_hera_checks" / "x").mkdir(parents=True)
    os.chmod(holder, 0o500)
    try:
        _rm_tree(holder / "_hera_checks")
        assert not os.path.lexists(holder / "_hera_checks")
    finally:
        _unlock(holder)


LOCK = "import os\nos.makedirs('locked/inner')\nos.chmod('locked', 0)\n"


@needs_non_root
def test_verify_returns_a_verdict_when_the_candidate_locks_a_folder(conn, toy, monkeypatch):
    cs = freeze(conn, task_id="toy", requirements=REQUIREMENTS, checks=CHECKS, files=dict(CHECK_FILES))
    commit = toy.candidate({"calc.py": LOCK + CORRECT_CALC})
    baseline = _baseline(toy)                    # before the spy: the baseline has checkouts of its own
    locked = []                                  # the mode of 'locked' in each checkout verify() removes
    remove = TaskRepo.cleanup_verification

    def spy(self, path):
        locked.append(oct(_mode(Path(path) / "locked")))
        return remove(self, path)
    monkeypatch.setattr(TaskRepo, "cleanup_verification", spy)
    try:
        out = verify(conn, toy.repo, cs, commit, allow_unsandboxed=True, baseline=baseline)
        assert out.verdict is V.PASS and locked == [oct(0)] * 3
        assert list((toy.repo.root / "verify").iterdir()) == []
    finally:
        _unlock(toy.repo.root / "verify")
