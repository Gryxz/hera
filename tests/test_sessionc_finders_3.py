"""Windows setup text fixes.

1. When ~/hera already exists, setup-windows.ps1 must not send a user with an unzipped (non-git) copy to
   update-from-bundle.sh, which only works in a git clone.
2. docs/SETUP-WINDOWS.md must not tell users to type a bare `hera ...`: it is not on PATH unless they took the
   optional shortcut (default No).
PowerShell cannot run here, so the .ps1 is checked as text; its fixed bash literal is run with bash.
"""
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PS1 = (ROOT / "scripts" / "setup-windows.ps1").read_text(encoding="ascii")
DOC = (ROOT / "docs" / "SETUP-WINDOWS.md").read_text(encoding="utf-8")


def _copy_literal():
    m = re.search(r"--cd \$Root --exec bash -c '([^']*)'", PS1)
    assert m
    return m.group(1)


def _run_copy(tmp_path, make):
    home, src = tmp_path / "home", tmp_path / "src"
    home.mkdir(); src.mkdir(); (src / "README.md").write_text("x")
    make(home)
    r = subprocess.run(["bash", "-c", _copy_literal()], cwd=src, env={"HOME": str(home), "PATH": "/usr/bin:/bin"})
    return r.returncode


def _messages():
    """Exit code -> the Write-Host text the script prints for it."""
    out = {}
    for code, msg in re.findall(r"\$LASTEXITCODE -eq (\d+)\) \{ Write-Host \"([^\"]*)\"", PS1):
        out[int(code)] = msg
    return out


def test_fresh_home_is_copied(tmp_path):
    assert _run_copy(tmp_path, lambda h: None) == 0
    assert (tmp_path / "home" / "hera" / "README.md").exists()


def test_unzipped_existing_copy_is_not_sent_to_update_from_bundle(tmp_path):
    code = _run_copy(tmp_path, lambda h: (h / "hera").mkdir())
    msg = _messages().get(code)
    assert msg and "already exists" in msg, (code, msg)
    assert "update-from-bundle.sh" not in msg
    assert "mv ~/hera" in msg and "run this again" in msg


def test_git_clone_existing_copy_still_points_to_update_from_bundle(tmp_path):
    code = _run_copy(tmp_path, lambda h: (h / "hera" / ".git").mkdir(parents=True))
    msg = _messages().get(code)
    assert msg and "already exists" in msg and "update-from-bundle.sh" in msg, (code, msg)


def test_existing_copy_is_never_overwritten(tmp_path):
    def make(h):
        (h / "hera").mkdir(); (h / "hera" / "keep").write_text("old")
    _run_copy(tmp_path, make)
    assert (tmp_path / "home" / "hera" / "keep").read_text() == "old"
    assert not (tmp_path / "home" / "hera" / "README.md").exists()


def test_doc_never_tells_users_to_type_bare_hera():
    bare = re.findall(r"`hera [^`]*`", DOC)
    assert not bare, bare
    assert "`~/hera/.venv/bin/hera doctor --report`" in DOC
