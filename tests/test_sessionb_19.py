"""A line longer than the 64 KB read budget is counted as one line: read_file says plainly that it was
cut, the next call starts at the next real line, and search uses the same line numbers."""
from test_agent_tools import Rig

import pytest


@pytest.fixture
def rig(conn, toy):
    return Rig(conn, toy)


def test_overlong_line_is_one_line(rig):
    (rig.root / "big.txt").write_text("a" * 100000 + "\nEND\n")
    out = rig.text("read_file", path="big.txt")
    assert len(out.encode()) <= 64 * 1024
    assert "line 1 is too long to show in full" in out
    assert out.rstrip().endswith("[truncated; continue with start_line=2]")
    assert rig.text("read_file", path="big.txt", start_line=2) == "END\n"
    assert rig.text("read_file", path="big.txt", start_line=3) == "(no lines in that range)"
    assert rig.text("search", text="END") == "big.txt:2: END"


def test_overlong_line_after_short_lines(rig):
    (rig.root / "mix.txt").write_text("one\ntwo\n" + "b" * 200000 + "\nthree\n")
    out = rig.text("read_file", path="mix.txt")
    assert out == "one\ntwo\n[truncated; continue with start_line=3]"
    out = rig.text("read_file", path="mix.txt", start_line=3)
    assert "line 3 is too long to show in full" in out and out.rstrip().endswith("start_line=4]")
    assert rig.text("read_file", path="mix.txt", start_line=4) == "three\n"
    assert rig.text("search", text="three") == "mix.txt:4: three"


def test_search_counts_only_newlines(rig):
    (rig.root / "ff.txt").write_text("x\x0cy\nneedle\n")
    assert rig.text("search", text="needle") == "ff.txt:2: needle"
    assert rig.text("read_file", path="ff.txt", start_line=2) == "needle\n"
