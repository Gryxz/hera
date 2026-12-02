"""Open bugs in `hera doctor` (src/hera/doctor.py). Every machine fact is faked; HERA_HOME is a tmp dir."""
import os
import sys
from pathlib import Path

import pytest

from hera import compat, doctor, paths


def info(os_family="linux", machine="x86_64"):
    return compat.PlatformInfo(os_family=os_family, machine=machine, is_wsl2=False,
                               is_apple_silicon=os_family == "macos" and machine == "arm64",
                               python=(3, 13, 1), case_sensitive_fs=None, is_windows_mount=False)


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "hera"
    monkeypatch.setenv("HERA_HOME", str(h))
    paths.ensure_layout()
    return h


HOST_PROVIDER = ('\n[providers.host]\nkind = "openai_compat"\nlocal = true\ntier = "local"\nmodel = "m"\n'
                 'url = "http://127.0.0.1:8091/v1/chat/completions"\n')


@pytest.mark.xfail(strict=True, reason="OPEN BUG DOCTOR-1: check_proxy crashes with ValueError on a HERA_HTTPS_PROXY with an unbalanced IPv6 bracket")
def test_proxy_with_malformed_ipv6_host_does_not_crash_doctor(monkeypatch):
    monkeypatch.setenv("HERA_HTTPS_PROXY", "http://[::1")
    c = doctor.check_proxy()                     # urlsplit raises ValueError("Invalid IPv6 URL")
    assert c.status == "WARN"


@pytest.mark.xfail(strict=True, reason="OPEN BUG DOCTOR-3: write_report raises UnicodeEncodeError (escapes run's OSError handler) on a non-UTF-8 environment value")
def test_report_survives_non_utf8_environment(home, monkeypatch, tmp_path):
    # a POSIX environment variable holding non-UTF-8 bytes arrives in os.environ as a lone surrogate
    monkeypatch.setenv("HERA_NOTE", "caf\udce9")
    target = tmp_path / "out"
    target.mkdir()
    path = doctor.write_report([], str(target))  # UnicodeEncodeError (not OSError) escapes run()
    assert path.read_text(encoding="utf-8")


@pytest.mark.xfail(strict=True, reason="OPEN BUG DOCTOR-4: _shortcut_rc counts a commented-out hera alias line as a working shortcut (false OK)")
def test_commented_out_shortcut_is_not_reported_working(monkeypatch, tmp_path):
    fake_home = tmp_path / "u"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    bindir = Path(sys.prefix) / "bin"
    (fake_home / ".zshrc").write_text(f"# alias hera=\"'{bindir / 'hera'}'\"  {doctor.SETUP_MARK}\n",
                                      encoding="utf-8")
    monkeypatch.setattr(doctor, "_in_venv", lambda: True)
    monkeypatch.setattr(doctor, "_which_hera", lambda: None)
    c = doctor.check_install(info("macos", "arm64"))
    assert c.status != "OK", c


@pytest.mark.xfail(strict=True, reason="OPEN BUG DOCTOR-5: check_local_model misses a missing model given as --model=/path in a raw command (false OK)")
def test_raw_command_model_given_as_flag_equals_value_is_checked(home, tmp_path):
    exe = Path(sys.executable).as_posix()
    missing = (tmp_path / "nope.gguf").as_posix()
    paths.config_path().write_text(
        f'[local_model]\ncommand = ["{exe}", "--model={missing}", "--port", "{{port}}"]\nport = 8091\n'
        + HOST_PROVIDER, encoding="utf-8")
    c = doctor.check_local_model(info())
    assert c.status == "FAIL", c
