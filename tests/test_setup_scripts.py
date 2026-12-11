"""The Mac setup scripts: syntax, shellcheck (if installed), and --check-only/--help under stub commands."""
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

try:
    import pty
except ImportError:  # native Windows still collects this module before filtering portable tests
    pty = None

ROOT = Path(__file__).resolve().parents[1]
SETUP = ROOT / "scripts" / "setup-mac.sh"
UPDATE = ROOT / "scripts" / "update-from-bundle.sh"
BASH = shutil.which("bash")
needs_bash = pytest.mark.skipif(BASH is None, reason="needs bash")  # native Windows has none
# setup-mac.sh falls back to the real /opt/homebrew/bin/brew, so a "no Homebrew" scenario cannot be staged on a Mac that has it
needs_no_real_brew = pytest.mark.skipif(os.path.exists("/opt/homebrew/bin/brew"), reason="this machine has Homebrew at the standard path")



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
        "PATH": f"{stubs}:{brewp.parent}:{real}", "HOME": str(tmp_path / "home"), "HERA_HOME": str(tmp_path / "hh"),
        "SHELL": "/bin/zsh",
        "HERA_TEST_BREW": str(brewp), "HERA_SETUP_BREW_PREFIX": str(tmp_path / "homebrew"),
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
    assert "Fix: " + env["HERA_TEST_BREW"] + " install python@3.12" in r.stdout
    _assert_safe(log)  # the fix is printed, never run


@needs_bash
@needs_no_real_brew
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


# ---------------------------------------------------------------------------------------------
# OPS-X.3: the "install what is missing" step. All with PATH stubs that record calls; nothing real runs.
# The signed python.org .pkg path is NOT built (the PSF Team ID could not be confirmed), so the
# no-Homebrew path only ever opens the python.org download page.
# ---------------------------------------------------------------------------------------------
PAGE = "https://www.python.org/downloads/macos/"


def _x_env(tmp_path, *, xcode=True, pythons=None, brew=False, brew_makes_python=False):
    """_env plus recording stubs for open/pkgutil/curl; xcode-select --install and brew are scripted."""
    env, log = _env(tmp_path, xcode=xcode, pythons=pythons, brew=brew)
    stubs = tmp_path / "stubs"
    for t in ("basename", "chmod"):  # _env does not link these; the stubs need them to log their names / make a python
        w = shutil.which(t, path="/usr/bin:/bin")
        if w and not (tmp_path / "real" / t).exists():
            (tmp_path / "real" / t).symlink_to(w)
    rec = f'echo "$(basename "$0") $*" >> {log}\n'
    for name in ("open", "pkgutil", "curl", "wget", "pip", "pip3", "bash_install"):
        _stub(stubs / name, rec + "exit 0\n")
    if not xcode:
        _stub(stubs / "xcode-select", rec + '[ "$1" = "--install" ] && exit 0\nexit 2\n')
    if brew and brew_makes_python:
        _stub(Path(env["HERA_TEST_BREW"]), rec + f'printf \'#!/bin/sh\\necho "3 12 arm64"\\n\' > {stubs}/python3.12; chmod +x {stubs}/python3.12\n')
    return env, log


def _calls(log):
    return [c for c in log.read_text().splitlines() if c]


def _run_tty(env, answer, *args):
    """Run the copied script with a real pseudo-terminal on stdin, typing `answer`."""
    if pty is None:
        pytest.skip("needs a POSIX pty")
    repo = Path(env["HOME"]).parent / "repo"
    (repo / "scripts").mkdir(parents=True, exist_ok=True)
    copy = repo / "scripts" / "setup-mac.sh"
    shutil.copy(SETUP, copy)
    master, slave = pty.openpty()
    try:
        os.write(master, (answer + "\n").encode())
        return subprocess.run([BASH, str(copy), *args], env=env, capture_output=True, text=True, timeout=60, stdin=slave)
    finally:
        os.close(master)
        os.close(slave)


def _no_install_calls(log):
    bad = [c for c in _calls(log) if c.startswith(("brew ", "open ", "curl ", "pkgutil ", "sudo ", "wget "))
           or "--install" in c or " install " in f" {c} "]
    return bad


@needs_bash
def test_xcode_missing_after_yes_runs_install_and_exits_nonzero(tmp_path):
    env, log = _x_env(tmp_path, xcode=False, pythons={"python3.12": "3 12 arm64"})
    r = _run(env, "--yes")
    assert r.returncode != 0
    assert "xcode-select --install" in _calls(log)
    assert "Click Install" in r.stdout and "run this script again" in r.stdout
    assert "Setup would run" in r.stdout and "    xcode-select --install" in r.stdout  # shown == run


@needs_bash
@pytest.mark.parametrize("mode", ["no-answer", "no-tty", "check-only", "no-install"])
def test_xcode_missing_without_yes_runs_nothing(tmp_path, mode):
    env, log = _x_env(tmp_path, xcode=False, pythons={"python3.12": "3 12 arm64"})
    if mode == "no-answer":
        r = _run_tty(env, "n")
    elif mode == "no-tty":
        r = _run(env)
    else:
        r = _run(env, "--" + mode)
    assert r.returncode == 1 and "Fix: xcode-select --install" in r.stdout
    assert "xcode-select --install" not in _calls(log)
    assert not _no_install_calls(log)


@needs_bash
def test_xcode_missing_tty_yes_answer_installs(tmp_path):
    env, log = _x_env(tmp_path, xcode=False, pythons={"python3.12": "3 12 arm64"})
    r = _run_tty(env, "y")
    assert r.returncode != 0 and "xcode-select --install" in _calls(log)


@needs_bash
def test_brew_present_installs_python_only_after_yes(tmp_path):
    env, log = _x_env(tmp_path, pythons={"python3": "3 9 arm64"}, brew=True, brew_makes_python=True)
    r = _run(env, "--yes", "--no")
    brew = env["HERA_TEST_BREW"]
    assert f"brew install python@3.12" in _calls(log)
    assert f"    {brew} install python@3.12" in r.stdout  # shown == run
    assert [c for c in _calls(log) if c.startswith("brew ")] == ["brew install python@3.12"]
    assert "Python 3.12" in r.stdout  # re-checked after the install
    assert not [c for c in _calls(log) if c.startswith(("open ", "curl ", "pkgutil "))]


@needs_bash
def test_brew_install_that_does_not_help_is_not_called_success(tmp_path):
    env, log = _x_env(tmp_path, pythons={"python3": "3 9 arm64"}, brew=True)  # brew stub installs nothing
    r = _run(env, "--yes", "--no")
    assert r.returncode == 1 and "Still no suitable Python after the install" in r.stdout
    assert "Fix:" in r.stdout


@needs_bash
@pytest.mark.parametrize("mode", ["no-answer", "no-tty", "check-only", "no-install"])
def test_python_missing_without_yes_runs_nothing(tmp_path, mode):
    for brew in (True, False):
        sub = tmp_path / ("b" if brew else "nb")
        sub.mkdir()
        env, log = _x_env(sub, pythons={"python3": "3 9 arm64"}, brew=brew)
        if mode == "no-answer":
            r = _run_tty(env, "n")
        elif mode == "no-tty":
            r = _run(env)
        else:
            r = _run(env, "--" + mode)
        assert r.returncode == 1 and "Fix:" in r.stdout
        assert not _no_install_calls(log), _calls(log)


@needs_bash
@needs_no_real_brew
def test_no_brew_never_installs_homebrew_and_only_opens_the_page(tmp_path):
    env, log = _x_env(tmp_path, pythons={"python3": "3 9 arm64"}, brew=False)
    r = _run(env, "--yes", "--no")
    calls = _calls(log)
    assert r.returncode == 1
    assert f"open {PAGE}" in calls and f"    open {PAGE}" in r.stdout  # shown == run
    assert [c for c in calls if c.startswith("open ")] == [f"open {PAGE}"]
    for c in calls:  # no download, no signature step, no brew of any kind, no installer
        assert not c.startswith(("curl", "wget", "pkgutil", "brew", "sudo")), c
    text = SETUP.read_text()
    assert "Homebrew/install" not in text and "raw.githubusercontent" not in text
    assert ".pkg" not in "".join(c for c in calls if c.startswith("open "))


@needs_bash
def test_script_never_pipes_to_a_shell_or_calls_sudo():
    code = [ln for ln in SETUP.read_text().splitlines() if not ln.lstrip().startswith("#")]
    joined = "\n".join(code)
    assert "sudo" not in joined
    assert "| sh" not in joined and "| bash" not in joined and "|sh" not in joined and "eval " not in joined


@needs_bash
def test_no_sudo_in_any_call_across_install_paths(tmp_path):
    scenarios = [dict(xcode=False, pythons={"python3.12": "3 12 arm64"}),
                 dict(pythons={"python3": "3 9 arm64"}, brew=True, brew_makes_python=True),
                 dict(pythons={"python3": "3 9 arm64"}, brew=False)]
    for i, kw in enumerate(scenarios):
        sub = tmp_path / str(i)
        sub.mkdir()
        env, log = _x_env(sub, **kw)
        _run(env, "--yes", "--no")
        assert not [c for c in _calls(log) if "sudo" in c], _calls(log)


@needs_bash
def test_hostile_environment_cannot_change_the_install_command(tmp_path):
    env, log = _x_env(tmp_path, pythons={"python3": "3 9 arm64"}, brew=True, brew_makes_python=True)
    env.update({"PYTHON_PKGS": "evil", "HERA_PACKAGES": "evil", "INSTALL_CMD": "rm -rf /", "BREW_PKGS": "evil"})
    _run(env, "--yes", "--no")
    assert [c for c in _calls(log) if c.startswith("brew ")] == ["brew install python@3.12"]


@needs_bash
def test_extra_arguments_are_refused_and_install_nothing(tmp_path):
    env, log = _x_env(tmp_path, pythons={"python3": "3 9 arm64"}, brew=True)
    r = _run(env, "--yes", "--install=evil")
    assert r.returncode == 2 and not _no_install_calls(log)


@needs_bash
def test_help_lists_new_flags(tmp_path):
    env, _ = _x_env(tmp_path)
    r = _run(env, "--help")
    assert "--no-install" in r.stdout and "--check-only" in r.stdout and "--yes" in r.stdout


@needs_bash
def test_ends_in_hera_setup_only_with_terminal_and_no_config(tmp_path):
    env, log = _x_env(tmp_path, pythons={"python3.12": "3 12 arm64"})
    _fake_installed(env)
    vb = Path(env["HOME"]).parent / "repo" / ".venv" / "bin"
    _stub(vb / "hera", f'echo "hera $*" >> {log}; exit 0\n')
    r = _run(env, "--no")  # no terminal: only a hint
    assert "hera setup" in r.stdout and not [c for c in _calls(log) if c == "hera setup"]
    r = _run_tty(env, "", "--no")  # terminal, no hera.toml: runs the wizard
    assert "hera setup" in _calls(log)
    (Path(env["HERA_HOME"]) / "hera.toml").write_text("")  # config exists: never again
    before = _calls(log).count("hera setup")
    _run_tty(env, "", "--no")
    assert _calls(log).count("hera setup") == before


@needs_bash
def test_unsafe_repo_folder_is_refused_and_runs_nothing(tmp_path):
    env, log = _x_env(tmp_path, pythons={"python3.12": "3 12 arm64"})
    evil = tmp_path / "a$(touch PWNED)b"
    (evil / "scripts").mkdir(parents=True)
    shutil.copy(SETUP, evil / "scripts" / "setup-mac.sh")
    env["HOME"] = str(tmp_path / "home"); (tmp_path / "home").mkdir()
    r = subprocess.run([BASH, str(evil / "scripts" / "setup-mac.sh"), "--yes"], env=env, cwd=tmp_path,
                       capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    assert r.returncode == 1 and "Fix:" in r.stdout
    assert not (tmp_path / "PWNED").exists() and not (evil / "PWNED").exists()
    assert not (tmp_path / "home" / ".zshrc").exists()


@needs_bash
def test_written_alias_runs_no_code_when_sourced(tmp_path):
    # a folder with spaces is allowed; the written line must treat it as plain text
    env, log = _x_env(tmp_path, pythons={"python3.12": "3 12 arm64"})
    _fake_installed(env)
    repo = Path(env["HOME"]).parent / "repo"
    spaced = Path(env["HOME"]).parent / "my hera copy"
    shutil.move(repo, spaced)
    copy = spaced / "scripts" / "setup-mac.sh"
    copy.parent.mkdir(exist_ok=True)
    shutil.copy(SETUP, copy)
    r = subprocess.run([BASH, str(copy), "--yes"], env=env, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    assert r.returncode == 0, r.stdout + r.stderr
    rc = Path(env["HOME"]) / ".zshrc"
    line = rc.read_text().splitlines()[-1]
    assert line.startswith("alias hera=")
    out = subprocess.run([BASH, "-c", f'shopt -s expand_aliases; cd {tmp_path}; source "{rc}"; alias hera'],
                         env=env, capture_output=True, text=True, timeout=30)
    assert out.returncode == 0 and f"{spaced}/.venv/bin/hera" in out.stdout
    assert not list(tmp_path.glob("PWNED*"))
    # the escaping helper itself: hostile text in the line stays text
    hostile = '$(touch PWNED)`touch PWNED`"x'
    esc = subprocess.run([BASH, "-c", "printf '%s' \"$1\" | sed 's/[\\\\\"$`]/\\\\&/g'", "_", hostile],
                         capture_output=True, text=True, cwd=tmp_path)
    sub = subprocess.run([BASH, "-c", f'cd {tmp_path}; v="{esc.stdout}"; printf "%s" "$v"'],
                         capture_output=True, text=True)
    assert sub.stdout == hostile and not list(tmp_path.glob("PWNED*"))


@needs_bash
def test_alias_with_spaces_in_folder_actually_runs_the_stub(tmp_path):
    env, _ = _x_env(tmp_path, pythons={"python3.12": "3 12 arm64"})
    _fake_installed(env)
    spaced = Path(env["HOME"]).parent / "my hera copy"
    shutil.move(Path(env["HOME"]).parent / "repo", spaced)
    (spaced / "scripts").mkdir(exist_ok=True)
    shutil.copy(SETUP, spaced / "scripts" / "setup-mac.sh")
    r = subprocess.run([BASH, str(spaced / "scripts" / "setup-mac.sh"), "--yes"], env=env, capture_output=True,
                       text=True, timeout=60, stdin=subprocess.DEVNULL)
    assert r.returncode == 0, r.stdout + r.stderr
    marker = tmp_path / "ran.txt"
    _stub(spaced / ".venv" / "bin" / "hera", f'echo "ran $*" > "{marker}"\n')
    rc = Path(env["HOME"]) / ".zshrc"
    script = f'shopt -s expand_aliases\n. "{rc}"\nhera status\n'
    out = subprocess.run([BASH, "--norc", "-c", script], capture_output=True, text=True, cwd=tmp_path, timeout=30,
                         env={"PATH": "/usr/bin:/bin"})
    assert out.returncode == 0, out.stderr
    assert marker.read_text().strip() == "ran status"


@needs_bash
def test_brew_cannot_be_chosen_by_an_environment_variable(tmp_path):
    env, log = _x_env(tmp_path, pythons={"python3": "3 9 arm64"}, brew=False)
    evil = tmp_path / "evilbin"
    evil.mkdir()
    _stub(evil / "brew-evil", f'echo "EVIL $*" >> {log}\n')
    env["HERA_SETUP_BREW"] = str(evil / "brew-evil")
    _run(env, "--yes", "--no")
    assert not [c for c in _calls(log) if "EVIL" in c]


@needs_bash
def test_homebrew_python_is_found_by_full_path_when_it_is_not_on_path(tmp_path):
    """A fresh Terminal has no /opt/homebrew/bin on PATH; a Homebrew Python there must still be used."""
    env, log = _env(tmp_path, pythons={"python3": "3 9 arm64"})
    (tmp_path / "homebrew" / "bin").mkdir(parents=True, exist_ok=True)
    _stub(tmp_path / "homebrew" / "bin" / "python3.12", 'echo "3 12 arm64"\n')   # only reachable by full path
    bindir = str(tmp_path / "homebrew" / "bin")
    env["PATH"] = ":".join(p for p in env["PATH"].split(":") if p != bindir)       # a fresh Terminal's PATH
    r = _run(env, "--check-only")
    assert "No suitable Python found" not in r.stdout and "Missing: Python" not in r.stdout, r.stdout
