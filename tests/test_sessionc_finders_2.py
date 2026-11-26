"""scripts/setup-linux.sh: RHEL-family Python gate, WSL2 Fix line with an existing ~/hera, alias prompt answers.

Uses the recording PATH stubs from test_setup_linux.py; nothing is installed for real.
"""
from pathlib import Path

import pytest

from test_setup_linux import (DNF_ALL, FEDORA, PM_WORDS, ROCKY, WSL_KERNEL, _calls, _env, _run, _shown,
                              needs_bash, needs_pty)

ROCKY9 = 'PRETTY_NAME="Rocky Linux 9.4 (Blue Onyx)"\nID="rocky"\nID_LIKE="rhel centos fedora"\nVERSION_ID="9.4"\n'
ALMA10 = 'PRETTY_NAME="AlmaLinux 10.0"\nID="almalinux"\nID_LIKE="rhel centos fedora"\nVERSION_ID="10.0"\n'
AMZN = 'PRETTY_NAME="Amazon Linux 2023"\nID="amzn"\nID_LIKE="fedora"\nVERSION_ID="2023"\n'
FEDORA36 = 'PRETTY_NAME="Fedora Linux 36"\nID=fedora\nVERSION_ID=36\n'


# ---- RHEL clones: never install a python3 that setup then rejects ---------------------------------

@needs_bash
@pytest.mark.parametrize("osr", [ROCKY9, ROCKY, AMZN, FEDORA36])
@pytest.mark.parametrize("args", [("--check-only",), ("--yes", "--no")])
def test_old_dnf_python_is_refused_before_any_install(tmp_path, osr, args):
    env, log = _env(tmp_path, os_release=osr, have=(), pms=("dnf",), py="3 9")
    r = _run(env, *args)
    assert r.returncode == 1, r.stdout + r.stderr
    assert _calls(log, *PM_WORDS) == [], log.read_text()
    assert "older than 3.11" in r.stdout and "Fix:" in r.stdout
    assert _shown(r.stdout) == []


@needs_bash
@pytest.mark.parametrize("osr", [ALMA10, FEDORA])
def test_new_enough_dnf_distro_still_installs_python(tmp_path, osr):
    env, log = _env(tmp_path, os_release=osr, have=(), pms=("dnf",))
    r = _run(env, "--yes", "--no")
    assert r.returncode == 0, r.stdout + r.stderr
    assert [l.strip() for l in _calls(log, "sudo")] == ["sudo dnf install -y " + " ".join(DNF_ALL)]


@needs_bash
def test_rhel_clone_with_python_present_installs_other_tools(tmp_path):
    env, log = _env(tmp_path, os_release=ROCKY9, have=("python3", "venv", "git"), pms=("dnf",))
    r = _run(env, "--yes", "--no")
    assert r.returncode == 0, r.stdout + r.stderr
    assert [l.strip() for l in _calls(log, "sudo")] == ["sudo dnf install -y bubblewrap"]


# ---- WSL2: the Fix line must not copy into an existing ~/hera ----------------------------------------

def _wsl_run(tmp_path, existing):
    win = tmp_path.resolve() / "win"
    env, log = _env(tmp_path, kernel=WSL_KERNEL, wsl_conf=f"[automount]\nroot = {win}/\n")
    if existing:
        (Path(env["HOME"]) / "hera").mkdir()
    r = _run(env, "--yes", repo_under=win / "c" / "hera")
    fixes = [l.strip()[len("Fix: "):] for l in r.stdout.splitlines() if l.strip().startswith("Fix: ")]
    return r, fixes, log


@needs_bash
def test_wsl2_fix_moves_existing_hera_aside_first(tmp_path):
    r, fixes, log = _wsl_run(tmp_path, existing=True)
    assert r.returncode == 1 and "already exists" in r.stdout
    assert fixes and all(not f.startswith("cp -r") for f in fixes), fixes
    joined = " ".join(fixes)
    assert joined.index("mv ~/hera ") < joined.index("cp -r ")
    assert _calls(log, *PM_WORDS) == []


@needs_bash
def test_wsl2_fix_plain_copy_when_no_hera_yet(tmp_path):
    r, fixes, _ = _wsl_run(tmp_path, existing=False)
    assert r.returncode == 1 and "already exists" not in r.stdout
    assert len(fixes) == 1 and fixes[0].startswith("cp -r ") and "mv " not in fixes[0]


# ---- one yes rule for both prompts ------------------------------------------------------------------

@needs_pty
@pytest.mark.parametrize("ans,added", [("Yes\n", True), ("yEs\n", True), ("y\n", True), ("YES\n", True),
                                       ("n\n", False), ("\n", False), ("yesplease\n", False)])
def test_alias_prompt_accepts_any_case_yes(tmp_path, ans, added):
    env, _ = _env(tmp_path, setup_cmd=False)
    r = _run(env, tty=ans)
    assert r.returncode == 0, r.stdout + r.stderr
    rc = Path(env["HOME"]) / ".bashrc"
    assert (rc.exists() and "# added by HERA setup" in rc.read_text()) == added


@needs_pty
@pytest.mark.parametrize("ans", ["Yes\n", "yEs\n"])
def test_install_prompt_accepts_any_case_yes(tmp_path, ans):
    env, log = _env(tmp_path, have=("python3", "venv", "git"), setup_cmd=False)
    r = _run(env, "--no", tty=ans)
    assert r.returncode == 0, r.stdout + r.stderr
    assert _calls(log, "sudo")[-1].endswith("bubblewrap")
