"""`hera doctor` fixes from review session B (part 2): the `hera` shortcut in the shell startup file, what
runtime = "auto" would really pick, a host port no local provider points at, an unreadable hera.toml, the
MLX install hint, and the model policy the host applies at start. Machine facts are faked; nothing here
starts a host, opens a socket or hashes a real model."""
import shutil
import sys
from pathlib import Path

import pytest

from hera import compat, doctor, modelpolicy, paths, runtimes
from hera.capability import Backend, CapabilityRecord, Runtime

pytestmark = pytest.mark.portable


def info(os_family="linux", machine="x86_64"):
    return compat.PlatformInfo(os_family=os_family, machine=machine, is_wsl2=False,
                               is_apple_silicon=os_family == "macos" and machine == "arm64",
                               python=(3, 13, 1), case_sensitive_fs=None, is_windows_mount=False)


def mac():
    return info("macos", "arm64")


def rec(runtimes_found=(), known=True):
    return CapabilityRecord(
        schema_version=1, source="probed", probed_at=0.0, os="macos", os_version="x", arch="arm64", wsl2=None,
        container=False, cpu_model="cpu", cores_logical=8, cores_physical=8, features=(), ram_total_gb=16.0,
        ram_available_gb=8.0, unified_memory=True, gpus=(),
        backends=(Backend("metal", "test"), Backend("cpu", "test")),
        runtimes=tuple(Runtime(n, v, "1.0") for n, v in runtimes_found) if known else None,
        on_battery=None, cpu_load_1m=None, detectors=(), bench=None, unknown=())


@pytest.fixture
def home(hera_home):
    return hera_home


HOST_PROVIDER = ('\n[providers.host]\nkind = "openai_compat"\nlocal = true\ntier = "local"\nmodel = "m"\n'
                 'url = "http://127.0.0.1:8091/v1/chat/completions"\n')


def write_cfg(text):
    paths.config_path().write_text(text, encoding="utf-8")


# ---- 5: the `hera` shortcut setup adds to the shell startup file -------------------------------------
@pytest.fixture
def no_hera_on_path(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor, "_in_venv", lambda: True)
    monkeypatch.setattr(doctor, "_which_hera", lambda: None)
    user = tmp_path / "user"
    user.mkdir()
    monkeypatch.setenv("HOME", str(user))
    return user


@pytest.mark.parametrize("rc", [".zshrc", ".bash_profile", ".bashrc"])
def test_install_shortcut_in_the_rc_file_is_ok_and_never_sends_you_back_to_setup(no_hera_on_path, rc):
    exe = Path(sys.prefix) / "bin" / "hera"
    (no_hera_on_path / rc).write_text(f"export X=1\nalias hera=\"'{exe}'\"  {doctor.SETUP_MARK}\n", encoding="utf-8")
    c = doctor.check_install(mac())
    assert c.status == "OK" and "shortcut" in c.summary and rc in c.summary, c
    assert "setup-mac.sh" not in c.summary + (c.fix or "")


def test_install_without_the_shortcut_still_warns(no_hera_on_path):
    (no_hera_on_path / ".zshrc").write_text("alias hera=/somewhere/else/hera\n", encoding="utf-8")
    c = doctor.check_install(mac())
    assert c.status == "WARN" and "command not found" in c.summary and "setup-mac.sh" in c.fix


def test_install_shortcut_to_another_copy_is_not_counted(no_hera_on_path):
    (no_hera_on_path / ".zshrc").write_text(f"alias hera=\"'/other/venv/bin/hera'\"  {doctor.SETUP_MARK}\n",
                                            encoding="utf-8")
    assert doctor.check_install(mac()).status == "WARN"


# ---- 9: runtime = "auto" says what it would really pick -------------------------------------------------
AUTO_CFG = '[local_model]\nruntime = "auto"\nmodel = "mlx-community/Tiny-4bit"\n' + HOST_PROVIDER


def test_auto_with_nothing_installed_fails_like_host_start(home, monkeypatch):
    write_cfg(AUTO_CFG)
    monkeypatch.setattr(runtimes, "probe_record", lambda: rec())
    c = doctor.check_local_model(mac())
    assert c.status == "FAIL" and "would pick nothing" in c.summary, c
    assert "mlx-lm" in c.fix


def test_auto_with_mlx_installed_names_it(home, monkeypatch):
    write_cfg(AUTO_CFG)
    monkeypatch.setattr(runtimes, "probe_record", lambda: rec((("mlx_lm", "mlx_lm"),)))
    c = doctor.check_local_model(mac())
    assert c.status == "OK" and "MLX" in c.summary and "not started" in c.summary, c


def test_auto_when_the_probe_failed_warns(home, monkeypatch):
    write_cfg(AUTO_CFG)
    monkeypatch.setattr(runtimes, "probe_record", lambda: rec(known=False))
    assert doctor.check_local_model(mac()).status == "WARN"


# ---- 11: a host port that no local provider points at -----------------------------------------------------
PROVIDER_8080 = ('[providers.default]\nkind = "openai_compat"\nlocal = true\ntier = "local"\nmodel = "m"\n'
                 'url = "http://127.0.0.1:8080/v1/chat/completions"\n')


def test_external_host_port_with_no_provider_pointing_there_warns(home):
    write_cfg('[local_model]\nruntime = "external"\n' + PROVIDER_8080)
    c = doctor.check_local_model(mac())
    assert c.status == "WARN" and "8091" in c.summary and "127.0.0.1:8080" in c.summary, c
    assert "port = " in c.fix


def test_external_host_port_matching_a_provider_is_ok(home):
    write_cfg('[local_model]\nruntime = "external"\nport = 8080\n' + PROVIDER_8080)
    c = doctor.check_local_model(mac())
    assert c.status == "OK" and "8080" in c.summary, c


# ---- 12: an unreadable hera.toml is a FAIL that says where, never what -----------------------------------
def test_unreadable_toml_fails_and_names_the_line(home):
    write_cfg("this = is not [valid toml")
    for c in (doctor.check_provider(), doctor.check_local_model(mac())):
        assert c.status == "FAIL" and "line 1" in c.summary and "valid toml" not in c.summary + c.fix, c
        assert "hera host status" in c.fix
    assert "line 1" in doctor._settings_lines()[0]


def test_rejected_setting_names_the_key_but_never_the_value(home):
    write_cfg("[budget]\nper_month_usd = -5123.0\n")
    for c in (doctor.check_provider(), doctor.check_local_model(mac())):
        assert c.status == "FAIL" and "budget.per_month_usd" in c.summary and "5123" not in c.summary + c.fix, c
    write_cfg('[providers.x]\nkind = "openai_compat"\nurl = "http://127.0.0.1:1/v1"\nmodel = "m"\n'
              'dialect = "SEKRITD"\n')
    c = doctor.check_provider()
    assert c.status == "FAIL" and "providers.x" in c.summary and "SEKRIT" not in c.summary + c.fix


# ---- 13: the MLX install hint works from any folder ------------------------------------------------------
def test_mlx_install_hint_uses_the_absolute_activate_path(home, monkeypatch):
    write_cfg('[local_model]\nruntime = "mlx"\nmodel = "/models/x"\n')
    monkeypatch.setattr(shutil, "which", lambda name: None)
    c = doctor.check_local_model(mac())
    assert c.status == "FAIL" and doctor._tilde(Path(sys.prefix) / "bin" / "activate") in c.fix
    assert ". .venv/bin/activate" not in c.fix


# ---- 28: doctor applies the model policy the host applies at start ----------------------------------------
def safetensors_folder(where: Path) -> Path:
    where.mkdir(parents=True)
    header = b'{"__metadata__":{}}'
    (where / "model.safetensors").write_bytes(len(header).to_bytes(8, "little") + header + b"\0" * 8)
    return where


@pytest.mark.parametrize("cached", [False, True])
def test_a_repo_id_fails_because_the_host_refuses_it(home, monkeypatch, tmp_path, cached):
    write_cfg('[local_model]\nruntime = "mlx"\nmodel = "mlx-community/Tiny-4bit"\n')
    monkeypatch.setattr(shutil, "which", lambda name: "/opt/bin/" + name)
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "hub"))
    if cached:
        (tmp_path / "hub" / "models--mlx-community--Tiny-4bit" / "snapshots" / "abc").mkdir(parents=True)
    c = doctor.check_local_model(mac())
    assert c.status == "FAIL" and "refuse" in c.summary, c
    assert "hera model add" in c.fix and "snapshot_download" not in c.fix and "huggingface_hub" not in c.fix


def test_a_folder_not_in_models_lock_fails_then_ok_once_added(home, monkeypatch, tmp_path):
    folder = safetensors_folder(tmp_path / "models" / "tiny")
    write_cfg(f'[local_model]\nruntime = "mlx"\nmodel = "{folder.as_posix()}"\n' + HOST_PROVIDER)
    monkeypatch.setattr(shutil, "which", lambda name: "/opt/bin/" + name)
    c = doctor.check_local_model(mac())
    assert c.status == "FAIL" and "models.lock" in c.summary, c
    modelpolicy.add_model(folder)
    c = doctor.check_local_model(mac())
    assert c.status == "OK" and "not started" in c.summary, c


def test_a_gguf_must_be_in_models_lock(home, monkeypatch, tmp_path):
    gguf = tmp_path / "m.gguf"
    gguf.write_bytes(b"GGUF" + b"\0" * 20)
    write_cfg(f'[local_model]\nruntime = "llama.cpp"\nmodel = "{gguf.as_posix()}"\nmodel_format = "gguf"\n'
              'model_thinks = false\n' + HOST_PROVIDER)
    monkeypatch.setattr(shutil, "which", lambda name: "/opt/bin/" + name)
    assert doctor.check_local_model(info()).status == "FAIL"
    modelpolicy.add_entry(gguf)
    assert doctor.check_local_model(info()).status == "OK"


def test_the_how_hint_asks_for_an_absolute_model_folder(home):
    write_cfg("[budget]\nper_month_usd = 5.0\n")
    c = doctor.check_local_model(mac())
    assert c.status == "WARN" and "absolute path" in c.fix and "hera model add" in c.fix
