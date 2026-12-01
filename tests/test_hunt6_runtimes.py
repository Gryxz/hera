"""Bug hunt 6: src/hera/runtimes.py."""
from __future__ import annotations

from pathlib import Path

from hera.capability import Backend, CapabilityRecord, Runtime
from hera.modelpolicy import add_entry
from hera.runtimes import BY_ID, ModelSpec, PortOverride, render_launch, select_ports


def _gguf(path: Path, pad: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"GGUF" + b"\0" * pad)
    return path


def _render(model: Path, **kw):
    return render_launch(BY_ID["llama.cpp"], model=str(model), port_no=8091, context=12000, memory_gb=9.0,
                         vram_gb=None, **kw)


def test_checked_model_path_is_not_rewritten_by_later_placeholders(hera_home, tmp_path):
    # a real folder literally named "{port}", holding the one file listed in models.lock
    checked = _gguf(tmp_path / "{port}" / "m.gguf", 20)
    add_entry(checked)
    # a different, never-locked file where the substituted path points
    other = _gguf(tmp_path / "8091" / "m.gguf", 40)

    argv = _render(checked).argv

    got = argv[argv.index("-m") + 1]
    assert got == str(checked.resolve()), f"launch loads {got} (unlocked: {got == str(other.resolve())})"


def test_auto_does_not_pick_llama_cpp_when_only_llama_cli_exists():
    # capability.py records llama-cli as "llama.cpp"; the port launches llama-server, which is absent
    record = CapabilityRecord(
        schema_version=1, source="probed", probed_at=0.0, os="linux", os_version="x", arch="x86_64",
        wsl2=False, container=False, cpu_model="cpu", cores_logical=8, cores_physical=8, features=(),
        ram_total_gb=16.0, ram_available_gb=8.0, unified_memory=False, gpus=(),
        backends=(Backend("cpu", "test"),),
        runtimes=(Runtime("llama.cpp", "llama-cli", "1.0"), Runtime("ollama", "ollama", "1.0")),
        on_battery=None, cpu_load_1m=None, detectors=(), bench=None, unknown=())

    sel = select_ports(record, ModelSpec("m", "auto", False))

    assert sel.pick == "ollama", (sel.pick, sel.verdict("llama.cpp").reason)


def test_executable_override_with_tilde_is_expanded_like_doctor_does(hera_home, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    exe = tmp_path / "home" / "bin" / "llama-server"
    exe.parent.mkdir(parents=True)
    exe.write_text("#!/bin/sh\nexit 0\n")
    exe.chmod(0o755)
    model = _gguf(tmp_path / "models" / "m.gguf", 20)
    add_entry(model)
    from hera.doctor import _exe_found
    assert _exe_found("~/bin/llama-server") == str(exe)      # doctor reports it as installed

    argv = _render(model, override=PortOverride(executable="~/bin/llama-server")).argv

    assert argv[0] == str(exe)                               # what is handed to Popen (no shell)
