"""Runtime ports (runtimes.py) and their wiring into the model host: argv rendering per port, selection
across capability fixtures, configuration validation and backward compatibility, the thinking refusal,
the port race, the external endpoint and native Windows. Fake servers on 127.0.0.1 only: no real
runtime is ever started or downloaded."""
import json
import os
import socket
import stat
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from hera import cli, config, modelhost, runtimes
from hera.modelpolicy import add_entry
from hera.capability import Backend, CapabilityRecord, Gpu, Runtime
from hera.modelhost import (HostSettings, HostStartError, HostUnavailable, ModelHost, listener_owner,
                            parse_proc_net_tcp)
from hera.runtimes import (BY_ID, PORT_IDS, PORTS, UNVERIFIED, ModelSpec, PortOverride, render_launch,
                           select_ports)
from test_modelhost import FAKE, GB20, Spawner, free_port, records

GIB = 1024 ** 3
LOCKED = {}                                   # port id -> a fake model listed in models.lock (SEC.3)


@pytest.fixture(autouse=True)
def locked_models(hera_home, tmp_path):
    """Every launch now needs a model listed in <HERA_HOME>/models.lock: an invented GGUF file and an
    invented safetensors folder, locked through the policy's own add_entry."""
    gguf = tmp_path / "models" / "m.gguf"
    gguf.parent.mkdir(parents=True)
    gguf.write_bytes(b"GGUF" + b"\0" * 20)
    folder = tmp_path / "models" / "hf"
    folder.mkdir()
    header = b'{"__metadata__":{}}'
    (folder / "model.safetensors").write_bytes(len(header).to_bytes(8, "little") + header + b"\0" * 8)
    add_entry(gguf)
    add_entry(folder / "model.safetensors")
    LOCKED.clear()
    LOCKED.update({"llama.cpp": str(gguf.resolve()), "mlx": str(folder.resolve()), "vllm": str(folder.resolve())})
    yield LOCKED
    LOCKED.clear()


# ---- capability fixtures ---------------------------------------------------------------------------------
def rec(os_name, arch, backends, *, runtimes=(), gpus=(), wsl2=None, ram=16.0, known_runtimes=True):
    return CapabilityRecord(
        schema_version=1, source="probed", probed_at=0.0, os=os_name, os_version="x", arch=arch, wsl2=wsl2,
        container=False, cpu_model="cpu", cores_logical=8, cores_physical=8, features=(), ram_total_gb=ram,
        ram_available_gb=ram / 2, unified_memory=os_name == "macos" and arch == "arm64", gpus=tuple(gpus),
        backends=tuple(Backend(b, "test") for b in backends),
        runtimes=tuple(Runtime(n, v, "1.0") for n, v in runtimes) if known_runtimes else None,
        on_battery=None, cpu_load_1m=None, detectors=(), bench=None, unknown=())


APPLE = rec("macos", "arm64", ("metal", "cpu"), runtimes=(("mlx_lm", "mlx_lm"),), ram=16.0,
            gpus=(Gpu("apple", "M1 Pro", None, None, None, "metal"),))
APPLE_NOTHING_INSTALLED = rec("macos", "arm64", ("metal", "cpu"))
WSL_NVIDIA = rec("linux", "x86_64", ("cuda", "cpu"), wsl2=True, ram=32.0,
                 runtimes=(("llama.cpp", "llama-server"), ("vllm", "vllm")),
                 gpus=(Gpu("nvidia", "RTX", "560", 12.0, 11.0, "cuda"),))
AMD_ROCM = rec("linux", "x86_64", ("rocm", "vulkan", "cpu"), runtimes=(("llama.cpp", "llama-server"),),
               gpus=(Gpu("amd", "RX", None, 16.0, None, "rocm"),))
CPU_ONLY = rec("linux", "x86_64", ("cpu",), runtimes=(("llama.cpp", "llama-server"), ("ollama", "ollama")))
WINDOWS = rec("windows", "x86_64", ("cpu",))
THINKS = ModelSpec("m", "auto", True)
PLAIN = ModelSpec("m", "auto", False)


# ---- the table itself ---------------------------------------------------------------------------------------
def test_every_port_records_where_it_was_read_and_what_is_unverified():
    assert PORT_IDS == ("mlx", "llama.cpp", "ollama", "vllm", "external")
    for p in PORTS:
        assert p.sources and all(s.url.startswith("https://") and s.checked == "2026-11-18" for s in p.sources), p.id
        assert all(isinstance(f, str) and isinstance(w, str) and w for f, w in p.unverified), p.id
        assert p.ready_path.startswith("/") and p.models_path.startswith("/") and p.base_path.startswith("/")
        assert p.loopback_default in (True, False, UNVERIFIED)
        assert p.memory.mode in ("flag", "env", "not_enforceable")
        assert p.thinking.mode in ("chat_template_kwarg", "request_field", "launch_flag", "unsupported")
    assert BY_ID["vllm"].loopback_default == UNVERIFIED        # the --host default could not be confirmed
    assert "loopback_default" in BY_ID["vllm"].unverified_fields()


def test_every_launched_port_forces_the_host_and_port_itself():
    for p in PORTS:
        if not p.supervised:
            assert p.argv == () and p.env == ()
            continue
        text = " ".join(p.argv) + " " + " ".join(v for _, v in p.env)
        assert "{host}" in text and "{port}" in text, p.id


# ---- argv rendering per port -----------------------------------------------------------------------------------
def launch(pid, **kw):
    args = dict(model=LOCKED.get(pid, "MODEL"), port_no=8091, context=12000, memory_gb=9.0, vram_gb=12.0, enable_thinking=False)
    args.update(kw)
    return render_launch(BY_ID[pid], **args)


def test_mlx_argv_and_thinking_off_at_launch():
    lo = launch("mlx")
    assert lo.argv == ("mlx_lm.server", "--model", LOCKED["mlx"], "--host", "127.0.0.1", "--port", "8091",
                       "--chat-template-args", '{"enable_thinking": false}') and lo.env == ()


def test_llama_cpp_argv_has_the_context_and_one_slot():
    assert launch("llama.cpp").argv == ("llama-server", "-m", LOCKED["llama.cpp"], "--host", "127.0.0.1", "--port", "8091",
                                        "--ctx-size", "12000", "--parallel", "1", "--jinja")


def test_ollama_is_a_dedicated_serve_with_its_settings_in_the_environment():
    lo = launch("ollama")
    assert lo.argv == ("ollama", "serve")
    assert dict(lo.env) == {"OLLAMA_HOST": "127.0.0.1:8091", "OLLAMA_CONTEXT_LENGTH": "12000",
                            "OLLAMA_NUM_PARALLEL": "1", "OLLAMA_MAX_LOADED_MODELS": "1"}


def test_vllm_argv_has_a_gpu_memory_fraction_from_the_limit_and_the_gpu():
    lo = launch("vllm")
    frac = runtimes.memory_fraction(9.0, 12.0)
    assert frac == 0.69
    assert lo.argv == ("vllm", "serve", LOCKED["vllm"], "--host", "127.0.0.1", "--port", "8091", "--max-model-len",
                       "12000", "--gpu-memory-utilization", "0.69", "--default-chat-template-kwargs",
                       '{"enable_thinking": false}')
    with pytest.raises(ValueError, match="GPU's total memory is unknown"):
        launch("vllm", vram_gb=None)


def test_memory_fraction_is_rounded_down_capped_and_unknown_without_a_gpu():
    assert runtimes.memory_fraction(100.0, 12.0) == 0.95 and runtimes.memory_fraction(9.0, None) is None
    assert runtimes.memory_fraction(9.0, 0) is None
    assert runtimes.gpu_memory_gb(WSL_NVIDIA) == 12.0 and runtimes.gpu_memory_gb(APPLE) is None


def test_thinking_on_drops_the_launch_level_switch_and_overrides_are_applied():
    assert "--chat-template-args" not in launch("mlx", enable_thinking=True).argv
    lo = launch("llama.cpp", override=PortOverride("/opt/llama-server", ("--no-webui", "-ngl", "99")))
    assert lo.argv[0] == "/opt/llama-server" and lo.argv[-3:] == ("--no-webui", "-ngl", "99")


def test_a_non_loopback_host_and_an_external_launch_are_refused():
    for host in ("0.0.0.0", "localhost", "192.168.1.5", "::1", ""):
        with pytest.raises(ValueError, match="only ever binds 127.0.0.1"):
            launch("mlx", host=host)
    with pytest.raises(ValueError, match="not launched by HERA"):
        launch("external")


def test_extra_args_cannot_move_the_host_the_port_or_the_socket():
    for bad in ("--host", "--host=0.0.0.0", "--port", "--port=9", "--uds", "--bind", "--listen", "-H"):
        with pytest.raises(ValueError, match="would change the host or port"):
            runtimes.validate_extra_args("x", [bad])
    assert runtimes.validate_extra_args("x", ["--no-webui", "--hostname-like"]) == ("--no-webui", "--hostname-like")


# ---- selection ----------------------------------------------------------------------------------------------------
def verdicts(sel):
    return {v.port_id: v for v in sel.ranked}


def test_apple_silicon_16gb_picks_mlx_and_says_why_the_others_are_out():
    sel = select_ports(APPLE, THINKS)
    v = verdicts(sel)
    assert sel.pick == "mlx" and v["mlx"].status == "available" and v["mlx"].rank == 1
    assert v["vllm"].status == "incompatible" and v["vllm"].reason == "vLLM needs CUDA or ROCm; this machine has metal only"
    assert v["llama.cpp"].status == "not_installed" and v["llama.cpp"].rank > 0
    assert v["ollama"].status == "incompatible" and "cannot turn thinking off" in v["ollama"].reason


def test_wsl2_with_nvidia_12gb_prefers_llama_cpp_and_keeps_vllm_as_an_option():
    sel = select_ports(WSL_NVIDIA, THINKS)
    v = verdicts(sel)
    assert sel.pick == "llama.cpp" and [x.port_id for x in sel.ranked if x.status == "available"][:2] == ["llama.cpp", "vllm"]
    assert v["mlx"].status == "incompatible" and v["mlx"].reason == "MLX needs Metal; this machine has cuda only"


def test_linux_amd_rocm_runs_llama_cpp_and_rejects_mlx():
    sel = select_ports(AMD_ROCM, THINKS)
    assert sel.pick == "llama.cpp" and verdicts(sel)["vllm"].status == "not_installed"
    assert verdicts(sel)["mlx"].status == "incompatible"


def test_cpu_only_has_llama_cpp_only_and_vllm_is_out():
    sel = select_ports(CPU_ONLY, THINKS)
    assert sel.pick == "llama.cpp"
    assert verdicts(sel)["vllm"].reason == "vLLM needs CUDA or ROCm; this machine has cpu only"
    assert select_ports(CPU_ONLY, PLAIN).pick == "llama.cpp"            # ollama is allowed but ranked after
    assert [v.port_id for v in select_ports(CPU_ONLY, PLAIN).ranked][:2] == ["llama.cpp", "ollama"]


def test_native_windows_has_no_usable_port_at_all():
    sel = select_ports(WINDOWS, PLAIN)
    assert sel.pick is None and all(v.status == "incompatible" and "WSL2" in v.reason for v in sel.ranked)


def test_nothing_installed_means_auto_picks_nothing_and_names_what_could_be_installed():
    sel = select_ports(APPLE_NOTHING_INSTALLED, THINKS)
    assert sel.pick is None and "compatible but not installed: mlx, llama.cpp" in sel.why
    unknown = rec("linux", "x86_64", ("cpu",), known_runtimes=False)
    assert select_ports(unknown, THINKS).pick is None                 # an unknown probe is not "installed"


def test_unknown_os_is_default_deny():
    assert all(v.status == "incompatible" for v in select_ports(rec(None, None, ()), THINKS).ranked)


def test_selection_is_deterministic_and_pure():
    a, b = select_ports(WSL_NVIDIA, THINKS), select_ports(WSL_NVIDIA, THINKS)
    assert a == b
    assert [v.rank for v in a.ranked if v.rank] == list(range(1, 1 + len([v for v in a.ranked if v.rank])))


def test_model_format_filters_ports():
    gguf = ModelSpec("m", "gguf", True)
    v = verdicts(select_ports(APPLE, gguf))
    assert v["mlx"].status == "incompatible" and "mlx models" in v["mlx"].reason
    assert verdicts(select_ports(WSL_NVIDIA, ModelSpec("m", "hf", True)))["llama.cpp"].status == "incompatible"


def test_a_port_that_cannot_turn_thinking_off_is_refused_for_a_thinking_model_only():
    assert runtimes.thinking_problem(BY_ID["ollama"], THINKS) != ""
    assert runtimes.thinking_problem(BY_ID["ollama"], PLAIN) == ""
    unsupported = runtimes.ThinkingOff("unsupported", note="no switch")
    assert unsupported.effective() == (False, "no switch")
    for pid in ("mlx", "llama.cpp", "vllm", "external"):
        assert BY_ID[pid].thinking.effective()[0] is True


# ---- configuration ------------------------------------------------------------------------------------------------
def table(**kw):
    return kw


def test_a_raw_command_config_is_unchanged_by_the_new_keys():
    s = HostSettings.from_table({"command": ["serve", "--port", "{port}"], "port": 9000})
    assert s.runtime == "" and s.command == ("serve", "--port", "{port}") and s.host == "127.0.0.1"
    assert s.argv(9000, 5) == ["serve", "--port", "9000"]
    assert HostSettings.from_table({}) == HostSettings()


def test_runtime_settings_parse_and_mark_the_host_as_supervised():
    s = HostSettings.from_table(table(runtime="llama.cpp", model="/m.gguf", model_format="gguf",
                                      runtimes={"llama.cpp": {"executable": "/x/llama-server",
                                                              "extra_args": ["-ngl", "99"]}}))
    assert s.runtime == "llama.cpp" and s.command == (modelhost.RUNTIME_MARKER + "llama.cpp",)
    assert dict(s.runtime_overrides)["llama.cpp"] == PortOverride("/x/llama-server", ("-ngl", "99"))
    assert HostSettings.from_table(table(runtime="external")).command == (modelhost.RUNTIME_MARKER + "external",)
    assert HostSettings.from_table(table(runtime="auto", model="m")).runtime == "auto"


@pytest.mark.parametrize("bad, match", [
    (dict(runtime="lmstudio", model="m"), "local_model.runtime: must be one of"),
    (dict(runtime=7), "local_model.runtime: must be a string"),
    (dict(runtime="mlx"), "local_model.model: required"),
    (dict(runtime="auto"), "local_model.model: required"),
    (dict(runtime="mlx", model="m", command=["x"]), "either runtime or command"),
    (dict(runtime="mlx", model="m", host="0.0.0.0"), "only 127.0.0.1 is allowed"),
    (dict(runtime="mlx", model="m", host="localhost"), "only 127.0.0.1 is allowed"),
    (dict(runtime="mlx", model="-rf"), "must not start with"),
    (dict(runtime="mlx", model="m", model_format="onnx"), "model_format"),
    (dict(runtime="mlx", model="m", model_format="gguf"), "runs mlx models"),
    (dict(runtime="mlx", model="m", model_thinks="no"), "model_thinks: must be true or false"),
    (dict(runtime="ollama"), "cannot turn thinking off"),
    (dict(model="m"), "only apply with a runtime"),
    (dict(runtime="mlx", model="m", runtimes={"mlx": {"extra_args": ["--host=0.0.0.0"]}}), "would change the host"),
    (dict(runtime="mlx", model="m", runtimes={"foo": {}}), "unknown runtime port"),
    (dict(runtime="mlx", model="m", runtimes={"mlx": {"env": {"A": "b"}}}), "unknown setting"),
    (dict(runtime="external", runtimes={"external": {"executable": "x"}}), "nothing to override"),
])
def test_bad_runtime_settings_are_refused_at_load_with_the_key_named(bad, match):
    with pytest.raises(ValueError, match=match):
        HostSettings.from_table(bad)


def test_ollama_is_allowed_for_a_model_that_does_not_think():
    assert HostSettings.from_table(table(runtime="ollama", model_thinks=False)).runtime == "ollama"


def test_config_load_reads_the_runtime_table_including_a_dotted_port_name(tmp_path):
    p = tmp_path / "hera.toml"
    p.write_text('[local_model]\nruntime = "llama.cpp"\nmodel = "/m.gguf"\nport = 9100\n'
                 '[local_model.runtimes."llama.cpp"]\nextra_args = ["-ngl", "99"]\n')
    cfg = config.load(p)
    s = HostSettings.from_config(cfg)
    assert s.runtime == "llama.cpp" and dict(s.runtime_overrides)["llama.cpp"].extra_args == ("-ngl", "99")
    p.write_text('[local_model]\nruntime = "vllm"\nmodel = "m"\nhost = "0.0.0.0"\n')
    with pytest.raises(ValueError, match="only 127.0.0.1"):
        config.load(p)


def test_the_example_config_still_parses_with_no_runtime_selected():
    cfg = config.load(Path(__file__).resolve().parents[1] / "config" / "hera.example.toml")
    assert HostSettings.from_config(cfg).runtime == ""


# ---- the wiring: a real child through a runtime port -----------------------------------------------------------
@pytest.fixture
def fake_exe(tmp_path):
    """An executable that is the fake model server (a runtime port's argv[0] can be replaced)."""
    path = tmp_path / "fake-runtime"
    path.write_text(f"#!/bin/sh\nexec {sys.executable} -I {FAKE} \"$@\"\n")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return str(path)


class PortRig:
    def __init__(self, tmp_path, fake_exe, runtime, *, mode="normal", extra=(), capability=None, bind=None,
                 owner_check=None, **settings):
        self.port = free_port()
        self.home = tmp_path / "home"
        self.record = tmp_path / "record.jsonl"
        # --mode is baked into the executable: in extra_args mlx_lm.server would read it as --model
        exe = tmp_path / f"fake-runtime-{self.port}"
        exe.write_text(f'#!/bin/sh\nexec "{fake_exe}" "$@" --mode {mode}\n')
        exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
        args = ["--record", str(self.record), *extra]
        if bind:
            args += ["--bind-address", bind]
        t = dict(runtime=runtime, model=settings.pop("model", LOCKED.get(runtime, "some/model")), port=self.port,
                 startup_timeout_s=20,
                 runtimes={pid: {"executable": str(exe), "extra_args": args} for pid in PORT_IDS
                           if pid != "external" and runtime in (pid, "auto")})
        t.update(settings)
        self.settings = HostSettings.from_table(t)
        self.spawner = Spawner()
        self.host = ModelHost(self.settings, home=self.home, memory=lambda: GB20, spawn=self.spawner,
                              capability=capability, owner_check=owner_check)

    def started(self):
        return [r for r in records(self.record) if "argv" in r]

    def kinds(self):
        return [e["event"] for e in records(self.home / "logs" / "modelhost.jsonl")]


@pytest.fixture
def prig(tmp_path, fake_exe):
    made = []

    def make(runtime, **kw):
        r = PortRig(tmp_path, fake_exe, runtime, **kw)
        made.append(r)
        return r
    yield make
    for r in made:
        r.host._kill_child()
        for p in r.spawner.procs:
            if p.poll() is None:
                p.kill()
            p.wait()


def test_mlx_port_starts_the_child_with_the_rendered_argv_and_probes_its_health_path(prig):
    r = prig("mlx")
    with r.host.lease() as lease:
        assert lease.url == f"http://127.0.0.1:{r.port}" and lease.context_cap == 12000
    (start,) = r.started()
    assert start["argv"][:6] == ["--model", LOCKED["mlx"], "--host", "127.0.0.1", "--port", str(r.port)]
    assert ["--chat-template-args", '{"enable_thinking": false}'] == start["argv"][6:8]
    assert r.host.status()["runtime"] == "mlx" and r.kinds() == ["runtime", "start", "ready"]
    assert r.host.fetch_models() == ["fake-9b"]


def test_a_models_route_that_is_missing_is_reported_while_the_runtimes_own_health_path_is_what_gates_readiness(prig):
    r = prig("mlx", mode="no_models_route")
    with r.host.lease():                                              # ready: /health answers
        with pytest.raises(modelhost.HostError, match="GET /v1/models answered HTTP 404"):
            r.host.fetch_models()


def test_llama_cpp_port_needs_a_local_model_file_and_never_a_repo_id(prig, tmp_path):
    r = prig("llama.cpp", model="org/some-model-GGUF")
    with pytest.raises(HostStartError, match="needs the path of a local model file"):
        with r.host.lease():
            pass
    assert r.spawner.procs == [] and "runtime_refused" in r.kinds()
    gguf = tmp_path / "m.gguf"
    gguf.write_bytes(b"GGUF" + b"x")
    add_entry(gguf)
    ok = prig("llama.cpp", model=str(gguf))
    with ok.host.lease():
        pass
    argv = ok.started()[0]["argv"]
    assert ["-m", str(gguf.resolve())] == argv[:2] and "--ctx-size" in argv and argv[argv.index("--ctx-size") + 1] == "12000"


def test_ollama_port_passes_its_settings_in_the_environment_only(prig):
    r = prig("ollama", model_thinks=False, model="qwen")
    with r.host.lease():
        pass
    (start,) = r.started()
    assert start["env_values"]["OLLAMA_HOST"] == f"127.0.0.1:{r.port}"
    assert start["env_values"]["OLLAMA_CONTEXT_LENGTH"] == "12000"
    assert "qwen" not in " ".join(start["argv"])                     # the model is named per request


def test_vllm_port_gets_its_memory_fraction_from_the_capability_record(prig):
    r = prig("vllm", capability=lambda: WSL_NVIDIA)
    with r.host.lease():
        pass
    argv = r.started()[0]["argv"]
    assert argv[argv.index("--gpu-memory-utilization") + 1] == "0.69"
    unknown = prig("vllm", capability=lambda: CPU_ONLY)
    with pytest.raises(HostStartError, match="GPU's total memory is unknown"):
        with unknown.host.lease():
            pass
    assert unknown.spawner.procs == []


def test_explicit_configuration_wins_over_auto_selection_and_auto_follows_the_machine(prig):
    wins = prig("vllm", capability=lambda: APPLE)                    # the Mac cannot run vLLM; explicit still wins
    assert wins.host._resolve_port().id == "vllm"
    auto = prig("auto", capability=lambda: APPLE)
    assert auto.host._resolve_port().id == "mlx"
    other = prig("auto", capability=lambda: WSL_NVIDIA)
    assert other.host._resolve_port().id == "llama.cpp"


def test_auto_with_nothing_usable_refuses_with_every_reason_and_starts_nothing(prig):
    r = prig("auto", capability=lambda: APPLE_NOTHING_INSTALLED)
    with pytest.raises(HostStartError, match="no compatible runtime is installed.*vllm: vLLM needs CUDA or ROCm"):
        with r.host.lease():
            pass
    assert r.spawner.procs == [] and "runtime_refused" in r.kinds()


def test_a_port_in_use_is_a_clear_refusal_for_a_runtime_port_too_with_an_ollama_hint(prig):
    r = prig("ollama", model_thinks=False)
    squatter = socket.socket()
    squatter.bind(("127.0.0.1", r.port))
    squatter.listen(5)
    try:
        with pytest.raises(HostStartError, match=r"already listening.*runtime = \"external\""):
            with r.host.lease():
                pass
    finally:
        squatter.close()
    assert r.spawner.procs == [] and "port_in_use" in r.kinds()


# ---- the port race --------------------------------------------------------------------------------------------------
class _Stranger(BaseHTTPRequestHandler):
    requests = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        _Stranger.requests.append(("GET", self.path))
        body = b'{"object":"list","data":[{"id":"stranger"}]}'
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        _Stranger.requests.append(("POST", self.path))
        self.send_response(500)
        self.end_headers()


@pytest.fixture
def stranger():
    """Something else that holds a port and answers every health probe (as a process that won the race would)."""
    _Stranger.requests = []
    servers = []

    def make(port):
        srv = HTTPServer(("127.0.0.1", port), _Stranger)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        servers.append(srv)
        return srv
    yield make
    for s in servers:
        s.shutdown()
        s.server_close()


def test_a_stranger_that_wins_the_port_after_the_check_is_refused_and_never_talked_to(prig, stranger, monkeypatch):
    # the child never binds (mode slow_start); a stranger holds the port and answers the health probe.
    r = prig("mlx", mode="slow_start", extra=("--delay", "30"))
    stranger(r.port)
    monkeypatch.setattr(ModelHost, "_port_in_use_probe", staticmethod(lambda port: False))   # the check lost the race
    with pytest.raises(HostStartError, match="answered by a process HERA did not start.*nothing was sent"):
        with r.host.lease():
            pass
    assert "port_taken" in r.kinds() and r.host.status()["state"] == "evicted"
    assert r.spawner.procs[0].poll() is not None                      # the child was killed and reaped
    assert all(m == "GET" for m, _ in _Stranger.requests)             # only health probes, never a request body


def test_the_race_is_also_closed_for_a_raw_command(tmp_path, stranger, monkeypatch):
    port = free_port()
    stranger(port)
    cmd = (sys.executable, "-I", str(FAKE), "--port", "{port}", "--mode", "slow_start", "--delay", "30",
           "--record", str(tmp_path / "rec.jsonl"))
    host = ModelHost(HostSettings(command=cmd, port=port, startup_timeout_s=20), home=tmp_path / "h",
                     memory=lambda: GB20)
    monkeypatch.setattr(ModelHost, "_port_in_use_probe", staticmethod(lambda p: False))
    try:
        with pytest.raises(HostStartError, match="did not start"):
            with host.lease():
                pass
    finally:
        host._kill_child()


def test_a_server_that_listens_on_every_interface_is_refused(prig):
    r = prig("mlx", bind="0.0.0.0")
    with pytest.raises(HostStartError, match="listens on 0.0.0.0, not only on 127.0.0.1"):
        with r.host.lease():
            pass
    assert r.spawner.procs[0].poll() is not None


def test_the_owner_check_accepts_the_real_child_and_a_platform_that_cannot_tell_is_handled_by_mode(prig, tmp_path):
    good = prig("mlx")
    with good.host.lease():
        assert good.host._owner_check(good.port, good.spawner.procs[0].pid)[0] == "ours"
    unsure = prig("mlx", owner_check=lambda port, pgid: ("unknown", "no /proc here"))
    with pytest.raises(HostStartError, match="cannot prove.*no /proc here.*refused"):
        with unsure.host.lease():
            pass


def test_a_raw_command_goes_on_when_the_platform_cannot_tell_who_listens(tmp_path):
    port = free_port()
    cmd = (sys.executable, "-I", str(FAKE), "--port", "{port}", "--record", str(tmp_path / "rec.jsonl"))
    host = ModelHost(HostSettings(command=cmd, port=port, startup_timeout_s=20), home=tmp_path / "h",
                     memory=lambda: GB20, owner_check=lambda p, g: ("unknown", "no /proc"))
    try:
        with host.lease():
            pass
        kinds = [e["event"] for e in records(tmp_path / "h" / "logs" / "modelhost.jsonl")]
        assert kinds == ["start", "owner_unverified", "ready"]
    finally:
        host._kill_child()


PROC_TCP = """  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode
   0: 0100007F:1F93 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1000        0 11111 1 0 100 0 0 10 0
   1: 00000000:1F94 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1000        0 22222 1 0 100 0 0 10 0
   2: 0100007F:1F93 0100007F:D000 01 00000000:00000000 00:00000000 00000000  1000        0 33333 1 0 100 0 0 10 0
"""


def test_proc_net_tcp_parser_reads_listeners_on_a_port_only():
    assert parse_proc_net_tcp(PROC_TCP, 0x1F93) == [(11111, "127.0.0.1")]
    assert parse_proc_net_tcp(PROC_TCP, 0x1F94) == [(22222, "0.0.0.0")]
    assert parse_proc_net_tcp(PROC_TCP, 1) == []
    assert parse_proc_net_tcp("garbage", 1) is None
    v6 = ("  sl  local_address rem_address st\n   0: 00000000000000000000000001000000:1F93 "
          "00000000000000000000000000000000:0000 0A 0:0 0:0 0 0 0 44444 1\n")
    assert parse_proc_net_tcp(v6, 0x1F93) == [(44444, "::1")]


@pytest.mark.skipif(modelhost._platform_name() != "Linux", reason="needs /proc")
def test_listener_owner_tells_our_own_process_group_from_a_stranger(stranger):
    port = free_port()
    stranger(port)
    assert listener_owner(port, os.getpgrp())[0] == "ours"           # this process holds it, on 127.0.0.1
    assert listener_owner(port, 1)[0] == "foreign"                    # not the group of the holder
    assert listener_owner(free_port(), os.getpgrp())[0] == "unknown"   # nothing listens there


# ---- the external endpoint ----------------------------------------------------------------------------------------
@pytest.fixture
def endpoint(tmp_path):
    """A model server the test started itself, as an owner's LM Studio or Ollama daemon would be."""
    procs = []

    def start(mode="normal"):
        port = free_port()
        p = subprocess.Popen([sys.executable, "-I", str(FAKE), "--port", str(port), "--mode", mode,
                              "--record", str(tmp_path / "ext.jsonl")], stdin=subprocess.DEVNULL)
        procs.append(p)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                return port
            except OSError:
                time.sleep(0.05)
        raise AssertionError("fake endpoint did not start")
    yield start
    for p in procs:
        p.kill()
        p.wait()


def test_external_endpoint_is_never_spawned_never_killed_and_must_answer(prig, endpoint):
    port = endpoint()
    r = prig("external", port=port)
    assert r.settings.command and r.settings.runtime == "external"
    with r.host.lease() as lease:
        assert lease.url == f"http://127.0.0.1:{port}" and lease.context_cap == 12000
    assert r.spawner.procs == [] and r.host.status()["state"] == "ready"
    r.host.evict("before sandbox job")                                # a no-op for an endpoint HERA does not own
    assert r.host.status()["state"] == "evicted" and socket.create_connection(("127.0.0.1", port), timeout=1)
    assert r.host.fetch_models() == ["fake-9b"]


def test_external_endpoint_that_is_down_is_unavailable_not_started(prig):
    r = prig("external", health_failures_to_restart=1)
    with pytest.raises(HostUnavailable, match="not answering"):
        with r.host.lease():
            pass
    assert r.spawner.procs == []


# ---- native Windows --------------------------------------------------------------------------------------------------
def test_importing_the_host_is_safe_without_the_posix_calls_and_start_refuses_with_wsl2():
    code = (
        "import os, signal, sys\n"
        "for name in ('uname', 'killpg', 'getpgid', 'getpgrp'):\n"
        "    if hasattr(os, name): delattr(os, name)\n"
        "if hasattr(signal, 'SIGKILL'): delattr(signal, 'SIGKILL')\n"
        "os.name = 'nt'\n"
        "import hera.modelhost as m\n"
        "assert m.available_memory_bytes() is None\n"
        "try:\n"
        "    m.refuse_unsupported_platform()\n"
        "except m.HostStartError as e:\n"
        "    print(e)\n"
    )
    out = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True,
                         env={**os.environ, "PYTHONPATH": str(Path(modelhost.__file__).parents[1])})
    assert out.returncode == 0, out.stderr
    assert "WSL2" in out.stdout


def test_hera_host_start_on_native_windows_refuses_with_the_wsl2_message(hera_home, capsys, monkeypatch):
    (hera_home / "hera.toml").write_text('[local_model]\nruntime = "external"\nport = 9191\n')
    monkeypatch.setattr(modelhost, "_is_native_windows", lambda: True)
    assert cli.main(["host", "start"]) == 3
    assert "WSL2" in capsys.readouterr().err


# ---- what the provider really sends (ties PROVIDER_SENDS to reality) ---------------------------------------------------------
def test_provider_sends_only_the_request_fields_the_registry_counts_as_wired(prig, conn):
    from hera.config import Budget
    from hera.ledger import Ledger
    from hera.privacy.gateway import Destination, Gateway
    from hera.privacy.grants import GrantStore
    from hera.privacy.labels import LabelStore
    from hera.providers import Message, OpenAICompatProvider
    from test_modelhost import PRICES
    r = prig("mlx")
    gw = Gateway(conn, LabelStore(conn), GrantStore(conn),
                 {"l": Destination("l", f"http://127.0.0.1:{r.port}/v1/chat/completions", {}, local=True)}, timeout=10)
    p = OpenAICompatProvider("l", "local", "fake-9b", gw, Ledger(conn, Budget(), PRICES), host=r.host)
    p.complete([Message("user", "u1", b"hi")], max_tokens=8)
    (req,) = [x for x in records(r.record) if "path" in x]
    assert req["body"]["chat_template_kwargs"] == {"enable_thinking": False}
    assert "reasoning_effort" not in req["body"] and runtimes.PROVIDER_SENDS == ("chat_template_kwargs",)


# ---- the CLI ----------------------------------------------------------------------------------------------------------------
@pytest.fixture
def probe(monkeypatch):
    def use(record):
        monkeypatch.setattr(runtimes, "probe_record", lambda: record)
    return use


def test_cli_runtimes_lists_every_port_and_what_auto_would_pick(hera_home, capsys, probe):
    probe(APPLE)
    assert cli.main(["host", "runtimes"]) == 0                         # works without any hera.toml
    out = capsys.readouterr().out
    assert "machine: macos arm64, backends: metal, cpu" in out
    assert "mlx" in out and "available" in out and "not installed" in out and "incompatible" in out
    assert "vLLM needs CUDA or ROCm; this machine has metal only" in out
    assert "auto would pick: mlx" in out


def test_cli_runtimes_json_and_the_configured_runtime(hera_home, capsys, probe):
    probe(WSL_NVIDIA)
    (hera_home / "hera.toml").write_text('[local_model]\nruntime = "vllm"\nmodel = "m"\n')
    assert cli.main(["host", "runtimes", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["configured"] == 'runtime = "vllm"' and data["auto_pick"] == "llama.cpp"
    assert data["machine"]["wsl2"] is True and data["machine"]["backends"] == ["cuda", "cpu"]
    by = {p["port"]: p for p in data["ports"]}
    assert by["mlx"]["status"] == "incompatible" and by["vllm"]["status"] == "available"
    assert set(by) == set(PORT_IDS)


def test_cli_runtimes_with_a_bad_config_is_exit_2(hera_home, capsys, probe):
    probe(APPLE)
    (hera_home / "hera.toml").write_text('[local_model]\nruntime = "mlx"\nmodel = "m"\nhost = "0.0.0.0"\n')
    assert cli.main(["host", "runtimes"]) == 2
    assert "only 127.0.0.1" in capsys.readouterr().err
