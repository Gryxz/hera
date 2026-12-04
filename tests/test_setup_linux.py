"""scripts/setup-linux.sh under recording PATH stubs: the auto-install policy (OPS-X plan section 2).

Nothing here installs anything: sudo, apt-get, dnf, python3, git, bwrap and the .venv programs are
small shell stubs that append their argv to a log. "Installing" a package copies the matching stub
into the stub folder, so the script's re-check after the install sees it.
"""
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

try:
    import pty
except ImportError:  # native Windows
    pty = None

ROOT = Path(__file__).resolve().parents[1]
SETUP = ROOT / "scripts" / "setup-linux.sh"
BASH = shutil.which("bash")
needs_bash = pytest.mark.skipif(BASH is None, reason="needs bash")  # native Windows has none


def _bash_major():
    try:
        return int(subprocess.run([BASH, "-c", 'echo "${BASH_VERSINFO[0]}"'], capture_output=True, text=True).stdout.strip() or 0)
    except Exception:  # noqa: BLE001
        return 0


# macOS ships bash 3.2 (no BASH_ALIASES, no ${var@Q}); the tests that probe those need bash 4+
needs_bash4 = pytest.mark.skipif(BASH is None or _bash_major() < 4, reason="needs bash 4 or newer (macOS ships 3.2)")
needs_pty = pytest.mark.skipif(pty is None or BASH is None, reason="needs a POSIX pty")

APT_ALL = ["python3", "python3-venv", "git", "bubblewrap"]
DNF_ALL = ["python3", "git", "bubblewrap"]
UBUNTU = 'PRETTY_NAME="Ubuntu 24.04.1 LTS"\nNAME="Ubuntu"\nVERSION_ID="24.04"\nID=ubuntu\nID_LIKE=debian\n'
DEBIAN = 'PRETTY_NAME="Debian GNU/Linux 12 (bookworm)"\nID=debian\n'
MINT = 'PRETTY_NAME="Linux Mint 22"\nID=linuxmint\nID_LIKE="ubuntu debian"\n'
FEDORA = 'PRETTY_NAME="Fedora Linux 41 (Workstation Edition)"\nID=fedora\n'
ROCKY = 'PRETTY_NAME="Rocky Linux 9"\nID="rocky"\nID_LIKE="rhel centos fedora"\n'
ARCH = 'PRETTY_NAME="Arch Linux"\nID=arch\n'
FORBIDDEN = ("curl", "wget", "pip", "pip3", "add-apt-repository", "apt-key", "gpg", "sysctl", "aa-complain",
             "aa-disable", "apparmor_parser", "ufw", "firewall-cmd", "setenforce", "visudo", "rpm", "snap",
             "update-alternatives")
PM_WORDS = ("sudo", "apt-get", "dnf")


def _stub(path: Path, body: str) -> None:
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def _env(tmp_path, *, os_release=UBUNTU, have=("python3", "venv", "git", "bwrap"), py="3 12", uid=1000,
         sudo=True, pms=("apt-get",), bwrap_ok=True, fail_on=None, skip_install=(), kernel="6.8.0-48-generic",
         wsl_conf=None, setup_cmd=True, doctor_rc=0):
    """A PATH holding only recording stubs plus the few real tools the script needs."""
    stubs, real, tpl, flags = (tmp_path / d for d in ("stubs", "real", "tpl", "flags"))
    for d in (stubs, real, tpl, flags):
        d.mkdir(parents=True)
    log = tmp_path / "calls.log"
    log.write_text("")
    for t in ["dirname", "basename", "sed", "grep", "mktemp", "rm", "cat", "head", "tail", "tr", "mkdir", "cp",
              "touch", "chmod", "env"]:
        w = shutil.which(t, path="/usr/bin:/bin")
        if w:
            (real / t).symlink_to(w)

    def rec(label):
        return f'echo "{label} $*" >> "{log}"\n'

    _stub(stubs / "uname", '[ "$1" = -s ] && echo Linux || echo x86_64\n')
    _stub(stubs / "id", f'[ "$1" = -u ] && echo {uid} || echo "uid={uid}"\n')
    # templates for things an install (or `python3 -m venv`) creates
    _stub(tpl / "python3", rec("python3") + f'''case "$1" in
  -c) case "$2" in *ensurepip*) [ -f "{flags}/venv" ];; *) echo "{py}";; esac ;;
  -m) if [ "$2" = venv ]; then mkdir -p "$3/bin"; cp "{tpl}/vpython" "$3/bin/python"; cp "{tpl}/hera" "$3/bin/hera"; fi ;;
esac
''')
    _stub(tpl / "git", rec("git") + 'echo "git version 2.43.0"\n')
    _stub(tpl / "bwrap", rec("bwrap") + ("exit 0\n" if bwrap_ok else "echo 'bwrap: setting up uid map: Permission denied' >&2; exit 1\n"))
    _stub(tpl / "vpython", rec("venv-python") + 'case "$1" in -c) echo "3 12";; esac\n')
    _stub(tpl / "hera", rec("hera") + f'''case "$1" in
  setup) if [ "$2" = --help ]; then [ -f "{flags}/setup" ]; exit $?; fi ;;
  doctor) exit {doctor_rc} ;;
esac
''')
    if setup_cmd:
        (flags / "setup").write_text("")
    if "python3" in have:
        shutil.copy(tpl / "python3", stubs / "python3")
    if "venv" in have:
        (flags / "venv").write_text("")
    for t in ("git", "bwrap"):
        if t in have:
            shutil.copy(tpl / t, stubs / t)
    install = f'''for p in "$@"; do
  case "$p" in
    -*|install|update) ;;
    python3) [ -n "{'python3' in skip_install or ''}" ] || cp "{tpl}/python3" "{stubs}/python3" ;;
    python3-venv) touch "{flags}/venv" ;;
    git) cp "{tpl}/git" "{stubs}/git" ;;
    bubblewrap) [ -n "{'bubblewrap' in skip_install or ''}" ] || cp "{tpl}/bwrap" "{stubs}/bwrap" ;;
  esac
done
'''
    for pm in pms:
        failing = f'[ "$1" = "{fail_on}" ] && exit 100\n' if fail_on else ""
        _stub(stubs / pm, rec(pm) + failing + '[ "$1" = install ] && {\n' + install + "}\nexit 0\n")
    if sudo:
        _stub(stubs / "sudo", rec("sudo") + 'exec "$@"\n')
    for bad in FORBIDDEN:
        _stub(stubs / bad, rec(bad) + "exit 0\n")
    osr = tmp_path / "os-release"
    osr.write_text(os_release)
    kern = tmp_path / "kernel-osrelease"
    kern.write_text(kernel + "\n")
    wslc = tmp_path / "wsl.conf"
    wslc.write_text(wsl_conf or "")
    env = {
        "PATH": f"{stubs}:{real}", "HOME": str(tmp_path / "home"), "HERA_HOME": str(tmp_path / "hh"),
        "SHELL": "/bin/bash", "TMPDIR": str(tmp_path),
        "HERA_SETUP_TEST_OS_RELEASE": str(osr), "HERA_SETUP_TEST_KERNEL_OSRELEASE": str(kern),
        "HERA_SETUP_TEST_WSL_CONF": str(wslc),
    }
    (tmp_path / "home").mkdir()
    return env, log


def _repo(env, under=None):
    repo = Path(under) if under else Path(env["HOME"]).parent / "repo"
    (repo / "scripts").mkdir(parents=True, exist_ok=True)
    copy = repo / "scripts" / "setup-linux.sh"
    shutil.copy(SETUP, copy)
    return repo, copy


def _run(env, *args, tty=None, repo_under=None):
    """Run a copy of the script in a fake repo. tty=None: no terminal; tty="n\\n": stdin is a pty with that input."""
    _, copy = _repo(env, repo_under)
    if tty is None:
        return subprocess.run([BASH, str(copy), *args], env=env, capture_output=True, text=True, timeout=60,
                              stdin=subprocess.DEVNULL)
    master, slave = pty.openpty()
    try:
        os.write(master, tty.encode())
        return subprocess.run([BASH, str(copy), *args], env=env, capture_output=True, text=True, timeout=60,
                              stdin=slave)
    finally:
        os.close(slave)
        os.close(master)


def _calls(log, *labels):
    lines = [l for l in log.read_text().splitlines() if l]
    return [l for l in lines if l.split(" ", 1)[0] in labels] if labels else lines


def _shown(stdout):
    """The command lines printed under the install header (or the dry-run header)."""
    out, take = [], False
    for line in stdout.splitlines():
        if line.startswith(("To install them, setup will run exactly:", "Setup would run", "As root")) or \
                "As root (for example" in line:
            take = True
            continue
        if take:
            if line.startswith("    "):
                out.append(line.strip())
            else:
                take = False
    return out


def _no_forbidden(log):
    calls = _calls(log, *FORBIDDEN)
    assert calls == [], calls
    for line in _calls(log, "sudo"):
        assert " -S" not in line and "-S " not in line, line


# ---- static checks -----------------------------------------------------------------------------

@needs_bash
def test_bash_syntax():
    assert subprocess.run([BASH, "-n", str(SETUP)], capture_output=True).returncode == 0


@needs_bash
def test_shellcheck_if_installed():
    sc = shutil.which("shellcheck")
    if sc:
        r = subprocess.run([sc, "-S", "warning", str(SETUP)], capture_output=True, text=True)
        assert r.returncode == 0, r.stdout


def test_file_is_lf_executable_bash():
    raw = SETUP.read_bytes()
    assert b"\r" not in raw and raw.startswith(b"#!/usr/bin/env bash\n")
    if os.name == "posix":
        assert os.access(SETUP, os.X_OK)


def test_allowlist_is_literal_and_the_only_package_source():
    text = SETUP.read_text()
    assert "\nAPT_PKGS=(python3 python3-venv git bubblewrap)\n" in text
    assert "\nDNF_PKGS=(python3 git bubblewrap)\n" in text
    assert "readonly APT_PKGS DNF_PKGS" in text
    # assigned exactly once each; the install commands take packages only from MISSING (filtered from ALLOW)
    assert len(re.findall(r"\bAPT_PKGS=", text)) == 1 and len(re.findall(r"\bDNF_PKGS=", text)) == 1
    installs = [l for l in text.splitlines() if re.search(r"(apt-get|dnf) install", l) and "C" in l.split("=")[0]]
    assert installs and all(l.rstrip().endswith('"${MISSING[@]}")') for l in installs), installs
    assert re.search(r'MISSING\+=\("\$p"\)', text) and 'for p in "${ALLOW[@]}"' in text


def test_forbidden_things_never_appear():
    text = SETUP.read_text()
    code = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))
    for bad in ("curl", "wget", "add-apt-repository", "ppa:", "apt-key", "gpg", "sources.list", "yum-config",
                "--break-system-packages", "sudo -S", "visudo", "sudoers", "setenforce", "ufw", "firewall-cmd",
                "aa-complain", "apparmor_parser", "| sh", "|sh", "| bash", "eval ", "source ", ". /etc"):
        assert bad not in code, bad
    # sysctl is only ever quoted from doctor's message, never run
    assert all(l.startswith("DOCTOR_BWRAP_FIX=") for l in code.splitlines() if "sysctl" in l)
    # pip only through the .venv's own python
    for l in code.splitlines():
        if l.lstrip().startswith("echo "):  # a message, not a command
            continue
        rest = l.replace('"$VENV/bin/python" -m pip ', "").replace("$VENV/bin/python -m pip ", "")
        assert not re.search(r"(^|[\s;|&(\"])pip3?\s", rest) and "-m pip" not in rest, l


def test_test_variables_only_name_files():
    text = SETUP.read_text()
    uses = re.findall(r"HERA_SETUP_TEST_\w+", text)
    assert set(uses) == {"HERA_SETUP_TEST_OS_RELEASE", "HERA_SETUP_TEST_KERNEL_OSRELEASE", "HERA_SETUP_TEST_WSL_CONF"}
    for l in text.splitlines():
        if "HERA_SETUP_TEST_" in l and not l.lstrip().startswith("#"):
            assert re.match(r'^(OS_RELEASE|KERNEL_OSRELEASE|WSL_CONF)="\$\{HERA_SETUP_TEST_\w+:-/[\w/.-]+\}"$', l), l


# ---- 1. distro detection -------------------------------------------------------------------------

@needs_bash
@pytest.mark.parametrize("osr,pm,expect", [
    (UBUNTU, "apt-get", ["sudo apt-get update", "sudo apt-get install -y --no-install-recommends bubblewrap"]),
    (DEBIAN, "apt-get", ["sudo apt-get update", "sudo apt-get install -y --no-install-recommends bubblewrap"]),
    (MINT, "apt-get", ["sudo apt-get update", "sudo apt-get install -y --no-install-recommends bubblewrap"]),
    (FEDORA, "dnf", ["sudo dnf install -y bubblewrap"]),
    (ROCKY, "dnf", ["sudo dnf install -y bubblewrap"]),
])
def test_distro_picks_package_manager(tmp_path, osr, pm, expect):
    env, log = _env(tmp_path, os_release=osr, have=("python3", "venv", "git"), pms=(pm,))
    r = _run(env, "--check-only")
    assert r.returncode == 0, r.stdout + r.stderr
    assert _shown(r.stdout) == expect
    assert _calls(log, *PM_WORDS) == []


@needs_bash
def test_other_distro_checks_only(tmp_path):
    env, log = _env(tmp_path, os_release=ARCH, have=("python3", "venv", "git"), pms=("apt-get", "dnf"))
    r = _run(env, "--check-only")  # as the usage text says: missing and not installable here -> 1
    assert r.returncode == 1 and "installs nothing" in r.stdout and _shown(r.stdout) == []
    assert "Fix: install these with your system's package manager" in r.stdout
    assert "and 1 otherwise (for example: another distro with tools missing)" in _run(env, "--help").stdout
    r = _run(env, "--yes")
    assert r.returncode == 1 and "Fix:" in r.stdout and "bubblewrap" in r.stdout
    assert _calls(log, *PM_WORDS) == []


@needs_bash
def test_apt_named_but_absent_is_other(tmp_path):
    env, log = _env(tmp_path, have=("python3", "venv", "git"), pms=())
    r = _run(env, "--yes")
    assert r.returncode == 1 and _calls(log, *PM_WORDS) == []


# ---- 2. show, then one yes; shown == run; zero calls without a yes --------------------------------

@needs_bash
@pytest.mark.parametrize("osr,pm,expect", [
    (UBUNTU, "apt-get", ["sudo apt-get update", "sudo apt-get install -y --no-install-recommends " + " ".join(APT_ALL)]),
    (FEDORA, "dnf", ["sudo dnf install -y " + " ".join(DNF_ALL)]),
])
def test_yes_runs_exactly_the_shown_allowlisted_commands(tmp_path, osr, pm, expect):
    env, log = _env(tmp_path, os_release=osr, have=(), pms=(pm,))
    r = _run(env, "--yes", "--no")
    assert r.returncode == 0, r.stdout + r.stderr
    assert _shown(r.stdout) == expect
    assert [l.strip() for l in _calls(log, "sudo")] == expect
    assert [l.strip() for l in _calls(log, pm)] == [e[len("sudo "):] for e in expect]
    _no_forbidden(log)


@needs_bash
def test_only_missing_packages_are_installed(tmp_path):
    env, log = _env(tmp_path, have=("python3", "git"))
    r = _run(env, "--yes", "--no")
    assert r.returncode == 0, r.stdout
    assert _calls(log, "sudo")[-1] == "sudo apt-get install -y --no-install-recommends python3-venv bubblewrap"


@needs_bash
@pytest.mark.parametrize("args,tty", [
    ((), "n\n"), ((), "\n"), ((), "whatever\n"),  # answer no / just Enter / anything else
    ((), None),                                   # no terminal, no --yes
    (("--no-install",), "y\n"), (("--no-install", "--yes"), None),
    (("--check-only",), "y\n"), (("--check-only", "--yes"), None),
])
def test_no_yes_means_zero_package_manager_calls(tmp_path, args, tty):
    if tty is not None and pty is None:
        pytest.skip("needs a POSIX pty")
    env, log = _env(tmp_path, have=())
    r = _run(env, *args, tty=tty)
    assert _calls(log, *PM_WORDS) == [], log.read_text()
    assert "sudo apt-get update" in r.stdout  # the exact commands are still shown
    if "--check-only" in args:
        assert r.returncode == 0 and "nothing was installed or changed" in r.stdout
    else:
        assert r.returncode == 1 and "Fix: sudo apt-get update && sudo apt-get install" in r.stdout
    assert not (Path(env["HOME"]).parent / "repo" / ".venv").exists()
    _no_forbidden(log)


@needs_pty
def test_prompt_is_shown_and_y_installs(tmp_path):
    env, log = _env(tmp_path, have=())
    r = _run(env, "--no", tty="y\n")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "Install these now? [y/N]" in r.stderr
    assert [l for l in _calls(log, "sudo")] == _shown(r.stdout)


# ---- 3. hostile environment and arguments ----------------------------------------------------------

@needs_bash
def test_hostile_environment_cannot_change_the_sudo_argv(tmp_path):
    base_env, base_log = _env(tmp_path / "a", have=())
    assert _run(base_env, "--yes", "--no").returncode == 0
    baseline = _calls(base_log, "sudo")
    assert baseline == ["sudo apt-get update", "sudo apt-get install -y --no-install-recommends " + " ".join(APT_ALL)]

    hostile_osr = ('ID="ubuntu"\nID_LIKE="debian $(touch PWNED) `touch PWNED2`"\nPACKAGES="netcat-openbsd"\n'
                   'APT_PKGS=(netcat)\nPRETTY_NAME="x\033[2J$(touch PWNED3)"\n')
    env, log = _env(tmp_path / "b", have=(), os_release=hostile_osr, kernel="6.8.0 $(touch PWNED4)",
                    wsl_conf="[automount]\nroot = /$(touch PWNED5)\n")
    pwn = tmp_path / "b" / "pwn"
    env.update({
        "APT_PKGS": "netcat", "DNF_PKGS": "netcat", "ALLOW": "netcat", "MISSING": "netcat", "PKGS": "netcat",
        "PACKAGES": "netcat", "HERA_PACKAGES": "netcat", "HERA_SETUP_PACKAGES": "netcat", "HERA_SETUP_EXTRA": "netcat",
        "HERA_SETUP_SUDO": "sudo -S", "SUDO": "sudo -S", "C1": "rm -rf /", "C2": "rm -rf /", "PM": "dnf",
        "SUDO_ASKPASS": str(pwn), "YES": "1", "NO_INSTALL": "0", "CHECK_ONLY": "0", "UID_NOW": "0",
        "HERA_SETUP_TEST_PACKAGES": "netcat", "HERA_SETUP_TEST_SUDO": "doas",
    })
    r = _run(env, "--yes", "--yes", "--dev", "--no")
    assert r.returncode == 0, r.stdout + r.stderr
    assert _calls(log, "sudo") == baseline
    assert "netcat" not in log.read_text() and "\033[2J" not in r.stdout
    assert not any((tmp_path / "b" / "repo").glob("PWNED*")) and not any(Path(".").glob("PWNED*"))
    assert not any((tmp_path / "b").rglob("PWNED*"))
    _no_forbidden(log)


@needs_bash
@pytest.mark.parametrize("extra", [["netcat"], ["--yes", "netcat"], ["--packages=netcat"], ["--", "netcat"],
                                   ["--yes", "$(touch PWNED)"]])
def test_extra_arguments_are_refused_before_anything_runs(tmp_path, extra):
    env, log = _env(tmp_path, have=())
    r = _run(env, *extra)
    assert r.returncode == 2 and "Unknown option" in r.stdout
    assert _calls(log, *PM_WORDS) == [] and not any(tmp_path.rglob("PWNED*"))


# ---- 4. Python too old ------------------------------------------------------------------------------

@needs_bash
def test_python_too_old_after_install_stops_without_ppa(tmp_path):
    env, log = _env(tmp_path, have=("git", "bwrap"), py="3 10")
    r = _run(env, "--yes", "--no")
    assert r.returncode == 1
    assert "this Linux is too old (e.g. Ubuntu 22.04); use Ubuntu 24.04 or newer" in r.stdout and "Fix:" in r.stdout
    assert _calls(log, "sudo")[-1] == "sudo apt-get install -y --no-install-recommends python3 python3-venv"
    everything = (log.read_text() + r.stdout).lower()
    for bad in ("ppa", "deadsnakes", "add-apt-repository"):
        assert bad not in everything
    assert not any("-m venv" in l for l in _calls(log, "python3"))


@needs_bash
def test_python_too_old_already_present_stops_before_installing(tmp_path):
    env, log = _env(tmp_path, have=("python3", "git"), py="3 10")
    r = _run(env, "--yes")
    assert r.returncode == 1 and "use Ubuntu 24.04 or newer" in r.stdout
    assert _calls(log, *PM_WORDS) == []


# ---- 5. never under sudo; root runs without sudo; no sudo binary ------------------------------------

@needs_bash
def test_pip_venv_init_doctor_never_under_sudo(tmp_path):
    env, log = _env(tmp_path, have=())
    r = _run(env, "--yes", "--no")
    assert r.returncode == 0, r.stdout + r.stderr
    for line in _calls(log, "sudo"):
        assert line.split()[1] == "apt-get", line
        assert not re.search(r"pip|venv |hera|python3? -m|init|doctor|setup", line.replace("python3-venv", "")), line
    calls = _calls(log)
    assert any(l.startswith("python3 -m venv ") for l in calls)
    assert any(l.startswith("venv-python -m pip install -q -e ") for l in calls)
    assert "hera init" in calls and "hera doctor" in calls


@needs_bash
def test_root_user_never_calls_sudo(tmp_path):
    env, log = _env(tmp_path, have=(), uid=0)
    r = _run(env, "--yes", "--no")
    assert r.returncode == 0, r.stdout + r.stderr
    assert _calls(log, "sudo") == []
    expect = ["apt-get update", "apt-get install -y --no-install-recommends " + " ".join(APT_ALL)]
    assert _shown(r.stdout) == expect and _calls(log, "apt-get") == expect


@needs_bash
def test_no_sudo_binary_prints_commands_and_stops(tmp_path):
    env, log = _env(tmp_path, have=(), sudo=False)
    r = _run(env, "--yes")
    assert r.returncode == 1 and "no sudo" in r.stdout
    assert _shown(r.stdout) == ["apt-get update", "apt-get install -y --no-install-recommends " + " ".join(APT_ALL)]
    assert _calls(log, *PM_WORDS) == []


@needs_bash
def test_started_with_sudo_is_refused(tmp_path):
    env, log = _env(tmp_path, have=(), uid=0)
    env["SUDO_USER"] = "alice"
    r = _run(env, "--yes")
    assert r.returncode == 1 and "Do not start this script with sudo" in r.stdout and "Fix:" in r.stdout
    assert _calls(log) == []


# ---- 6. WSL2 and /mnt/ ------------------------------------------------------------------------------

WSL_KERNEL = "5.15.167.4-microsoft-standard-WSL2"


@needs_bash
def test_wsl2_repo_on_windows_drive_stops(tmp_path):
    win = tmp_path.resolve() / "win"
    env, log = _env(tmp_path, kernel=WSL_KERNEL, wsl_conf=f"[boot]\nsystemd=true\n[automount]\nroot = {win}/\n")
    r = _run(env, "--yes", repo_under=win / "c" / "Users" / "me" / "hera")
    assert r.returncode == 1
    assert "Windows drive" in r.stdout and "Fix: cp -r" in r.stdout and "~/hera" in r.stdout
    assert _calls(log, *PM_WORDS) == [] and not (win / "c" / "Users" / "me" / "hera" / ".venv").exists()


@needs_bash
def test_wsl2_default_mount_root_is_mnt():
    assert '"/mnt/"' in SETUP.read_text()


@needs_bash
def test_wsl2_repo_in_linux_home_continues(tmp_path):
    env, _ = _env(tmp_path, kernel=WSL_KERNEL, wsl_conf=f"[automount]\nroot = {tmp_path / 'win'}/\n")
    r = _run(env, "--check-only")
    assert r.returncode == 0 and "WSL2, HERA folder is inside Linux" in r.stdout


@needs_bash
def test_not_wsl_ignores_mount_root(tmp_path):
    win = tmp_path / "win"
    env, _ = _env(tmp_path, wsl_conf=f"[automount]\nroot = {win}/\n")
    r = _run(env, "--check-only", repo_under=win / "c" / "hera")
    assert r.returncode == 0 and "WSL2" not in r.stdout


# ---- 9. bwrap blocked: doctor's message, nothing weakened -------------------------------------------

def _doctor_bwrap_text(monkeypatch):
    from hera import compat, doctor
    monkeypatch.setattr(doctor.sandbox, "detect_mechanism", lambda: "none")
    monkeypatch.setattr(doctor.shutil, "which", lambda name, *a, **k: "/usr/bin/bwrap")
    info = compat.PlatformInfo(os_family="linux", machine="x86_64", is_wsl2=False, is_apple_silicon=False,
                               python=(3, 12, 0), case_sensitive_fs=None, is_windows_mount=False)
    c = doctor.check_sandbox(info)
    return c.summary, c.fix


@needs_bash
@pytest.mark.parametrize("have", [("python3", "venv", "git", "bwrap"), ("python3", "venv", "git")])
def test_bwrap_blocked_stops_with_doctors_message(tmp_path, monkeypatch, have):
    summary, fix = _doctor_bwrap_text(monkeypatch)
    monkeypatch.undo()  # shutil.which is patched globally; restore it before building the stubs
    env, log = _env(tmp_path, have=have, bwrap_ok=False)
    r = _run(env, "--yes", "--no")
    assert r.returncode == 1
    assert "✗ " + summary in r.stdout and "Fix: " + fix in r.stdout
    assert not (Path(env["HOME"]).parent / "repo" / ".venv").exists()
    _no_forbidden(log)  # no sysctl, AppArmor or firewall call
    r = _run(env, "--check-only")
    assert r.returncode == 1 and summary in r.stdout


# ---- 11. safe to repeat, stop on first failure, re-check after install ------------------------------

@needs_bash
def test_safe_to_repeat(tmp_path):
    env, log = _env(tmp_path, have=())
    assert _run(env, "--yes").returncode == 0
    first = len(_calls(log, "sudo"))
    r = _run(env, "--yes")
    assert r.returncode == 0, r.stdout + r.stderr
    assert len(_calls(log, "sudo")) == first == 2  # second run: nothing missing, no sudo
    assert (Path(env["HOME"]) / ".bashrc").read_text().count("added by HERA setup") == 1


@needs_bash
@pytest.mark.parametrize("fail_on,failed", [("update", "sudo apt-get update"),
                                            ("install", "sudo apt-get install -y --no-install-recommends")])
def test_stops_on_first_failure(tmp_path, fail_on, failed):
    env, log = _env(tmp_path, have=(), fail_on=fail_on)
    r = _run(env, "--yes")
    assert r.returncode == 1
    assert "✗ This command failed: " + failed in r.stdout and "Fix:" in r.stdout
    if fail_on == "update":
        assert not any("install" in l for l in _calls(log, "apt-get"))
    assert not any("-m venv" in l for l in _calls(log, "python3"))


@needs_bash
def test_rechecks_after_install(tmp_path):
    env, log = _env(tmp_path, have=(), skip_install=("bubblewrap",))
    r = _run(env, "--yes")
    assert r.returncode == 1 and "Still missing after the install: bubblewrap" in r.stdout and "Fix:" in r.stdout
    assert not (Path(env["HOME"]).parent / "repo" / ".venv").exists()


# ---- 7. doctor, then `hera setup` only with a terminal and no hera.toml; shortcut ---------------------

@needs_bash
def test_no_terminal_never_runs_the_wizard(tmp_path):
    env, log = _env(tmp_path)
    r = _run(env, "--no")
    assert r.returncode == 0, r.stdout + r.stderr
    calls = _calls(log, "hera")
    assert calls[-2:] == ["hera doctor", "hera setup --help"] and "hera setup" not in calls
    assert "hera setup" in r.stdout  # told what to run next


@needs_pty
def test_terminal_and_no_config_runs_wizard_after_doctor(tmp_path):
    env, log = _env(tmp_path)
    r = _run(env, "--no", tty="\n")
    assert r.returncode == 0, r.stdout + r.stderr
    calls = _calls(log, "hera")
    assert calls.index("hera doctor") < calls.index("hera setup")
    assert calls[-1] == "hera setup"


@needs_pty
def test_existing_config_skips_wizard(tmp_path):
    env, log = _env(tmp_path)
    Path(env["HERA_HOME"]).mkdir()
    (Path(env["HERA_HOME"]) / "hera.toml").write_text("")
    r = _run(env, "--no", tty="\n")
    assert r.returncode == 0 and "hera setup" not in _calls(log, "hera")


@needs_pty
def test_missing_setup_subcommand_is_skipped_gracefully(tmp_path):
    env, log = _env(tmp_path, setup_cmd=False)
    r = _run(env, "--no", tty="\n")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "hera setup" not in _calls(log, "hera") and "hera setup --help" in _calls(log, "hera")


@needs_bash
def test_doctor_failure_is_the_exit_code(tmp_path):
    env, _ = _env(tmp_path, doctor_rc=1)
    assert _run(env, "--no").returncode == 1


@needs_bash
def test_shortcut_in_bashrc(tmp_path):
    env, _ = _env(tmp_path)
    rc = Path(env["HOME"]) / ".bashrc"
    rc.write_text("export A=1")  # no trailing newline
    assert _run(env, "--yes").returncode == 0
    assert _run(env, "--yes").returncode == 0
    lines = rc.read_text().splitlines()
    assert lines[0] == "export A=1" and len(lines) == 2
    assert lines[1].startswith('alias hera="\'') and lines[1].endswith("# added by HERA setup")
    assert not (Path(env["HOME"]) / ".zshrc").exists()


@needs_bash
def test_no_flag_and_no_terminal_write_no_shortcut(tmp_path):
    env, _ = _env(tmp_path)
    assert _run(env, "--no").returncode == 0
    assert _run(env).returncode == 0
    assert not (Path(env["HOME"]) / ".bashrc").exists()


@needs_bash
def test_help_lists_every_flag(tmp_path):
    env, log = _env(tmp_path)
    r = _run(env, "--help")
    assert r.returncode == 0 and _calls(log) == []
    for flag in ("--check-only", "--no-install", "--yes", "--no", "--dev", "--help"):
        assert flag in r.stdout


# ---- 8. the real script on this machine, --check-only ------------------------------------------------

def _snapshot(root: Path):
    out = {}
    for p in sorted(root.rglob("*")):
        if ".git" in p.parts or "__pycache__" in p.parts or ".pytest_cache" in p.parts:
            continue
        try:
            st = p.lstat()
        except FileNotFoundError:
            continue
        out[str(p.relative_to(root))] = (st.st_mtime_ns, st.st_size)
    return out


@needs_bash
def test_real_check_only_changes_nothing(tmp_path):
    home, hh = tmp_path / "home", tmp_path / "hh"
    home.mkdir()
    env = dict(os.environ, HOME=str(home), HERA_HOME=str(hh))
    env.pop("SUDO_USER", None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"   # doctor's own .pyc writes are not setup changes (owner-approved edit)
    for k in [k for k in env if k.startswith("HERA_SETUP_TEST_")]:
        env.pop(k)
    before = _snapshot(ROOT / "scripts"), _snapshot(ROOT / "src")
    r = subprocess.run([BASH, str(SETUP), "--check-only"], env=env, capture_output=True, text=True, timeout=120,
                       stdin=subprocess.DEVNULL)
    if sys.platform.startswith("linux"):
        bwrap = shutil.which("bwrap")
        blocked = bwrap and subprocess.run([bwrap, "--unshare-all", "--ro-bind", "/", "/", "true"],
                                           capture_output=True, timeout=10).returncode != 0
        if blocked:
            assert r.returncode == 1 and "bubblewrap is installed but cannot start" in r.stdout
        else:
            assert r.returncode == 0, r.stdout + r.stderr
    else:
        assert r.returncode == 1 and "This is not Linux" in r.stdout
    assert "Traceback" not in r.stdout + r.stderr
    assert (_snapshot(ROOT / "scripts"), _snapshot(ROOT / "src")) == before
    assert list(home.iterdir()) == [] and not hh.exists()


# ---- the ~/.bashrc line can never run code ------------------------------------------------------------

@needs_bash
@pytest.mark.parametrize("name", ["a$(touch PWNED)b", "a`touch PWNED`b", 'a";touch PWNED;"b', "a'b", "a\\b",
                                  "a\nb", "a$HOMEb", "a;b", "a*b"])
def test_unsafe_folder_name_is_refused_before_anything(tmp_path, name):
    env, log = _env(tmp_path, have=())
    r = _run(env, "--yes", repo_under=tmp_path / name / "hera")
    assert r.returncode == 1 and "characters setup does not handle safely" in r.stdout and "Fix:" in r.stdout
    assert _calls(log) == []
    assert not (Path(env["HOME"]) / ".bashrc").exists() and not any(tmp_path.rglob("PWNED*"))


@needs_bash4
def test_written_alias_is_inert_when_sourced(tmp_path):
    env, _ = _env(tmp_path)
    folder = tmp_path / "my hera-1.0_x" / "hera"
    r = _run(env, "--yes", repo_under=folder)
    assert r.returncode == 0, r.stdout + r.stderr
    rc = Path(env["HOME"]) / ".bashrc"
    line = rc.read_text().splitlines()[-1]
    assert line == f"alias hera=\"'{folder}/.venv/bin/hera'\"  # added by HERA setup"
    out = subprocess.run([BASH, "--norc", "-c", f'shopt -s expand_aliases; cd "{tmp_path}"; . "{rc}"; printf %s "${{BASH_ALIASES[hera]}}"'],
                         capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"}, timeout=30)
    assert out.returncode == 0 and out.stdout == f"'{folder}/.venv/bin/hera'"
    assert not any(tmp_path.rglob("PWNED*"))


@needs_bash4
@pytest.mark.parametrize("value", ["/x/a$(touch PWNED)b", "/x/a'b'$(touch PWNED)", "/x/`touch PWNED`", "/x/a b"])
def test_single_quote_helper_is_inert(tmp_path, value):
    sq = next(l for l in SETUP.read_text().splitlines() if l.startswith("sq() {"))
    script = sq + '\nprintf "alias hera=%s\\n" "$(sq "$1")" > "$2"\n'
    rc = tmp_path / "rc"
    assert subprocess.run([BASH, "-c", script, "x", value, str(rc)], capture_output=True, cwd=tmp_path).returncode == 0
    out = subprocess.run([BASH, "--norc", "-c", f'shopt -s expand_aliases; . "{rc}"; alias hera'],
                         capture_output=True, text=True, cwd=tmp_path, timeout=30)
    assert out.returncode == 0, out.stderr
    got = subprocess.run([BASH, "--norc", "-c", f'. "{rc}"; printf %s "${{BASH_ALIASES[hera]}}"'],
                         capture_output=True, text=True, cwd=tmp_path, timeout=30).stdout
    assert got == value and not any(tmp_path.rglob("PWNED*"))


@needs_bash
def test_alias_with_spaces_in_folder_actually_runs_the_stub(tmp_path):
    env, _ = _env(tmp_path)
    folder = tmp_path / "my hera copy" / "hera"
    r = _run(env, "--yes", repo_under=folder)
    assert r.returncode == 0, r.stdout + r.stderr
    marker = tmp_path / "ran.txt"
    hera = folder / ".venv" / "bin" / "hera"
    hera.parent.mkdir(parents=True, exist_ok=True)
    hera.write_text(f'#!/bin/sh\necho "ran $*" > "{marker}"\n')
    hera.chmod(0o755)
    rc = Path(env["HOME"]) / ".bashrc"
    out = subprocess.run([BASH, "--norc", "-c", f'shopt -s expand_aliases\n. "{rc}"\nhera status\n'],
                         capture_output=True, text=True, cwd=tmp_path, timeout=30, env={"PATH": "/usr/bin:/bin"})
    assert out.returncode == 0, out.stderr
    assert marker.read_text().strip() == "ran status"
