"""update-from-bundle.sh must accept a bundle path relative to where the user ran it."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "update-from-bundle.sh"

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")


def _git(cwd, *args):
    env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
         "-c", "init.defaultBranch=integration", *args],
        cwd=cwd, check=True, capture_output=True, env=env,
    )


def _setup(tmp_path):
    src = tmp_path / "src"
    (src / "scripts").mkdir(parents=True)
    shutil.copy(SCRIPT, src / "scripts" / "update-from-bundle.sh")
    _git(src, "init", "-q")
    _git(src, "checkout", "-q", "-B", "integration")
    _git(src, "add", "-A")
    _git(src, "commit", "-q", "-m", "one")
    _git(tmp_path, "clone", "-q", "-b", "integration", str(src), "clone")
    (src / "new.txt").write_text("x\n")
    _git(src, "add", "-A")
    _git(src, "commit", "-q", "-m", "two")
    dl = tmp_path / "dl"
    dl.mkdir()
    _git(src, "bundle", "create", str(dl / "hera-full.bundle"), "integration")
    return tmp_path / "clone", dl


def _run(clone, cwd, bundle_arg):
    env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)
    return subprocess.run(
        ["bash", str(clone / "scripts" / "update-from-bundle.sh"), bundle_arg],
        cwd=cwd, capture_output=True, text=True, env=env,
    )


def test_relative_bundle_path_is_resolved_from_caller_dir(tmp_path):
    clone, dl = _setup(tmp_path)
    r = _run(clone, dl, "hera-full.bundle")
    out = r.stdout + r.stderr
    assert "Bundle file not found" not in out
    assert "Bundle file is valid" in out
    assert "Code updated to" in out
    assert (clone / "new.txt").exists()
    # The temp repo has no .venv, so the script stops there on purpose.
    assert "No .venv found." in out


def test_missing_bundle_still_reported(tmp_path):
    clone, dl = _setup(tmp_path)
    r = _run(clone, dl, "nope.bundle")
    assert r.returncode == 1
    assert "Bundle file not found: nope.bundle" in r.stdout
