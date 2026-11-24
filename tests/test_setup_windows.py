"""Static tests for the Windows bootstrap (scripts/setup-windows.ps1, Setup-Windows.cmd).

PowerShell cannot run in this environment, so these tests only read the files as text.
They prove the policy rules and the step order, not that the script works on Windows.
"""
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PS1 = ROOT / "scripts" / "setup-windows.ps1"
CMD = ROOT / "Setup-Windows.cmd"
ps1_text = PS1.read_text(encoding="ascii")
cmd_text = CMD.read_text(encoding="ascii")
BOTH = ps1_text + "\n" + cmd_text

FORBIDDEN = [r"\biex\b", r"invoke-expression", r"invoke-webrequest", r"\birm\b", r"\bcurl\b",
             r"\bwget\b", r"\bwinget\b", r"set-executionpolicy", r"\breg\b", r"\bregedit\b",
             r"hkey_", r"defender", r"add-mppreference", r"set-mppreference"]


@pytest.mark.parametrize("pat", FORBIDDEN)
def test_forbidden_tokens_absent(pat):
    assert not re.search(pat, BOTH, re.I), pat


def test_only_wsl_and_cmd_programs():
    assert "wsl.exe" in ps1_text
    for bad in ("Start-Process", "Invoke-Command", "bitsadmin", "certutil", "msiexec", "choco", "scoop"):
        assert bad.lower() not in BOTH.lower(), bad
    assert re.search(r"-ExecutionPolicy Bypass", cmd_text) and "-NoProfile" in cmd_text
    assert "-File" in cmd_text and "setup-windows.ps1" in cmd_text


def test_header_and_size():
    assert "never run on Windows by the authors" in ps1_text.split("param(")[0]
    assert len(ps1_text.splitlines()) <= 120
    assert len(re.findall(r"^# Step \d:", ps1_text, re.M)) >= 6


def test_switches_exist():
    assert re.search(r"param\(.*\[switch\]\$CheckOnly.*\[switch\]\$NoInstall", ps1_text, re.S)
    assert "--check-only" in ps1_text and "--no-install" in ps1_text


def test_default_answer_is_no():
    assert "[y/N]" in ps1_text
    assert re.search(r"-notmatch '\^\(y\|yes\)\$'", ps1_text)  # anything but y/yes = no install


def test_step_order():
    marks = ["19041", "--status", "--install", "restart Windows", "id -u", "cp -r", "bash hera/scripts/setup-linux.sh", "mirrored"]
    pos = [ps1_text.index(m) for m in marks]
    assert pos == sorted(pos), pos
    assert "double-click Setup-Windows.cmd again" in ps1_text
    assert "open Ubuntu once to pick a username" in ps1_text
    assert "wsl.exe', '--install', '-d', 'Ubuntu'" in ps1_text


def test_build_threshold_and_note():
    assert "-lt 19041" in ps1_text and "UNCONFIRMED" not in ps1_text and "learn.microsoft.com" in ps1_text


def test_copy_goes_to_linux_home_not_mnt_c():
    assert "/mnt/c" not in BOTH.replace("never /mnt/c", "")
    assert 'cp -r . ~/hera' in ps1_text


def test_windows_path_never_in_bash_string():
    assert "wsl" in ps1_text and "WSLENV" not in ps1_text and "HERA_SRC" not in ps1_text
    for line in ps1_text.splitlines():
        if "wsl.exe -d Ubuntu" in line and "Write-Host" not in line:
            assert "--exec" in line, line
    assert "--cd $Root --exec bash -c" in ps1_text
    lits = re.findall(r"--exec bash -c (.)(.*?)\1", ps1_text)
    assert lits
    for q, body in lits:
        assert q == "'" and '"' not in body and "$Root" not in body and "$(" not in body and "$env:" not in body


def test_root_user_refused_and_existing_home_reported():
    assert "--exec id -u" in ps1_text and "-eq '0'" in ps1_text and "pick a username, then double-click again" in ps1_text
    assert "already exists" in ps1_text and "update-from-bundle.sh" in ps1_text
    assert "ErrorActionPreference = 'Continue'" in ps1_text


def test_mirrored_networking_note():
    assert "127.0.0.1" in ps1_text and "mirrored" in ps1_text and "inside Ubuntu" in ps1_text


def test_ascii_and_crlf():
    for p in (PS1, CMD):
        raw = p.read_bytes()
        raw.decode("ascii")
        assert raw.count(b"\r\n") == raw.count(b"\n") and raw.count(b"\r") == raw.count(b"\n"), p


def test_sh_files_are_lf():
    for p in (ROOT / "scripts").glob("*.sh"):
        assert b"\r" not in p.read_bytes(), p


def test_gitattributes_pins_endings():
    ga = (ROOT / ".gitattributes").read_text()
    assert re.search(r"\*\.ps1\s.*eol=crlf", ga) and re.search(r"\*\.cmd\s.*eol=crlf", ga)
    assert re.search(r"\*\.sh\s.*eol=lf", ga)


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="pwsh not installed")
def test_pwsh_parses():
    cmd = "$e=$null;[void][System.Management.Automation.Language.Parser]::ParseFile('%s',[ref]$null,[ref]$e);exit $e.Count" % PS1
    assert subprocess.run(["pwsh", "-NoProfile", "-Command", cmd]).returncode == 0
