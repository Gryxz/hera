"""Regression tests for bugs found in hera.agent.tools / loop / orchestrator by the cheap sweep."""
from hera.agent.tools import ToolBox
from hera.privacy.labels import LabelStore
from hera.privacy.policy import Policy
from hera.types import RepoClass, ToolCall


def _box(conn, toy):
    wt = toy.repo.new_candidate("cheap-w1")
    tb = ToolBox(wt, repo_id="toy", label_store=LabelStore(conn),
                 policy=Policy(repos={"toy": (None, RepoClass.PUBLIC)}), allow_unsandboxed=True)
    return tb, wt.path


def _call(tb, n, name, **args):
    return tb.execute(ToolCall(f"c{n}", name, args), artefact_id=f"r{n}").data.decode()


def test_replace_in_file_rejects_overlapping_matches(conn, toy):
    """'aa' occurs at two places in 'aaa' (overlapping); str.count says 1, so the edit used to be
    applied to the first one although the tool promises 'old must occur exactly once'."""
    tb, root = _box(conn, toy)
    (root / "o.txt").write_text("aaa")
    out = _call(tb, 1, "replace_in_file", path="o.txt", old="aa", new="X")
    assert out.startswith("error:")
    assert (root / "o.txt").read_text() == "aaa"


def test_replace_in_file_single_match_still_works(conn, toy):
    tb, root = _box(conn, toy)
    (root / "o.txt").write_text("abcabd")
    assert _call(tb, 1, "replace_in_file", path="o.txt", old="abc", new="X").startswith("ok:")
    assert (root / "o.txt").read_text() == "Xabd"
