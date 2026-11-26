"""Bug 47: the file tools must not follow a parent directory that is swapped for a symlink
between the path check and the open (a process left running in the worktree could do this)."""
import os

import pytest

from hera.agent import tools as tools_mod
from hera.agent.tools import ToolBox
from hera.privacy.labels import LabelStore
from hera.privacy.policy import Policy
from hera.types import RepoClass, ToolCall

pytestmark = pytest.mark.skipif(not hasattr(os, "symlink"), reason="no symlinks")


class Rig:
    def __init__(self, conn, toy, name):
        self.wt = toy.repo.new_candidate(name)
        self.tb = ToolBox(self.wt, repo_id="toy", label_store=LabelStore(conn),
                          policy=Policy(repos={"toy": (None, RepoClass.PUBLIC)}), allow_unsandboxed=True)
        self.root = self.wt.path
        self.n = 0

    def text(self, name, **args) -> str:
        self.n += 1
        return self.tb.execute(ToolCall(f"c{self.n}", name, args), artefact_id=f"r{self.n}").data.decode()


@pytest.fixture
def swap(conn, toy, tmp_path, monkeypatch):
    """A worktree with d/secret.txt inside, and an outside directory with its own secret.txt. Right
    after the path check, d is replaced by a symlink to the outside directory."""
    rig = Rig(conn, toy, "swap47")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("OUTSIDE SECRET\n")
    (rig.root / "d").mkdir()
    (rig.root / "d" / "secret.txt").write_text("inside decoy\n")
    real_locate = tools_mod._locate

    def racing_locate(base, rel, **kw):
        out = real_locate(base, rel, **kw)
        d = rig.root / "d"
        if not os.path.islink(d):
            os.rename(d, rig.root / "d_real")
            os.symlink(str(outside), d)
        return out
    monkeypatch.setattr(tools_mod, "_locate", racing_locate)
    return rig, outside


def test_read_file_does_not_follow_a_swapped_parent(swap):
    rig, _ = swap
    r = rig.text("read_file", path="d/secret.txt")
    assert "OUTSIDE SECRET" not in r and r.startswith("error:"), r


def test_write_file_does_not_follow_a_swapped_parent(swap):
    rig, outside = swap
    r = rig.text("write_file", path="d/pwned.py", content="x")
    assert r.startswith("error:"), r
    assert sorted(os.listdir(outside)) == ["secret.txt"]


def test_write_file_does_not_truncate_through_a_swapped_parent(swap):
    rig, outside = swap
    r = rig.text("write_file", path="d/secret.txt", content="x")
    assert r.startswith("error:"), r
    assert (outside / "secret.txt").read_text() == "OUTSIDE SECRET\n"


def test_replace_does_not_follow_a_swapped_parent(swap):
    rig, outside = swap
    r = rig.text("replace_in_file", path="d/secret.txt", old="SECRET", new="x")
    assert r.startswith("error:"), r
    assert (outside / "secret.txt").read_text() == "OUTSIDE SECRET\n"


def test_list_files_does_not_follow_a_swapped_parent(swap):
    rig, _ = swap
    r = rig.text("list_files", path="d")
    assert "secret.txt" not in r and r.startswith("error:"), r


def test_search_does_not_follow_a_swapped_parent(swap):
    rig, _ = swap
    r = rig.text("search", text="SECRET", path="d")
    assert "OUTSIDE" not in r, r


def test_search_from_the_top_does_not_follow_a_swapped_subdirectory(swap):
    rig, _ = swap
    rig.text("list_files", path=".")          # triggers the swap
    assert "OUTSIDE" not in rig.text("search", text="SECRET")


def test_new_parent_directories_are_still_created_inside(conn, toy):
    rig = Rig(conn, toy, "mk47")
    assert rig.text("write_file", path="a/b/c.txt", content="hi").startswith("ok:")
    assert (rig.root / "a" / "b" / "c.txt").read_text() == "hi"
