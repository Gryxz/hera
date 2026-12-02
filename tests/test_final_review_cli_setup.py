"""Regressions from the final review: re-freeze source identity, doctor's proxy and shortcut checks,
and the setup scripts' yes-prompts and wizard handling."""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from hera import cli, doctor
from hera.privacy import gateway
from test_cli_run import freeze, world  # noqa: F401  (pytest fixture)
import test_setup_linux as tl
import test_setup_scripts as tm

ROOT = Path(__file__).resolve().parents[1]
BASH = shutil.which("bash")
needs_bash = pytest.mark.skipif(BASH is None, reason="needs bash")


# ---- 1. re-freezing an existing task: the same folder under another spelling is the same source -----------

def _variant(p: Path) -> Path:
    return p.with_name(p.name[:-1] + (p.name[-1].upper() if p.name[-1].islower() else p.name[-1].lower()))


def test_refreeze_accepts_the_same_folder_spelled_in_another_case(world, capsys):  # noqa: F811
    src = Path(world.toy.source)
    alt = _variant(src)
    if not alt.exists() or not os.path.samefile(src, alt):
        pytest.skip("case-sensitive file system")
    assert freeze(world, "cv1", "spec.toml", "--skip-validation") == 0
    capsys.readouterr()
    args = ["checks", "freeze", "--task", "cv1", "--repo", str(alt), "--spec", str(world.specdir / "spec.toml"),
            "--allow-unsandboxed", "--skip-validation", "--summary",
            __import__("toyrepo").approve_toy_summary("cv1", world.specdir)]
    rc = cli.main(args)
    err = capsys.readouterr().err
    assert rc == 0, err
    assert "different source repository" not in err


def test_refreeze_still_refuses_a_different_folder_and_names_the_recorded_one(world, tmp_path, capsys):  # noqa: F811
    assert freeze(world, "cv2", "spec.toml", "--skip-validation") == 0
    capsys.readouterr()
    other = shutil.copytree(world.toy.source, tmp_path / "other-src", symlinks=True)
    args = ["checks", "freeze", "--task", "cv2", "--repo", str(other), "--spec", str(world.specdir / "spec.toml"),
            "--allow-unsandboxed", "--skip-validation", "--summary",
            __import__("toyrepo").approve_toy_summary("cv2", world.specdir)]
    assert cli.main(args) == 2
    err = capsys.readouterr().err
    assert "different source repository" in err and str(Path(world.toy.source).resolve()) in err


# ---- 2. doctor's proxy check agrees with the gateway -------------------------------------------------------

@pytest.mark.parametrize("value", ["proxy.corp.example:3128", "socks5://proxy.corp.example:1080"])
def test_proxy_value_the_gateway_ignores_is_a_warning(monkeypatch, value):
    monkeypatch.setenv(gateway.PROXY_ENV, value)
    c = doctor.check_proxy()
    assert c.status == doctor.WARN and "ignores" in c.summary and "http://" in (c.fix or "")


def test_https_proxy_url_is_a_warning_and_the_gateway_refuses_it(monkeypatch):
    monkeypatch.setenv(gateway.PROXY_ENV, "https://proxy.corp.example:3128")
    c = doctor.check_proxy()
    assert c.status == doctor.WARN and "https://" in c.summary and "http://" in (c.fix or "")
    with pytest.raises(gateway.ProxyUnsupported):
        gateway.remote_proxy_for(gateway.Destination("p", "https://api.example.com/v1"))


def test_proxy_url_is_ok(monkeypatch):
    monkeypatch.setenv(gateway.PROXY_ENV, "http://proxy.corp.example:3128")
    assert doctor.check_proxy().status == doctor.OK


# ---- 3. doctor finds the setup shortcut through a symlinked folder -----------------------------------------

@pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks")
@pytest.mark.parametrize("style", ["mac", "linux"])
def test_shortcut_through_a_symlinked_folder_is_found(tmp_path, monkeypatch, style):
    real = tmp_path / "real"
    (real / "bin").mkdir(parents=True)
    (real / "bin" / "hera").write_text("")
    link = tmp_path / "link"
    link.symlink_to(real)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    spelled = f"{link}/bin/hera"                      # what `pwd` gives the scripts
    (home / ".zshrc").write_text(f"""alias hera="'{spelled}'"  {doctor.SETUP_MARK}\n""")
    assert doctor._shortcut_rc(real.resolve() / "bin") == home / ".zshrc"   # sys.prefix is resolved
    assert doctor._shortcut_rc(link / "bin") == home / ".zshrc"
    (home / ".zshrc").write_text(f"""alias hera="'{tmp_path}/elsewhere/bin/hera'"  {doctor.SETUP_MARK}\n""")
    assert doctor._shortcut_rc(real.resolve() / "bin") is None


# ---- 4. setup-linux.sh: a wizard that stops does not fail the install -------------------------------------

@pytest.mark.skipif(tl.pty is None or BASH is None, reason="needs a POSIX pty")
def test_linux_wizard_failure_is_not_a_failed_install(tmp_path):
    env, log = tl._env(tmp_path)
    tpl = tmp_path / "tpl" / "hera"
    body = tpl.read_text()
    assert "exit $?; fi ;;" in body
    tpl.write_text(body.replace("exit $?; fi ;;", "exit $?; fi; exit 1 ;;"))   # the wizard finds no server
    r = tl._run(env, "--no", tty="\n")
    assert "hera setup" in tl._calls(log, "hera")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "start your model server" in r.stdout and "Next: run HERA with" in r.stdout
    assert "did not finish" not in r.stdout   # HERA is installed: no cross, just the next step


@needs_bash
def test_mac_wizard_failure_message_does_not_blame_the_model_server_only(tmp_path):
    text = (ROOT / "scripts" / "setup-mac.sh").read_text()
    assert "or fix the problem shown above" in text


# ---- 5. setup-mac.sh: every yes prompt accepts y/yes in any case ------------------------------------------

def _is_yes_fn(script: Path) -> str:
    line = next(l for l in script.read_text().splitlines() if l.startswith("is_yes()"))
    return line


@needs_bash
@pytest.mark.parametrize("script", ["setup-mac.sh", "setup-linux.sh"])
@pytest.mark.parametrize("ans,expect", [("y", 0), ("Y", 0), ("yes", 0), ("Yes", 0), ("yEs", 0), ("YES", 0),
                                        ("", 1), ("n", 1), ("no", 1), ("yess", 1)])
def test_is_yes(script, ans, expect):
    path = ROOT / "scripts" / script
    helpers = "lower() { printf '%s' \"$1\" | tr '[:upper:]' '[:lower:]'; }\n" + _is_yes_fn(path)
    r = subprocess.run([BASH, "-c", helpers + '\nis_yes "$1"', "x", ans])
    assert r.returncode == expect


@needs_bash
def test_mac_prompts_use_is_yes():
    text = (ROOT / "scripts" / "setup-mac.sh").read_text()
    assert "y|Y|yes|YES" not in text and text.count('is_yes "$ans"') == 2


@pytest.mark.skipif(tm.pty is None or BASH is None, reason="needs a POSIX pty")
def test_mac_shortcut_prompt_accepts_capitalised_yes(tmp_path):
    env, log = tm._x_env(tmp_path, pythons={"python3.12": "3 12 arm64"})
    tm._fake_installed(env)
    (Path(env["HERA_HOME"]) / "hera.toml").write_text("")
    tm._run_tty(env, "Yes")
    rc = Path(env["HOME"]) / ".zshrc"
    assert rc.exists() and "# added by HERA setup" in rc.read_text()
