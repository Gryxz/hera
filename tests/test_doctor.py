"""`hera doctor`: the report for a healthy machine and for every WARN and FAIL, the JSON form, the exit code,
no key in the output and no socket. Machine facts are faked; nothing here probes a real Windows or WSL2."""
import json
import os
import shutil
import socket
import sqlite3
import sys
from pathlib import Path

import pytest

from hera import cli, compat, doctor, paths
from hera.oracle import nodeenv
from hera.store import db

pytestmark = pytest.mark.portable

ROOT = Path(__file__).resolve().parents[1]


def info(os_family="linux", machine="x86_64", wsl2=False, python=(3, 13, 1)):
    return compat.PlatformInfo(os_family=os_family, machine=machine, is_wsl2=wsl2,
                               is_apple_silicon=os_family == "macos" and machine == "arm64",
                               python=python, case_sensitive_fs=None, is_windows_mount=False)


@pytest.fixture
def healthy(tmp_path, monkeypatch):
    """A fully configured home, a sandbox, git and Node, all faked or real as cheap; cwd on a real tmp dir."""
    home = tmp_path / "home"
    monkeypatch.setenv("HERA_HOME", str(home))
    monkeypatch.chdir(tmp_path)
    paths.ensure_layout()
    db.connect(paths.db_path()).close()
    shutil.copy(ROOT / "config" / "hera.example.toml", paths.config_path())
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-SECRET-VALUE-1234")
    for k in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):    # doctor rightly WARNs on an ambient
        monkeypatch.delenv(k, raising=False)                               # proxy; a healthy machine has none
    monkeypatch.setattr(doctor, "_git_version", lambda: ("/usr/bin/git", (2, 43, 0)))
    monkeypatch.setattr(doctor.sandbox, "detect_mechanism", lambda: "bwrap")
    monkeypatch.setattr(nodeenv, "find_node", lambda explicit=None: "/opt/node/bin/node")
    monkeypatch.setattr(nodeenv, "node_info", lambda path: nodeenv.NodeInfo(path, (22, 12, 0), ("--experimental-strip-types",)))
    monkeypatch.setattr(compat, "platform_info", lambda directory=None: info())
    return home


def by_id(checks):
    return {c.id: c for c in checks}


def test_a_healthy_machine_is_all_ok(healthy, capsys):
    checks = doctor.collect()
    assert [c.status for c in checks] == ["OK"] * len(checks), doctor.render(checks)
    assert cli.main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "ready: 0 FAIL, 0 WARN" in out and "fix:" not in out


def test_json_form_and_exit_code(healthy, capsys):
    assert cli.main(["doctor", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["ok"] is True and doc["matrix_row"] == "Linux x86_64" and doc["platform"]["python"] == [3, 13, 1]
    assert {c["id"] for c in doc["checks"]} >= {"os", "python", "git", "sandbox", "node", "store", "provider"}
    assert all(set(c) == {"id", "status", "summary", "fix"} for c in doc["checks"])


def test_a_missing_required_item_gives_a_non_zero_exit(healthy, monkeypatch, capsys):
    monkeypatch.setattr(doctor, "_git_version", lambda: (None, None))
    assert cli.main(["doctor"]) == 1
    assert "NOT READY: 1 FAIL" in capsys.readouterr().out
    assert cli.main(["doctor", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False


@pytest.mark.parametrize("version, status, word", [
    (None, "FAIL", "not found"), ((2, 10, 0), "FAIL", "too old"), ((2, 20, 1), "WARN", "2.28"), ((2, 28, 0), "OK", "2.28")])
def test_git(healthy, monkeypatch, version, status, word):
    monkeypatch.setattr(doctor, "_git_version", lambda: (None, None) if version is None else ("/usr/bin/git", version))
    c = doctor.check_git()
    assert c.status == status
    assert (word in c.summary or word in (c.fix or "")) or status == "OK"
    assert (c.fix is None) == (status == "OK")


def test_git_present_but_unreadable_version(monkeypatch):
    monkeypatch.setattr(doctor, "_git_version", lambda: ("/usr/bin/git", None))
    assert doctor.check_git().status == "FAIL"


def test_python_too_old():
    c = doctor.check_python(info(python=(3, 10, 12)))
    assert c.status == "FAIL" and "3.11" in c.summary and c.fix
    assert doctor.check_python(info(python=(3, 11, 0))).status == "OK"


@pytest.mark.parametrize("os_family, machine, wsl2, bwrap, mech, fixword", [
    ("linux", "x86_64", False, False, "none", "install bubblewrap"),
    ("linux", "x86_64", False, True, "none", "unprivileged_userns"),
    ("linux", "aarch64", True, False, "none", "install bubblewrap"),
    ("macos", "arm64", False, False, "none", "sandbox-exec"),
    ("windows", "AMD64", False, False, "none", "WSL2")])
def test_sandbox_missing_is_a_fail_with_the_fix(monkeypatch, os_family, machine, wsl2, bwrap, mech, fixword):
    monkeypatch.setattr(doctor.sandbox, "detect_mechanism", lambda: mech)
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/bwrap" if bwrap and name == "bwrap" else None)
    c = doctor.check_sandbox(info(os_family, machine, wsl2))
    assert c.status == "FAIL" and fixword in (c.fix + c.summary)


@pytest.mark.parametrize("mech", ["bwrap", "sandbox-exec"])
def test_sandbox_found_is_ok(monkeypatch, mech):
    monkeypatch.setattr(doctor.sandbox, "detect_mechanism", lambda: mech)
    c = doctor.check_sandbox(info("macos" if mech == "sandbox-exec" else "linux"))
    assert c.status == "OK" and mech in c.summary


def test_windows_never_asks_for_a_mechanism(monkeypatch):
    monkeypatch.setattr(doctor.sandbox, "detect_mechanism", lambda: pytest.fail("must not be called"))
    assert doctor.check_sandbox(info("windows", "AMD64")).status == "FAIL"


@pytest.mark.parametrize("os_family, machine, wsl2, status", [
    ("macos", "arm64", False, "OK"), ("macos", "x86_64", False, "OK"), ("linux", "x86_64", False, "OK"),
    ("linux", "aarch64", False, "OK"), ("linux", "x86_64", True, "OK"),
    ("windows", "AMD64", False, "WARN"), ("other", "amd64", False, "FAIL")])
def test_os_rows(os_family, machine, wsl2, status):
    c = doctor.check_os(info(os_family, machine, wsl2))
    assert c.status == status
    if status != "OK":
        assert c.fix and ("WSL2" in c.fix or "macOS" in c.fix)


def test_os_says_which_rows_are_only_untested():
    assert "untested" in doctor.check_os(info("linux", "aarch64")).summary
    assert "untested" in doctor.check_os(info("linux", "x86_64", True)).summary
    assert "untested" not in doctor.check_os(info("linux", "x86_64")).summary


@pytest.mark.parametrize("found, version, status", [
    (False, None, "WARN"), (True, None, "WARN"), (True, (20, 11, 0), "WARN"), (True, (22, 6, 0), "OK")])
def test_node_is_optional(monkeypatch, found, version, status):
    monkeypatch.setattr(nodeenv, "find_node", lambda explicit=None: "/n/node" if found else None)
    monkeypatch.setattr(nodeenv, "node_info", lambda p: nodeenv.NodeInfo(p, version, None))
    c = doctor.check_node()
    assert c.status == status
    if status == "WARN":
        assert "22.6" in c.fix


def test_windows_drive_mount_warns(healthy, monkeypatch):
    monkeypatch.setattr(compat, "is_windows_mount", lambda path, wsl2=None: True)
    c = doctor.check_filesystem("HERA_HOME", paths.hera_home(), info(wsl2=True))
    assert c.status == "WARN" and "Windows drive" in c.summary and "Linux file system" in c.fix


def test_case_insensitive_file_system_warns_on_linux(healthy, monkeypatch):
    monkeypatch.setattr(compat, "probe_case_sensitive", lambda d: False)
    c = doctor.check_filesystem("current directory", Path.cwd(), info("linux"))
    assert c.status == "WARN" and "case-insensitive" in c.summary and "case-sensitive file system" in c.fix


def test_case_insensitive_file_system_is_ok_on_the_macos_default(healthy, monkeypatch):
    monkeypatch.setattr(compat, "probe_case_sensitive", lambda d: False)
    c = doctor.check_filesystem("current directory", Path.cwd(), info("macos"))
    assert c.status == "OK" and "macOS default" in c.summary and not c.fix


def test_unwritable_directory_warns(healthy, monkeypatch):
    monkeypatch.setattr(compat, "probe_case_sensitive", lambda d: None)
    assert doctor.check_filesystem("HERA_HOME", paths.hera_home(), info()).status == "WARN"


def test_a_missing_home_is_probed_through_its_parent_and_not_created(tmp_path, monkeypatch):
    monkeypatch.setenv("HERA_HOME", str(tmp_path / "later"))
    assert doctor.check_filesystem("HERA_HOME", paths.hera_home(), info()).status == "OK"
    assert not (tmp_path / "later").exists()


def test_store_states(healthy):
    assert doctor.check_store().status == "OK"
    con = sqlite3.connect(paths.db_path())
    con.execute(f"PRAGMA user_version={db.SCHEMA_VERSION + 1}")
    con.close()
    c = doctor.check_store()
    assert c.status == "FAIL" and "understands" in c.summary and "update HERA" in c.fix
    con = sqlite3.connect(paths.db_path())
    con.execute("PRAGMA user_version=4")
    con.close()
    c = doctor.check_store()
    assert c.status == "WARN" and "migrates" in c.summary
    paths.db_path().unlink()
    for suffix in ("-wal", "-shm"):
        Path(str(paths.db_path()) + suffix).unlink(missing_ok=True)
    c = doctor.check_store()
    assert c.status == "WARN" and c.fix == "run `hera init`"
    assert not paths.db_path().exists()                 # looking never creates the store


def test_store_that_is_not_a_database_fails(healthy):
    paths.db_path().write_bytes(b"this is not sqlite" * 10)
    assert doctor.check_store().status == "FAIL"


def test_doctor_does_not_migrate_an_old_store(healthy):
    con = sqlite3.connect(paths.db_path())
    con.execute("PRAGMA user_version=4")
    con.close()
    doctor.collect()
    con = sqlite3.connect(paths.db_path())
    assert con.execute("PRAGMA user_version").fetchone()[0] == 4
    con.close()


def test_provider_states(healthy, monkeypatch):
    assert doctor.check_provider().status == "OK"
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    c = doctor.check_provider()
    assert c.status == "WARN" and "ANTHROPIC_API_KEY" in c.summary and "export" in c.fix
    paths.config_path().write_text("[budget]\nper_month_usd = 45.0\n", encoding="utf-8")
    c = doctor.check_provider()
    assert c.status == "WARN" and "no [providers" in c.summary
    paths.config_path().write_text("this = is not [valid toml", encoding="utf-8")
    c = doctor.check_provider()
    assert c.status == "FAIL" and "could not be read" in c.summary and "line 1" in c.summary
    assert "valid toml" not in c.summary
    paths.config_path().unlink()
    c = doctor.check_provider()
    assert c.status == "WARN" and "hera.example.toml" in c.fix


def test_a_local_provider_needs_no_key(healthy):
    paths.config_path().write_text('[providers.mine]\nkind = "openai_compat"\nurl = "http://127.0.0.1:8080/v1"\n'
                                   'model = "m"\ntier = "local"\nkey_env = ""\nlocal = true\n', encoding="utf-8")
    assert doctor.check_provider().status == "OK"


def test_no_key_is_ever_printed(healthy, capsys):
    cli.main(["doctor"])
    cli.main(["doctor", "--json"])
    out = capsys.readouterr()
    assert "SECRET-VALUE" not in out.out + out.err


def test_doctor_makes_no_network_call(healthy, monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("doctor must not use the network")
    monkeypatch.setattr(socket, "socket", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    assert cli.main(["doctor"]) == 0


def test_native_windows_report(healthy, monkeypatch):
    monkeypatch.setattr(compat, "platform_info", lambda directory=None: info("windows", "AMD64"))
    got = by_id(doctor.collect())
    assert got["os"].status == "WARN" and "WSL2" in got["os"].fix
    assert got["sandbox"].status == "FAIL" and "WSL2" in got["sandbox"].fix
    assert cli.main(["doctor"]) == 1


# ---- OPS.2: the newer checks, the grouped output and the report file ------------------------------------
# The probes the newer checks read are faked to a healthy machine for every test in this file (as git, the
# sandbox and Node are in `healthy`), so no test depends on this machine's disk, memory, PATH or venv.
REAL = {n: getattr(doctor, n) for n in ("_sysctl", "_total_memory_bytes", "_free_bytes", "_in_venv", "_which_hera")}


@pytest.fixture(autouse=True)
def machine_facts(monkeypatch):
    monkeypatch.setattr(doctor, "_in_venv", lambda: True)
    monkeypatch.setattr(doctor, "_which_hera", lambda: str(Path(sys.prefix) / "bin" / "hera"))
    monkeypatch.setattr(doctor, "_free_bytes", lambda d: 100 * doctor.GB)
    monkeypatch.setattr(doctor, "_total_memory_bytes", lambda fam: 16 * doctor.GB)
    monkeypatch.setattr(doctor, "_sysctl", lambda name: None)
    monkeypatch.setattr(compat, "probe_case_sensitive", lambda d: True)   # macOS temp folders are case-insensitive


def sysctl(**values):
    return lambda name: values.get(name.replace(".", "_"))


def mac(machine="arm64"):
    return info("macos", machine)


# arch
def test_arch_native_apple_silicon_is_ok(monkeypatch):
    monkeypatch.setattr(doctor, "_sysctl", sysctl(sysctl_proc_translated="0", hw_optional_arm64="1"))
    c = doctor.check_arch(mac("arm64"))
    assert c.status == "OK" and "arm64" in c.summary and c.fix is None


@pytest.mark.parametrize("values", [{"sysctl_proc_translated": "1", "hw_optional_arm64": "1"},
                                    {"hw_optional_arm64": "1"}])
def test_arch_rosetta_fails_with_the_fix(monkeypatch, values):
    monkeypatch.setattr(doctor, "_sysctl", sysctl(**values))
    c = doctor.check_arch(mac("x86_64"))
    assert c.status == "FAIL" and "Rosetta" in c.summary and "MLX" in c.summary
    assert "Open using Rosetta" in c.fix and "uname -m" in c.fix and "setup-mac.sh" in c.fix


def test_arch_intel_mac_is_ok_and_says_mlx_needs_apple_silicon(monkeypatch):
    monkeypatch.setattr(doctor, "_sysctl", sysctl(hw_optional_arm64="0"))
    c = doctor.check_arch(mac("x86_64"))
    assert c.status == "OK" and "Apple Silicon" in c.summary


def test_arch_off_macos_never_asks_sysctl(monkeypatch):
    monkeypatch.setattr(doctor, "_sysctl", lambda name: pytest.fail("sysctl is macOS only"))
    assert doctor.check_arch(info("linux", "aarch64")).status == "OK"
    assert doctor.check_arch(info("windows", "AMD64")).status == "OK"


def test_real_sysctl_probe_answers_none_for_an_unknown_name():
    assert REAL["_sysctl"]("hera.no.such.name") is None


# install
@pytest.mark.parametrize("os_family, fixword", [("macos", "setup-mac.sh"), ("linux", "python3 -m venv")])
def test_install_outside_a_venv_warns(monkeypatch, os_family, fixword):
    monkeypatch.setattr(doctor, "_in_venv", lambda: False)
    c = doctor.check_install(info(os_family, "arm64" if os_family == "macos" else "x86_64"))
    assert c.status == "WARN" and "virtual environment" in c.summary and fixword in c.fix


def test_install_hera_not_on_path_warns_with_the_activate_command(monkeypatch):
    monkeypatch.setattr(doctor, "_which_hera", lambda: None)
    c = doctor.check_install(info())
    assert c.status == "WARN" and "command not found" in c.summary
    assert doctor._tilde(Path(sys.prefix) / "bin" / "activate") in c.fix      # printed with ~ when under the home folder
    assert "ln -sf" in c.fix and "~/.local/bin/hera" in c.fix                  # the no-rc-file shortcut


def test_install_hera_from_another_copy_warns(monkeypatch, tmp_path):
    monkeypatch.setattr(doctor, "_which_hera", lambda: str(tmp_path / "other" / "bin" / "hera"))
    c = doctor.check_install(info())
    assert c.status == "WARN" and "different copy" in c.summary and "activate" in c.fix


def test_install_ok():
    c = doctor.check_install(info())
    assert c.status == "OK" and c.fix is None


def test_real_venv_probe_matches_sys():
    assert REAL["_in_venv"]() == (sys.prefix != sys.base_prefix)


# home
def test_home_missing_warns_and_is_not_created(tmp_path, monkeypatch):
    monkeypatch.setenv("HERA_HOME", str(tmp_path / "nothere"))
    c = doctor.check_home()
    assert c.status == "WARN" and c.fix == "run `hera init`"
    assert not (tmp_path / "nothere").exists()


def test_home_is_a_file_fails(tmp_path, monkeypatch):
    (tmp_path / "h").write_text("x")
    monkeypatch.setenv("HERA_HOME", str(tmp_path / "h"))
    c = doctor.check_home()
    assert c.status == "FAIL" and "hera init" in c.fix


def test_home_half_initialised_warns(healthy):
    (healthy / "logs").rmdir()
    c = doctor.check_home()
    assert c.status == "WARN" and "logs" in c.summary and "hera init" in c.fix


def test_home_not_writable_fails(healthy, monkeypatch):
    monkeypatch.setattr(doctor.os, "access", lambda p, mode: False)
    c = doctor.check_home()
    assert c.status == "FAIL" and "chown" in c.fix


def test_home_ok_after_init(tmp_path, monkeypatch):
    monkeypatch.setenv("HERA_HOME", str(tmp_path / "h"))
    assert cli.main(["init"]) == 0
    assert doctor.check_home().status == "OK"
    assert doctor.check_store().status == "OK"


# store integrity
def test_store_integrity_ok_on_a_fresh_store(healthy):
    con = sqlite3.connect(paths.db_path())
    assert doctor._integrity(con) is None
    con.close()


def test_damaged_store_fails_and_says_what_not_to_do(healthy, monkeypatch):
    monkeypatch.setattr(doctor, "_integrity", lambda conn: "row 3 missing from index idx_x")
    c = doctor.check_store()
    assert c.status == "FAIL" and "damaged" in c.summary and "row 3" in c.summary
    assert "do NOT delete" in c.fix and "hera init" in c.fix and "--report" in c.fix


# disk
@pytest.mark.parametrize("gb, status", [(1.5, "FAIL"), (10, "WARN"), (19.9, "WARN"), (20, "OK"), (300, "OK")])
def test_disk_thresholds(healthy, monkeypatch, gb, status):
    monkeypatch.setattr(doctor, "_free_bytes", lambda d: int(gb * doctor.GB))
    c = doctor.check_disk()
    assert c.status == status and "GB free" in c.summary
    if status != "OK":
        assert "hera artifact gc" in c.fix and "Trash" in c.fix


def test_disk_unknown_warns(healthy, monkeypatch):
    monkeypatch.setattr(doctor, "_free_bytes", lambda d: None)
    assert doctor.check_disk().status == "WARN"


def test_real_free_bytes_probe_walks_up_to_an_existing_parent(tmp_path):
    free = REAL["_free_bytes"](tmp_path / "not" / "yet")
    assert isinstance(free, int) and free > 0
    assert not (tmp_path / "not").exists()


# memory
@pytest.mark.parametrize("gb, word", [(8, "4B"), (16, "8-9B"), (18, "8-9B"), (32, "14B"), (64, "32B"), (128, "70B"), (4, "small")])
def test_memory_is_always_ok_with_a_model_size_note(monkeypatch, gb, word):
    monkeypatch.setattr(doctor, "_total_memory_bytes", lambda fam: gb * doctor.GB)
    c = doctor.check_memory(mac())
    assert c.status == "OK" and f"{gb} GB" in c.summary and word in c.summary and "4-bit" in c.summary


def test_memory_unknown_is_still_ok(monkeypatch):
    monkeypatch.setattr(doctor, "_total_memory_bytes", lambda fam: None)
    assert doctor.check_memory(info("windows", "AMD64")).status == "OK"


def test_real_memory_probe_reads_sysctl_and_meminfo(monkeypatch):
    monkeypatch.setattr(doctor, "_sysctl", sysctl(hw_memsize="17179869184"))
    assert REAL["_total_memory_bytes"]("macos") == 16 * doctor.GB
    monkeypatch.setattr(doctor, "_read_meminfo", lambda: "MemTotal:       16384000 kB\nMemFree: 1 kB\n")
    assert REAL["_total_memory_bytes"]("linux") == 16384000 * 1024
    monkeypatch.setattr(doctor, "_read_meminfo", lambda: None)
    assert REAL["_total_memory_bytes"]("linux") is None
    assert REAL["_total_memory_bytes"]("windows") is None


# local_model
def write_cfg(text):
    paths.config_path().write_text(text, encoding="utf-8")


HOST_PROVIDER = ('\n[providers.host]\nkind = "openai_compat"\nlocal = true\ntier = "local"\nmodel = "m"\n'
                 'url = "http://127.0.0.1:8091/v1/chat/completions"\n')


def test_local_model_not_configured(healthy):
    c = doctor.check_local_model(mac())
    assert c.status == "WARN" and "optional" in c.summary and "docs/MODELHOST.md" in c.summary and c.fix
    c = doctor.check_local_model(info())
    assert c.status == "OK" and "optional" in c.summary
    paths.config_path().unlink()
    assert doctor.check_local_model(mac()).status == "WARN"


def test_local_model_ok_when_a_local_provider_points_at_your_own_server(healthy):
    # e.g. mlx_lm.server you start yourself: HERA needs no [local_model] host, so no warning
    write_cfg('[providers.default]\nkind = "openai_compat"\nlocal = true\ntier = "local"\n'
              'model = "mlx-community/Tiny-4bit"\nurl = "http://127.0.0.1:8080/v1/chat/completions"\n'
              'dialect = "mlx_lm"\n')
    c = doctor.check_local_model(mac())
    assert c.status == "OK" and "default" in c.summary and "127.0.0.1:8080" in c.summary


def test_local_model_unreadable_config_warns_without_content(healthy):
    write_cfg("[local_model]\nno_such_setting = 'SEKRIT'\n")
    c = doctor.check_local_model(mac())
    assert c.status == "FAIL" and "SEKRIT" not in c.summary + c.fix


def test_local_model_mlx_program_missing_fails(healthy, monkeypatch):
    write_cfg('[local_model]\nruntime = "mlx"\nmodel = "mlx-community/Tiny-4bit"\n')
    monkeypatch.setattr(shutil, "which", lambda name: None)
    c = doctor.check_local_model(mac())
    assert c.status == "FAIL" and "mlx_lm.server" in c.summary and "pip install mlx-lm" in c.fix


def test_local_model_mlx_repo_id_is_refused_cached_or_not(healthy, monkeypatch, tmp_path):
    # the host refuses a repo id at start (models.lock lists local files only), so doctor says so too
    write_cfg('[local_model]\nruntime = "mlx"\nmodel = "mlx-community/Tiny-4bit"\n' + HOST_PROVIDER)
    monkeypatch.setattr(shutil, "which", lambda name: "/opt/bin/" + name)
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "hub"))
    c = doctor.check_local_model(mac())
    assert c.status == "FAIL" and "refuse" in c.summary and "snapshot_download" not in (c.fix or "")
    (tmp_path / "hub" / "models--mlx-community--Tiny-4bit" / "snapshots" / "abc").mkdir(parents=True)
    c = doctor.check_local_model(mac())
    assert c.status == "FAIL" and "refuse" in c.summary


def test_local_model_llama_cpp_needs_the_gguf_file(healthy, monkeypatch, tmp_path):
    gguf = tmp_path / "m.gguf"
    write_cfg(f'[local_model]\nruntime = "llama.cpp"\nmodel = "{gguf.as_posix()}"\nmodel_format = "gguf"\n'
              'model_thinks = false\n')
    monkeypatch.setattr(shutil, "which", lambda name: "/opt/bin/" + name)
    c = doctor.check_local_model(info())
    assert c.status == "FAIL" and "m.gguf" in c.summary and "model" in c.fix
    gguf.write_bytes(b"GGUF" + b"\0" * 20)
    from hera import modelpolicy
    modelpolicy.add_entry(gguf)
    write_cfg(f'[local_model]\nruntime = "llama.cpp"\nmodel = "{gguf.as_posix()}"\nmodel_format = "gguf"\n'
              'model_thinks = false\nport = 8091\n' + HOST_PROVIDER)
    c = doctor.check_local_model(info())
    assert c.status == "OK", c


def test_local_model_raw_command(healthy, tmp_path):
    missing = (tmp_path / "nope" / "server").as_posix()
    write_cfg(f'[local_model]\ncommand = ["{missing}", "--port", "{{port}}"]\n')
    c = doctor.check_local_model(mac())
    assert c.status == "FAIL" and "was not found" in c.summary and "command" in c.fix
    exe = Path(sys.executable).as_posix()
    model = (tmp_path / "w.gguf").as_posix()
    write_cfg(f'[local_model]\ncommand = ["{exe}", "-m", "{model}", "--port", "{{port}}"]\nport = 8091\n'
              + HOST_PROVIDER)
    c = doctor.check_local_model(mac())
    assert c.status == "FAIL" and "w.gguf" in c.summary
    (tmp_path / "w.gguf").write_bytes(b"x")
    assert doctor.check_local_model(mac()).status == "OK"


def test_local_model_external_is_ok(healthy):
    write_cfg('[local_model]\nruntime = "external"\nmodel = "mlx-community/Tiny-4bit"\nport = 8091\n'
              + HOST_PROVIDER)
    c = doctor.check_local_model(mac())
    assert c.status == "OK" and "start yourself" in c.summary, c


def test_local_model_auto_names_what_it_would_pick(healthy, monkeypatch):
    from hera import runtimes
    from hera.capability import Backend, CapabilityRecord, Runtime
    rec = CapabilityRecord(
        schema_version=1, source="probed", probed_at=0.0, os="macos", os_version="x", arch="arm64", wsl2=None,
        container=False, cpu_model="cpu", cores_logical=8, cores_physical=8, features=(), ram_total_gb=16.0,
        ram_available_gb=8.0, unified_memory=True, gpus=(),
        backends=(Backend("metal", "test"), Backend("cpu", "test")),
        runtimes=(Runtime("mlx_lm", "mlx_lm", "1.0"),),
        on_battery=None, cpu_load_1m=None, detectors=(), bench=None, unknown=())
    monkeypatch.setattr(runtimes, "probe_record", lambda: rec)
    write_cfg('[local_model]\nruntime = "auto"\nmodel = "mlx-community/Tiny-4bit"\nport = 8091\n'
              + HOST_PROVIDER)
    c = doctor.check_local_model(mac())
    assert c.status == "OK" and "MLX" in c.summary, c


def test_local_model_check_never_starts_the_host(healthy, monkeypatch):
    from hera import modelhost
    write_cfg('[local_model]\nruntime = "mlx"\nmodel = "mlx-community/Tiny-4bit"\n')
    monkeypatch.setattr(modelhost, "ModelHost", lambda *a, **k: pytest.fail("doctor must not start the host"))
    monkeypatch.setattr(modelhost, "_default_spawn", lambda *a, **k: pytest.fail("doctor must not spawn"))
    doctor.check_local_model(mac())
    doctor.collect()


# provider
def test_provider_fix_names_the_exact_variable_and_warns_against_pasting(healthy, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    c = doctor.check_provider()
    assert "`export ANTHROPIC_API_KEY=<your key>`" in c.fix and "Never paste a key into a chat" in c.fix
    write_cfg('[providers.x]\nkind = "openai_compat"\nurl = "https://example.invalid/v1"\nmodel = "m"\n')
    c = doctor.check_provider()
    assert c.status == "WARN" and "[providers.x]" in c.fix and "key_env" in c.fix and "Never paste" in c.fix


# grouping and verdict
def mk(status, id_, fix="do this"):
    return doctor.Check(id_, status, f"{id_} summary", None if status == "OK" else fix)


def test_render_groups_fail_then_warn_then_ok_and_ends_with_a_verdict():
    out = doctor.render([mk("OK", "a"), mk("WARN", "b"), mk("FAIL", "c"), mk("FAIL", "d"), mk("OK", "e")])
    lines = out.splitlines()
    i_fix, i_look, i_good = (lines.index(t) for t in ("Needs fixing (2)", "Worth a look (1)", "Good (2)"))
    assert i_fix < i_look < i_good
    assert lines[i_fix + 1].split()[:2] == ["FAIL", "c"] and lines[i_fix + 2].strip() == "fix: do this"
    assert lines[-1] == "2 things to fix - start with the first one"
    assert lines[-2].startswith("NOT READY: 2 FAIL, 1 WARN")


@pytest.mark.parametrize("statuses, last", [
    (["OK", "OK"], "HERA is ready"), (["OK", "WARN"], "HERA is ready (1 worth a look)"),
    (["FAIL", "WARN", "OK"], "1 thing to fix - start with the first one")])
def test_verdict(statuses, last):
    checks = [mk(s, f"x{i}") for i, s in enumerate(statuses)]
    assert doctor.verdict(checks) == last and doctor.render(checks).splitlines()[-1] == last


def test_empty_groups_are_left_out():
    out = doctor.render([mk("OK", "a")])
    assert "Needs fixing" not in out and "Worth a look" not in out and "Good (1)" in out


def test_healthy_output_says_ready_and_json_has_counts_and_verdict(healthy, capsys):
    assert cli.main(["doctor"]) == 0
    assert capsys.readouterr().out.rstrip().splitlines()[-1] == "HERA is ready"
    assert cli.main(["doctor", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["verdict"] == "HERA is ready" and doc["counts"] == {"FAIL": 0, "WARN": 0, "OK": len(doc["checks"])}
    assert doc["report"] is None
    assert {c["id"] for c in doc["checks"]} >= {"arch", "install", "home", "disk", "memory", "local_model"}


def test_new_checks_run_in_a_sensible_order(healthy):
    ids = [c.id for c in doctor.collect()]
    assert ids.index("arch") < ids.index("python") < ids.index("install") < ids.index("git")
    assert ids.index("home") < ids.index("store") and ids[-1] == "local_model"


# the report
PLANTED = ("sk-ant-SECRET-VALUE-1234", "tok-PLANTED-ENV-9999", "hunter2planted", "PLANTED-HEADER-VALUE",
           "PLANTED-URL-KEY", "PLANTED-ARG-KEY", "PLANTEDMODELVALUE", "PLANTEDBEARERTOKEN", "PLANTED-LOG-KEY",
           "PLANTED-CMD-ASSIGN")


@pytest.fixture
def planted(healthy, tmp_path, monkeypatch):
    """Fake keys in the environment, in hera.toml and in HERA's logs; HOME is the test's tmp dir."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("MY_SERVICE_TOKEN", "tok-PLANTED-ENV-9999")
    monkeypatch.setenv("HERA_DB_PASSWORD", "hunter2planted")
    exe = Path(sys.executable).as_posix()
    write_cfg('[models]\ncheap = "sk-ant-api03-PLANTEDMODELVALUE"\n'
              f'[local_model]\ncommand = ["{exe}", "--api-key", "PLANTED-ARG-KEY", "--token=PLANTED-CMD-ASSIGN", '
              '"--port", "{port}"]\n'
              '[providers.default]\nkind = "anthropic"\nurl = "https://api.anthropic.com/v1/messages"\n'
              'model = "m"\nkey_env = "ANTHROPIC_API_KEY"\n'
              '[providers.default.extra_headers]\nx-api-key = "PLANTED-HEADER-VALUE"\n'
              '[providers.loc]\nkind = "openai_compat"\nurl = "http://127.0.0.1:8091/v1?api_key=PLANTED-URL-KEY"\n'
              'model = "m"\ntier = "local"\nlocal = true\n')
    (healthy / "logs" / "modelhost.log").write_text(
        "".join(f"old line {i}\n" for i in range(30)) + "server started on 127.0.0.1:8091\n"
        "Authorization: Bearer PLANTEDBEARERTOKEN123\napi_key=PLANTED-LOG-KEY\n", encoding="utf-8")
    (healthy / "logs" / "modelhost.jsonl").write_text('{"event": "start", "detail": {"port": 8091}}\n')
    return tmp_path


def test_report_is_written_redacted_and_complete(planted, capsys):
    out_dir = planted / "out"
    out_dir.mkdir()
    code = cli.main(["doctor", "--report", str(out_dir)])
    printed = capsys.readouterr().out
    report = out_dir / "hera-doctor-report.txt"
    assert code == 0 and report.is_file()
    assert str(report) in printed and "send this file; it contains no keys" in printed
    text = report.read_text(encoding="utf-8")
    for secret in PLANTED:
        assert secret not in text, secret
    assert str(planted) not in text and "~/home" in text                 # the home directory is ~
    assert "Needs fixing" in text or "Good (" in text
    assert f"HERA version: {doctor.__version__}" in text and "HERA commit:" in text
    assert f"state store schema: {db.SCHEMA_VERSION} (this build: {db.SCHEMA_VERSION})" in text
    assert "Python:" in text and "OS:" in text and "CPU:" in text
    assert "ANTHROPIC_API_KEY is set (value never written)" in text
    assert "modelhost.log" not in text and "old line" not in text          # raw server output never goes in
    assert "== Log modelhost.jsonl (last 20 lines) ==" in text


def test_report_without_logs_skips_the_log_section(healthy, tmp_path, capsys):
    target = tmp_path / "r.txt"
    assert cli.main(["doctor", "--report", str(target)]) == 0
    assert "== Log" not in target.read_text(encoding="utf-8")


def test_report_default_place(healthy, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "u"))
    (tmp_path / "u").mkdir()
    monkeypatch.setattr(compat, "os_family", lambda: "macos")
    assert doctor.default_report_path() == tmp_path / "hera-doctor-report.txt"       # no Desktop: cwd
    (tmp_path / "u" / "Desktop").mkdir()
    assert doctor.default_report_path() == tmp_path / "u" / "Desktop" / "hera-doctor-report.txt"
    monkeypatch.setattr(compat, "os_family", lambda: "linux")
    assert doctor.default_report_path() == tmp_path / "hera-doctor-report.txt"
    assert cli.main(["doctor", "--report"]) == 0
    assert (tmp_path / "hera-doctor-report.txt").is_file()


def test_report_with_json_keeps_stdout_json(planted, capsys):
    target = planted / "r.txt"
    assert cli.main(["doctor", "--json", "--report", str(target)]) == 0
    out = capsys.readouterr()
    assert json.loads(out.out)["report"] == str(target) and "it contains no keys" in out.err


def test_report_that_cannot_be_written_is_an_error(healthy, tmp_path, capsys):
    assert cli.main(["doctor", "--report", str(tmp_path / "no" / "such" / "dir" / "r.txt")]) == 1
    assert "could not write the report" in capsys.readouterr().err


def test_report_exit_code_follows_the_checks(healthy, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(doctor, "_git_version", lambda: (None, None))
    assert cli.main(["doctor", "--report", str(tmp_path / "r.txt")]) == 1
    assert "git was not found" in (tmp_path / "r.txt").read_text(encoding="utf-8")


def test_redact_hides_secret_env_values_key_shapes_and_assignments(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    env = {"SOME_API_KEY": "abcdPLANTED", "GH_TOKEN": "zzPLANTEDzz", "PATH": "/usr/bin", "SHORT_KEY": "ab"}
    text = (f"a abcdPLANTED b zzPLANTEDzz /usr/bin sk-proj-0123456789abcdef ghp_0123456789abcdefABCDEF "
            f"password: hunter2 token=\"t0k3n\" {tmp_path}/x export ANTHROPIC_API_KEY=<your key> ab")
    got = doctor.redact(text, env)
    for bad in ("abcdPLANTED", "zzPLANTEDzz", "sk-proj-0123", "ghp_0123", "hunter2", "t0k3n", str(tmp_path)):
        assert bad not in got, bad
    assert "/usr/bin" in got and "~/x" in got and "ANTHROPIC_API_KEY=<your key>" in got


def test_report_makes_no_network_call(planted, monkeypatch, capsys):
    def refuse(*a, **k):
        raise AssertionError("doctor must not use the network")
    monkeypatch.setattr(socket, "socket", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    assert cli.main(["doctor", "--report", str(planted / "r.txt")]) in (0, 1)


def test_redact_keeps_ordinary_settings_whose_names_only_resemble_secrets():
    text = '"max_context_tokens": 12000, max_tokens = 4096, keyboard: us, x-api-key: abc123secret'
    got = doctor.redact(text, {})
    assert "12000" in got and "4096" in got and "us" in got and "abc123secret" not in got


# review fixes: URLs, headers, long tokens, HERA_* values, PATH, raw server log
def test_report_hides_url_credentials_path_tokens_headers_and_path_entries(planted, monkeypatch, capsys):
    monkeypatch.setenv("HERA_UPSTREAM", "https://hera-user:PLANTEDURLPASS@proxy.example.test:8443/v1/tok_PLANTEDPATH")
    monkeypatch.setenv("PATH", "/opt/homebrew/bin" + os.pathsep + "/opt/x/sk-PLANTEDPATHKEY0123456789"
                       + os.pathsep + "/usr/bin")
    write_cfg('[providers.p]\nkind = "openai_compat"\n'
              'url = "https://u:PLANTEDCFGPASS@api.example.test/v1/tok_PLANTEDCFGPATH?x=1"\n'
              'model = "m"\nkey_env = "P_KEY"\n')
    (planted / "home" / "logs" / "modelhost.jsonl").write_text(
        '{"event": "start", "detail": {"hdr": "Authorization: Basic dXNlcjpQTEFOVEVEQkFTSUM="}}\n'
        '{"event": "x", "detail": {"why": "Basic QWxhZGRpbjpvcGVuIHNlc2FtZQ== was refused"}}\n'
        '{"event": "y", "detail": {"id": "a8Fk3Lq9Zp2Xv7Rt4Wm6Ny1Bc5Hd0Jg8Ks"}}\n', encoding="utf-8")
    target = planted / "r.txt"
    cli.main(["doctor", "--report", str(target)])
    text = target.read_text(encoding="utf-8")
    for bad in ("PLANTEDURLPASS", "hera-user", "tok_PLANTEDPATH", "PLANTEDCFGPASS", "tok_PLANTEDCFGPATH",
                "sk-PLANTEDPATHKEY", "/opt/x", "dXNlcjpQTEFOVEVEQkFTSUM", "QWxhZGRpbjpvcGVu",
                "a8Fk3Lq9Zp2Xv7Rt4Wm6Ny1Bc5Hd0Jg8Ks", "/usr/bin"):
        assert bad not in text, bad
    assert "HERA_UPSTREAM=https://proxy.example.test:8443" in text
    assert "url https://api.example.test," in text
    assert "PATH: 3 entries" in text and "/opt/homebrew/bin on it: yes" in text


def test_report_path_line_says_whether_the_venv_is_on_path(healthy, monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(Path(sys.prefix) / "bin"))
    assert "1 entries; HERA's .venv/bin on it: yes; /opt/homebrew/bin on it: no" in doctor.build_report([])
    monkeypatch.setenv("PATH", str(tmp_path))
    assert "HERA's .venv/bin on it: no" in doctor.build_report([])


def test_url_origin_keeps_only_scheme_host_and_port():
    assert doctor.url_origin("https://u:p@h.example:8443/a/tok_1?k=v#f") == "https://h.example:8443"
    assert doctor.url_origin("http://127.0.0.1:8091/v1") == "http://127.0.0.1:8091"
    assert doctor.url_origin("https://[::1]:9/x") == "https://[::1]:9"
    assert doctor.url_origin("not a url") == "[hidden]"


def test_redact_review_cases():
    text = ("see https://bob:hunter22@git.example.test/org/repo.git and ftp://x:y@h/z; "
            "Proxy-Authorization: Basic Ym9iOmh1bnRlcjIy\nX-Api-Key: abc\n"
            "token Zx9Qw8Er7Ty6Ui5Op4As3Df2Gh1Jk0LmNb end; "
            "plain words basic information stay; 0123456789abcdef0123456789abcdef0123 hash-like hidden; "
            "a long_but_plain_identifier_without_digits_at_all stays; Linux-6.18.44-fc-v726-x86_64-with-glibc2.39")
    got = doctor.redact(text, {})
    for bad in ("bob", "hunter22", "org/repo", "x:y", "Ym9iOmh1bnRlcjIy", "abc\n", "Zx9Qw8Er7Ty6",
                "0123456789abcdef0123"):
        assert bad not in got, bad
    assert "https://git.example.test" in got and "ftp://h" in got
    assert "basic information stay" in got and "long_but_plain_identifier_without_digits_at_all" in got
    assert "Linux-6.18.44-fc-v726-x86_64-with-glibc2.39" in got


def test_wording_arch_and_install_fixes(monkeypatch):
    monkeypatch.setattr(doctor, "_sysctl", sysctl(sysctl_proc_translated="1"))
    fix = doctor.check_arch(mac("x86_64")).fix
    assert "brew install python@3.12" in fix and "python.org" in fix and "./scripts/setup-mac.sh" in fix
    assert "installs" not in fix
    monkeypatch.setattr(doctor, "_which_hera", lambda: None)
    fix = doctor.check_install(mac()).fix
    assert fix.index("./scripts/setup-mac.sh") < fix.index(".venv" if ".venv" in fix else "bin/hera") \
        < fix.index("activate")
    assert "`hera` shortcut" in fix and "last option" in fix
    assert "installs" not in doctor.check_install(mac()).fix


# ---- W4.F: receipts and hidden checks recorded before they were labelled never-leaving ----------------
_RECEIPT_ID = "invented-receipt-ffee01"
_HIDDEN_ID = "chk-invented-hidden-7"


def _old_records(receipts=1, hidden=1):
    """Rows as a store written before W4.5c has them: a receipt and a hidden check, no label rows."""
    con = db.connect(paths.db_path())
    for n in range(receipts):
        con.execute("INSERT INTO receipts(id, task_id, candidate_commit, checkset_hash, env_hash, receipt_json, "
                    "created_at) VALUES (?, 'toy', 'c0', 'cs0', 'e0', ?, 1.0)",
                    (f"{_RECEIPT_ID}-{n}", json.dumps({"invented": n})))
    for n in range(hidden):
        con.execute("INSERT INTO checks(id, checkset_hash, requirement_id, kind, visibility, sha256) "
                    "VALUES (?, 'cs-invented', 'R-1', 'contract', 'hidden', ?)", (f"{_HIDDEN_ID}-{n}", "ab" * 32))
    con.execute("INSERT INTO checks(id, checkset_hash, requirement_id, kind, visibility, sha256) "
                "VALUES ('chk-invented-visible', 'cs-invented', 'R-1', 'contract', 'visible', ?)", ("cd" * 32,))
    con.close()


def test_labels_ok_on_a_fresh_store_and_with_no_store(healthy):
    assert doctor.check_labels().status == "OK"
    assert by_id(doctor.collect())["labels"].status == "OK"
    paths.db_path().unlink()
    for suffix in ("-wal", "-shm"):
        Path(str(paths.db_path()) + suffix).unlink(missing_ok=True)
    assert doctor.check_labels().status == "OK" and not paths.db_path().exists()   # looking never creates it


def test_unlabelled_receipts_and_hidden_checks_are_counted_and_init_backfills_them(healthy, capsys):
    _old_records(receipts=2, hidden=1)
    c = doctor.check_labels()
    assert c.status == "WARN" and c.summary.startswith("2 receipts and 1 hidden check ")
    assert "`hera init`" in c.fix
    assert _RECEIPT_ID not in c.summary + c.fix and _HIDDEN_ID not in c.summary + c.fix   # a count, nothing else
    assert cli.main(["doctor"]) == 0 and "hera init" in capsys.readouterr().out
    assert cli.main(["init"]) == 0
    assert doctor.check_labels().status == "OK"


def test_a_loose_or_stale_label_still_counts(healthy):
    _old_records(receipts=1, hidden=1)
    con = db.connect(paths.db_path())
    con.execute("INSERT INTO labels(artefact_id, repo_class, content_hash, findings_json, derived_from_json) "
                "VALUES (?, 'public', ?, '[]', '[]')", (f"receipt:{_RECEIPT_ID}-0", "00" * 32))   # looser class
    con.execute("INSERT INTO labels(artefact_id, repo_class, content_hash, findings_json, derived_from_json) "
                "VALUES (?, 'sensitive', ?, '[]', '[]')", (f"hidden-check:cs-invented:{_HIDDEN_ID}-0", "ee" * 32))
    con.close()                                                              # ^ stale hash
    assert doctor.check_labels().summary.startswith("1 receipt and 1 hidden check ")


def _label_rows():
    con = sqlite3.connect(paths.db_path())
    try:
        return con.execute("SELECT * FROM labels ORDER BY artefact_id").fetchall()
    finally:
        con.close()


def test_counting_labels_writes_nothing(healthy):
    _old_records()
    before = _label_rows()
    doctor.collect()
    assert _label_rows() == before


def test_labels_are_not_counted_in_a_store_newer_than_this_build(healthy):
    con = sqlite3.connect(paths.db_path())
    con.execute(f"PRAGMA user_version={db.SCHEMA_VERSION + 1}")
    con.close()
    c = doctor.check_labels()
    assert c.status == "WARN" and "could not count" in c.summary and "store" in c.fix
