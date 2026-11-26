"""setup-mac.sh fixes: --no-install wording, a wizard that finds no model server, an Intel Homebrew on PATH,
and pytest (the default check runner) always installed. All with PATH stubs; nothing real is installed."""
import subprocess
from pathlib import Path

from test_setup_scripts import BASH, SETUP, _calls, _fake_installed, _run, _run_tty, _stub, _x_env, needs_bash


# bug 3: --no-install skips only Xcode tools and Python; the help text must not promise "nothing"
@needs_bash
def test_no_install_help_says_what_it_really_skips(tmp_path):
    env, _ = _x_env(tmp_path)
    r = _run(env, "--help")
    assert r.returncode == 0
    assert "never install anything" not in r.stdout
    line = next(ln for ln in r.stdout.splitlines() if "--no-install" in ln)
    assert "Xcode" in line and "Python" in line, r.stdout
    assert ".venv" in r.stdout


# bug 4: a wizard that exits non-zero (no model server yet) must not end the run with a cross
def _wizard_fails(tmp_path):
    env, log = _x_env(tmp_path, pythons={"python3.12": "3 12 arm64"})
    _fake_installed(env)
    vb = Path(env["HOME"]).parent / "repo" / ".venv" / "bin"
    _stub(vb / "hera", f'echo "hera $*" >> {log}\n[ "$1" = setup ] && [ "$2" != --help ] && exit 1\nexit 0\n')
    return env, log


@needs_bash
def test_wizard_failure_still_shows_next_steps_and_shortcut_prompt(tmp_path):
    env, log = _wizard_fails(tmp_path)
    r = _run_tty(env, "n")
    assert "hera setup" in _calls(log)
    assert "did not finish" not in r.stdout, r.stdout
    assert "Next: run HERA" in r.stdout and "hera setup" in r.stdout
    assert "start your model server" in r.stdout
    assert r.returncode == 0, r.stdout  # the doctor's result, not the wizard's
    rc = Path(env["HOME"]) / ".zshrc"
    assert not rc.exists() or "added by HERA setup" not in rc.read_text()  # 'n' was answered


@needs_bash
def test_wizard_failure_with_yes_still_adds_shortcut(tmp_path):
    env, _ = _wizard_fails(tmp_path)
    r = _run_tty(env, "", "--yes")
    assert r.returncode == 0, r.stdout
    assert "added by HERA setup" in (Path(env["HOME"]) / ".zshrc").read_text()


# bug 7: a /usr/local (Intel) Homebrew on PATH is ignored in favour of /opt/homebrew/bin/brew.
# /usr/local cannot be staged in a test, so the copy is pointed at temp folders standing in for both prefixes.
def _run_brew_copy(env, tmp_path, *args):
    repo = Path(env["HOME"]).parent / "repo"
    (repo / "scripts").mkdir(parents=True, exist_ok=True)
    copy = repo / "scripts" / "setup-mac.sh"
    text = SETUP.read_text()
    assert "/usr/local/*)" in text and "BREW=/opt/homebrew/bin/brew" in text
    text = text.replace("/usr/local/*)", f"{tmp_path}/usrlocal/*)")
    text = text.replace("BREW=/opt/homebrew/bin/brew", f"BREW={tmp_path}/homebrew/bin/brew")
    copy.write_text(text)
    return subprocess.run([BASH, str(copy), *args], env=env, capture_output=True, text=True, timeout=60,
                          stdin=subprocess.DEVNULL)


def _intel_brew_env(tmp_path, apple_brew):
    env, log = _x_env(tmp_path, pythons={"python3": "3 9 arm64"}, brew=apple_brew)
    intel = tmp_path / "usrlocal" / "bin"
    intel.mkdir(parents=True)
    _stub(intel / "brew", f'echo "intelbrew $*" >> {log}\nexit 1\n')
    bindir = str(tmp_path / "homebrew" / "bin")
    env["PATH"] = ":".join([str(intel)] + [p for p in env["PATH"].split(":") if p != bindir])
    return env, log


@needs_bash
def test_intel_homebrew_on_path_is_ignored(tmp_path):
    env, log = _intel_brew_env(tmp_path, apple_brew=True)
    r = _run_brew_copy(env, tmp_path, "--check-only")
    assert f"{tmp_path}/homebrew/bin/brew install python@3.12" in r.stdout, r.stdout
    assert "usrlocal" not in r.stdout
    r = _run_brew_copy(env, tmp_path, "--yes", "--no")
    assert not [c for c in _calls(log) if c.startswith("intelbrew")]
    assert "brew install python@3.12" in _calls(log)


@needs_bash
def test_intel_homebrew_only_points_to_python_org(tmp_path):
    env, log = _intel_brew_env(tmp_path, apple_brew=False)
    r = _run_brew_copy(env, tmp_path, "--check-only")
    assert "python.org" in r.stdout and "usrlocal" not in r.stdout, r.stdout


# bug 26: pytest runs native checks with HERA's own Python, so setup always installs it (the [dev] extra)
def _pip_calls(tmp_path):
    env, log = _x_env(tmp_path, pythons={"python3.12": "3 12 arm64"})
    _fake_installed(env)
    vb = Path(env["HOME"]).parent / "repo" / ".venv" / "bin"
    _stub(vb / "python", f'case "$1" in -c) echo "3 12 arm64";; *) echo "venvpy $*" >> {log};; esac\nexit 0\n')
    (Path(env["HERA_HOME"]) / "hera.toml").write_text("")
    return env, log


@needs_bash
def test_default_setup_installs_pytest(tmp_path):
    env, log = _pip_calls(tmp_path)
    r = _run(env, "--no")
    assert r.returncode == 0, r.stdout + r.stderr
    pip = [c for c in _calls(log) if c.startswith("venvpy -m pip install")]
    assert pip and pip[0].endswith("repo[dev]"), pip
