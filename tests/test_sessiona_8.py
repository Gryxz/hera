"""Readable paths of a command pack: on a case-insensitive disk (the macOS default) a path typed in
another letter case names the same directory, so it must not slip past the home and HERA_HOME checks
(docs/TOOLS.md section 8)."""
import os
import sys

import pytest

from hera.toolpacks import runtime as R


def _case_insensitive(d) -> bool:
    d = str(d)
    return os.path.exists(d.swapcase()) or os.path.exists(os.path.join(os.path.dirname(d),
                                                                       os.path.basename(d).swapcase()))


needs_case_insensitive = pytest.mark.skipif(sys.platform != "darwin", reason="needs macOS")


@needs_case_insensitive
def test_other_case_of_hera_home_is_refused(tmp_path, monkeypatch):
    base = os.path.realpath(tmp_path)
    hh = os.path.join(base, "herahome")
    os.makedirs(os.path.join(hh, "work", "othertask"))
    if not _case_insensitive(hh):
        pytest.skip("temp volume is case-sensitive")
    monkeypatch.setenv("HERA_HOME", hh)
    assert R.readable_path_problem(hh) is not None
    for p in (os.path.join(base, "HERAHOME"), os.path.join(base, "HeraHome", "work")):
        assert R.readable_path_problem(p) is not None, p
    # a HERA_HOME given in odd case still protects the real directory
    assert R.readable_path_problem(hh, home=os.path.join(base, "HERAHOME")) is not None
    # the right case of an unrelated directory stays allowed
    ok = os.path.join(base, "ok")
    os.mkdir(ok)
    assert R.readable_path_problem(ok) is None


@needs_case_insensitive
def test_other_case_of_the_home_directory_is_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("HERA_HOME", str(tmp_path / "hh"))
    home = os.path.realpath(os.path.expanduser("~"))
    if not _case_insensitive(home):
        pytest.skip("home volume is case-sensitive")
    parts = home.split(os.sep)
    for p in (home.swapcase(), os.sep + parts[1].lower(), os.sep + parts[1].upper()):
        if p != home and os.path.exists(p):
            assert R.readable_path_problem(p) is not None, p


@needs_case_insensitive
def test_an_unreadable_path_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("HERA_HOME", str(tmp_path / "hh"))
    monkeypatch.setattr(R.os, "open", lambda *a, **k: (_ for _ in ()).throw(OSError("no")))
    ok = os.path.realpath(tmp_path)
    assert R.readable_path_problem(ok) == "cannot be checked"
