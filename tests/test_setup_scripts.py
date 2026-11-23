"""The Mac setup scripts: syntax, shellcheck (if installed), and --check-only/--help under stub commands."""
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SETUP = ROOT / "scripts" / "setup-mac.sh"
UPDATE = ROOT / "scripts" / "update-from-bundle.sh"
BASH = shutil.which("bash")
needs_bash = pytest.mark.skipif(BASH is None, reason="needs bash")  # native Windows has none



def _stub(path: Path, body: str) -> None:
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def _env(tmp_path, *, arch="arm64", translated="0", xcode=True, git="git version 2.39.5 (Apple Git-154)",
         pythons=None, brew=False):
    """A PATH holding only recording stubs plus the few real tools the script needs."""
    pythons = pythons or {}
    stubs, real = tmp_path / "stubs", tmp_path / "real"
    stubs.mkdir()
    real.mkdir()
    log = tmp_path / "calls.log"
    log.write_text("")
    for t in ["dirname", "sed", "grep", "mktemp", "rm", "cat", "env", "head", "tail", "tr", "sort", "date", "id", "mkdir", "touch"]:
        w = shutil.which(t, path="/usr/bin:/bin")
        if w:
            (real / t).symlink_to(w)
    rec = f'echo "$(basename "$0") $*" >> {log}\n'
    _stub(stubs / "uname", rec + f'[ "$1" = -m ] && echo {arch} || echo Darwin\n')
    _stub(stubs / "sysctl", rec + ('echo ' + translated + "\n" if translated is not None else "exit 1\n"))
    _stub(stubs / "xcode-select", rec + ("echo /Library/Developer/CommandLineTools\n" if xcode else "exit 2\n"))
    _stub(stubs / "git", rec + f'echo "{git}"\n')
    for name, info in pythons.items():
        _stub(stubs / name, rec + f'echo "{info}"\n')
    for bad in ("sudo", "curl", "wget", "pip"):
        _stub(stubs / bad, rec + "exit 0\n")
    brewp = tmp_path / "homebrew" / "bin" / "brew"
    if brew:
        brewp.parent.mkdir(parents=True)
        _stub(brewp, rec + "exit 0\n")
    env = {
        "PATH": f"{stubs}:{real}", "HOME": str(tmp_path / "home"), "HERA_HOME": str(tmp_path / "hh"),
        "SHELL": "/bin/zsh",
        "HERA_SETUP_BREW": str(brewp), "HERA_SETUP_BREW_PREFIX": str(tmp_path / "homebrew"),
    }
    return env, log


def _run(env, *args):
    """Run a copy of the script in an empty fake repo (no .venv), so no real install or doctor is touched."""
    repo = Path(env["HOME"]).parent / "repo"
    (repo / "scripts").mkdir(parents=True, exist_ok=True)
    copy = repo / "scripts" / "setup-mac.sh"
    shutil.copy(SETUP, copy)
    return subprocess.run([BASH, str(copy), *args], env=env, capture_output=True, text=True, timeout=60,
                          stdin=subprocess.DEVNULL)


def _fake_installed(env):
    """Make the fake repo look set up: stub .venv python/hera and an existing HERA home."""
    repo = Path(env["HOME"]).parent / "repo"
    vb = repo / ".venv" / "bin"
    vb.mkdir(parents=True, exist_ok=True)
    _stub(vb / "python", 'case "$1" in -c) echo "3 12 arm64";; *) exit 0;; esac\n')
    _stub(vb / "hera", "echo ready; exit 0\n")
    Path(env["HERA_HOME"]).mkdir(parents=True, exist_ok=True)
    (Path(env["HERA_HOME"]) / "state.sqlite").write_text("")
    Path(env["HOME"]).mkdir(parents=True, exist_ok=True)


def _assert_safe(log):
    calls = log.read_text()
    for word in ("sudo", "curl", "wget", "install"):
        assert word not in calls, calls


@needs_bash
@pytest.mark.parametrize("script", [SETUP, UPDATE])
def test_bash_syntax(script):
    assert subprocess.run([BASH, "-n", str(script)], capture_output=True).returncode == 0


@needs_bash
def test_shellcheck_if_installed():
    sc = shutil.which("shellcheck")
    if sc:
        for s in (SETUP, UPDATE):
            r = subprocess.run([sc, "-S", "warning", str(s)], capture_output=True, text=True)
            assert r.returncode == 0, r.stdout


@needs_bash
def test_help_lists_every_flag(tmp_path):
    env, _ = _env(tmp_path)
    r = _run(env, "--help")
    assert r.returncode == 0
    for flag in ("--check-only", "--dev", "--rebuild", "--yes", "--no", "--help"):
        assert flag in r.stdout


@needs_bash
def test_arm64_ok(tmp_path):
    env, log = _env(tmp_path, pythons={"python3.12": "3 12 arm64"})
    r = _run(env, "--check-only")
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.stdout.count("✓") == 3 and "✗" not in r.stdout
    assert "Python 3.12" in r.stdout
    _assert_safe(log)


@needs_bash
def test_rosetta_translated_fails_with_fix(tmp_path):
    env, log = _env(tmp_path, translated="1", pythons={"python3.12": "3 12 arm64"})
    r = _run(env, "--check-only")
    assert r.returncode == 1
    assert "✗" in r.stdout and "Rosetta" in r.stdout and "Fix:" in r.stdout
    assert "Open using Rosetta" in r.stdout
    _assert_safe(log)


@needs_bash
def test_rosetta_seen_as_x86_64_still_reports_rosetta(tmp_path):
    # On a real Mac under Rosetta, uname -m says x86_64; the Rosetta check must come first.
    env, _ = _env(tmp_path, arch="x86_64", translated="1", pythons={"python3.12": "3 12 arm64"})
    r = _run(env, "--check-only")
    assert r.returncode == 1 and "Rosetta" in r.stdout and "Fix:" in r.stdout
    assert "not Apple Silicon" not in r.stdout


@needs_bash
@pytest.mark.parametrize("translated", [None, "0"])
def test_real_intel_mac(tmp_path, translated):
    env, _ = _env(tmp_path, arch="x86_64", translated=translated, pythons={"python3.12": "3 12 arm64"})
    r = _run(env, "--check-only")
    assert r.returncode == 1 and "not Apple Silicon" in r.stdout and "Rosetta" not in r.stdout


@needs_bash
def test_sysctl_absent_is_not_rosetta(tmp_path):
    env, _ = _env(tmp_path, translated=None, pythons={"python3.12": "3 12 arm64"})
    assert _run(env, "--check-only").returncode == 0


@needs_bash
def test_intel_mac_fails(tmp_path):
    env, _ = _env(tmp_path, arch="x86_64", pythons={"python3.12": "3 12 arm64"})
    r = _run(env, "--check-only")
    assert r.returncode == 1 and "Apple Silicon" in r.stdout


@needs_bash
def test_no_command_line_tools(tmp_path):
    env, _ = _env(tmp_path, xcode=False, pythons={"python3.12": "3 12 arm64"})
    r = _run(env, "--check-only")
    assert r.returncode == 1 and "Fix: xcode-select --install" in r.stdout


@needs_bash
def test_old_git_fails(tmp_path):
    env, _ = _env(tmp_path, git="git version 2.20.1", pythons={"python3.12": "3 12 arm64"})
    r = _run(env, "--check-only")
    assert r.returncode == 1 and "too old" in r.stdout


@needs_bash
def test_python39_only_suggests_brew(tmp_path):
    env, log = _env(tmp_path, pythons={"python3": "3 9 arm64"}, brew=True)
    r = _run(env, "--check-only")
    assert r.returncode == 1
    assert "✗" in r.stdout and "3.9" in r.stdout
    assert "Fix: " + env["HERA_SETUP_BREW"] + " install python@3.12" in r.stdout
    _assert_safe(log)  # the fix is printed, never run


@needs_bash
def test_python39_without_brew_points_to_python_org(tmp_path):
    env, _ = _env(tmp_path, pythons={"python3": "3 9 arm64"}, brew=False)
    r = _run(env, "--check-only")
    assert r.returncode == 1 and "https://www.python.org/downloads/macos/" in r.stdout
    assert "brew install" not in r.stdout


@needs_bash
def test_intel_python_fails(tmp_path):
    env, log = _env(tmp_path, pythons={"python3.12": "3 12 x86_64"}, brew=True)
    r = _run(env, "--check-only")
    assert r.returncode == 1 and "Intel" in r.stdout and "Fix:" in r.stdout
    _assert_safe(log)


@needs_bash
def test_intel_python_skipped_when_arm64_one_exists(tmp_path):
    env, _ = _env(tmp_path, pythons={"python3.13": "3 13 x86_64", "python3.12": "3 12 arm64"})
    r = _run(env, "--check-only")
    assert r.returncode == 0 and "Python 3.12" in r.stdout


@needs_bash
def test_update_script_usage_and_missing_bundle(tmp_path):
    assert subprocess.run([BASH, str(UPDATE)], capture_output=True).returncode == 2
    r = subprocess.run([BASH, str(UPDATE), str(tmp_path / "nope.bundle")], capture_output=True, text=True)
    assert r.returncode == 1 and "✗" in r.stdout and "Fix:" in r.stdout


def _full_run(tmp_path, shell, rc_name, existing):
    env, log = _env(tmp_path, pythons={"python3.12": "3 12 arm64"})
    env["SHELL"] = shell
    _fake_installed(env)
    rc = Path(env["HOME"]) / rc_name
    if existing is not None:
        rc.write_text(existing)
    r = _run(env, "--yes")
    assert r.returncode == 0, r.stdout + r.stderr
    return env, rc, r


@needs_bash
def test_alias_added_after_missing_newline(tmp_path):
    _, rc, _ = _full_run(tmp_path, "/bin/zsh", ".zshrc", "export A=1")  # no trailing newline
    lines = rc.read_text().splitlines()
    assert lines[0] == "export A=1"
    assert len(lines) == 2 and lines[1].startswith('alias hera="') and lines[1].endswith("# added by HERA setup")


@needs_bash
def test_alias_never_twice(tmp_path):
    env, rc, _ = _full_run(tmp_path, "/bin/zsh", ".zshrc", None)
    r = _run(env, "--yes")
    assert r.returncode == 0
    assert rc.read_text().count("added by HERA setup") == 1


@needs_bash
def test_alias_goes_to_bash_profile_for_bash(tmp_path):
    env, rc, _ = _full_run(tmp_path, "/bin/bash", ".bash_profile", None)
    assert "added by HERA setup" in rc.read_text()
    assert not (Path(env["HOME"]) / ".zshrc").exists()


@needs_bash
def test_no_flag_writes_nothing(tmp_path):
    env, _ = _env(tmp_path, pythons={"python3.12": "3 12 arm64"})
    _fake_installed(env)
    r = _run(env, "--no")
    assert r.returncode == 0 and "Installing HERA (this can take a few minutes)" in r.stdout
    assert not (Path(env["HOME"]) / ".zshrc").exists()
