"""Runtime ports: a data-driven registry of the inference runtimes the local model host can supervise.

A port is a frozen record that says, for ONE runtime, how to launch it, how to know it is ready, how
the OpenAI-compatible endpoint looks, how "thinking" is turned off, how (and whether) a memory limit
is enforced, whether it binds 127.0.0.1 by default and what forces it, and what is known to be odd.
Nothing here starts a process or opens a socket: `modelhost.py` does that from a port; the capability
probe (`capability.py`, reused, not duplicated) says what the machine has.

HONESTY RULE. Every flag, endpoint and default below was read from the runtime's own documentation
or source on the date and URL recorded in `RuntimePort.sources`. Whatever could not be confirmed is
named in `RuntimePort.unverified` (and carries the value `UNVERIFIED` where the field is a flag). No
port has been run against its real runtime by this change: the first real runs are on the owner's
machines (docs/MODELHOST.md, "Runtime ports"). `hera host check` is the proof, per machine.

The tools change often; the table is data so a correction is a one-line change plus a new date.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from typing import Mapping, Sequence

from .capability import BACKEND_ORDER, CapabilityRecord, LocalCapabilityProvider
from .modelhost import LOOPBACK
from . import modelpolicy

UNVERIFIED = "unverified"
CHECKED = "2026-11-18"                       # the date every source below was read

# The request fields HERA's local provider (providers/openai_compat.py) really sends on every call to
# a supervised host. A request-level thinking switch only counts as "wired" when it uses one of these:
# tests/test_runtimes.py proves this constant against the request the fake server receives.
PROVIDER_SENDS = ("chat_template_kwargs",)

AUTO = "auto"
EXTERNAL = "external"
FORMATS = ("auto", "mlx", "gguf", "hf", "ollama")

# extra_args may never move the listener or the endpoint: the host, the port and a unix socket are
# HERA's to choose (loopback only, the configured port).
_FORBIDDEN_EXTRA = re.compile(r"^(--host|--port|--uds|-H|--listen|--bind)(=|$)")
_HOST_FLAGS = ("--host", "--port", "--uds")         # an argparse runtime also takes any prefix ("--po")


@dataclass(frozen=True)
class Source:
    url: str
    checked: str = CHECKED


@dataclass(frozen=True)
class ThinkingOff:
    """How a runtime is told not to think.

    mode: "chat_template_kwarg" | "request_field" | "launch_flag" | "unsupported".
    request_fields: JSON fields merged into each request (what the mechanism is, whatever sends it).
    launch_args / env: applied by the supervisor at launch (so they hold for every client).
    The port can really turn thinking off when launch_args/env are set, or when the request fields are
    all among PROVIDER_SENDS (HERA's provider sends them)."""
    mode: str
    request_fields: tuple = ()               # ((field, value), ...)
    launch_args: tuple = ()
    env: tuple = ()
    note: str = ""

    def request_dict(self) -> dict:
        return {k: json.loads(json.dumps(v)) for k, v in self.request_fields}

    def effective(self) -> tuple[bool, str]:
        """(can HERA really get thinking off with this port, why not)."""
        if self.mode == "unsupported":
            return False, self.note or "the runtime has no way to turn thinking off"
        if self.launch_args or self.env:
            return True, ""
        fields = [k for k, _ in self.request_fields]
        if fields and all(k in PROVIDER_SENDS for k in fields):
            return True, ""
        return False, (f"its only switch is the request field {', '.join(fields) or '(none)'}, which HERA's "
                       "local provider does not send")


@dataclass(frozen=True)
class MemoryLimit:
    """mode: "flag" | "env" | "not_enforceable". Placeholders: {memory_gb}, {memory_fraction}."""
    mode: str
    args: tuple = ()
    env: tuple = ()
    note: str = ""


@dataclass(frozen=True)
class RuntimePort:
    id: str
    display_name: str
    detect: tuple                            # capability.Runtime.name values that mean "installed"
    os: tuple                                # capability os names (WSL2 reports linux)
    backends: tuple                          # any one of these capability backends is needed
    arch: tuple                              # empty = any
    model_formats: tuple                     # empty = any
    supervision: str                         # "child": HERA spawns it; "external": HERA never does
    argv: tuple                              # template: {model} {host} {port} {context}
    env: tuple                               # ((NAME, template), ...) added to the child's environment
    context_control: str                     # "flag" | "env" | "none"
    memory: MemoryLimit
    thinking: ThinkingOff
    ready_path: str                          # what the supervisor polls
    models_path: str
    base_path: str
    loopback_default: object                 # True | False | UNVERIFIED
    host_control: str                        # how loopback is forced ("--host {host}", "env OLLAMA_HOST", ...)
    quirks: tuple
    sources: tuple
    unverified: tuple                        # ((field, why), ...)
    model_is_local_file: bool = False        # {model} must be an existing local file (never downloaded)

    @property
    def supervised(self) -> bool:
        return self.supervision == "child"

    @property
    def needs_model_argument(self) -> bool:
        return any("{model}" in a for a in self.argv)

    def unverified_fields(self) -> tuple:
        return tuple(f for f, _ in self.unverified)


def _s(url: str) -> Source:
    return Source(url)


MLX = RuntimePort(
    id="mlx", display_name="MLX (mlx_lm.server)", detect=("mlx_lm",), os=("macos",), backends=("metal",),
    arch=("arm64",), model_formats=("mlx",), supervision="child",
    argv=("mlx_lm.server", "--model", "{model}", "--host", "{host}", "--port", "{port}"), env=(),
    context_control="none",
    memory=MemoryLimit("not_enforceable", note="no memory flag; the server sets MLX's recommended wired "
                       "limit itself (maybe_set_recommended_wired_limit). HERA's context cap and the "
                       "supervisor's own limit are the only guard."),
    thinking=ThinkingOff(
        "chat_template_kwarg", request_fields=(("chat_template_kwargs", {"enable_thinking": False}),),
        launch_args=("--chat-template-args", '{"enable_thinking": false}'),
        note="request body chat_template_kwargs is merged over the --chat-template-args default"),
    ready_path="/health", models_path="/v1/models", base_path="/v1", loopback_default=True,
    host_control="--host {host} (server default is 127.0.0.1)",
    quirks=("the model is loaded from --model at start (mlx_lm also takes a repo id; HERA passes only a "
            "checked local path, SEC.3)",
            "no context-length flag: HERA's cap is enforced on the request side only",
            "tool_choice is not handled by the server; tool calls come back as tool_calls",
            "reasoning, when produced, is returned in message.reasoning",
            "GET /v1/models lists cached local models, not necessarily the one loaded",
            "capability.py counts MLX as installed when the mlx_lm.server executable is on PATH (found with "
            "which, never run) or the mlx_lm module is importable in HERA's own Python; the supervisor launches "
            "mlx_lm.server from PATH"),
    sources=(_s("https://github.com/ml-explore/mlx-lm/blob/main/mlx_lm/server.py"),
             _s("https://github.com/ml-explore/mlx-lm/blob/main/mlx_lm/SERVER.md"),
             _s("https://pypi.org/project/mlx-lm/ (0.32.2 was current)")),
    unverified=(("os", "mlx has Linux builds; not covered by this registry, macOS arm64 only here"),
                ("model_formats", "mlx_lm may also load plain Hugging Face repos; only MLX models were assumed")))

LLAMA_CPP = RuntimePort(
    id="llama.cpp", display_name="llama.cpp (llama-server)", detect=("llama.cpp",), os=("macos", "linux"),
    backends=BACKEND_ORDER, arch=(), model_formats=("gguf",), supervision="child",
    argv=("llama-server", "-m", "{model}", "--host", "{host}", "--port", "{port}", "--ctx-size", "{context}",
          "--parallel", "1", "--jinja"),
    env=(), context_control="flag",
    memory=MemoryLimit("not_enforceable", note="no byte limit; --fit (default on) fits unset arguments to "
                       "device memory and --ctx-size bounds the KV cache. HERA passes the context cap."),
    thinking=ThinkingOff(
        "chat_template_kwarg", request_fields=(("chat_template_kwargs", {"enable_thinking": False}),),
        note="a launch flag exists in the current README (--reasoning off, and --reasoning-budget 0) but "
             "is not used: an older build would refuse to start on it"),
    ready_path="/health", models_path="/v1/models", base_path="/v1", loopback_default=True,
    host_control="--host {host} (documented default 127.0.0.1)",
    quirks=("/health answers 503 'Loading model' until the model is loaded; /v1/models can answer earlier, "
            "so /health is the readiness probe",
            "-m takes a local GGUF path: HERA never uses -hf (the child would download from the network)",
            "--parallel 1 so the whole --ctx-size belongs to the single slot",
            "tool calls need --jinja (passed) and a template that supports tools",
            "reasoning, when produced, is message.reasoning_content",
            "the README read says --port defaults to 9931; older builds used 8080; HERA always passes --port",
            "the model id in /v1/models is the model path unless --alias is given (HERA does not pass one)"),
    sources=(_s("https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md"),
             _s("https://github.com/ggml-org/llama.cpp/blob/master/docs/build.md")),
    unverified=(("backends", "which GPU backend a given llama-server build has cannot be seen from outside; "
                 "the probe only sees the executable"),
                ("flags_vs_installed_build", "read from master; the installed build may be older or newer")),
    model_is_local_file=True)

OLLAMA = RuntimePort(
    id="ollama", display_name="Ollama (dedicated `ollama serve`)", detect=("ollama",), os=("macos", "linux"),
    backends=BACKEND_ORDER, arch=(), model_formats=("ollama",), supervision="child",
    argv=("ollama", "serve"),
    env=(("OLLAMA_HOST", "{host}:{port}"), ("OLLAMA_CONTEXT_LENGTH", "{context}"),
         ("OLLAMA_NUM_PARALLEL", "1"), ("OLLAMA_MAX_LOADED_MODELS", "1")),
    context_control="env",
    memory=MemoryLimit("not_enforceable", note="no memory limit setting; OLLAMA_MAX_LOADED_MODELS and "
                       "OLLAMA_NUM_PARALLEL only bound how much is loaded. HERA's context cap and the "
                       "supervisor's own limit are the only guard."),
    thinking=ThinkingOff(
        "request_field", request_fields=(("reasoning_effort", "none"),),
        note="documented switch for /v1/chat/completions is reasoning_effort=none (the native API uses "
             "think=false); models that cannot disable thinking use their lowest level instead"),
    ready_path="/v1/models", models_path="/v1/models", base_path="/v1", loopback_default=True,
    host_control="env OLLAMA_HOST={host}:{port}",
    quirks=("a dedicated child on HERA's own port, not the desktop daemon on 11434: an Ollama already "
            "running (app, systemd) is reached with runtime = \"external\" and is never supervised",
            "the model is named in each request and must already be pulled: HERA never pulls",
            "the server answers before any model is loaded; the model loads on the first request",
            "the OpenAI-compatible API cannot set the context size; OLLAMA_CONTEXT_LENGTH does",
            "the child's environment is scrubbed: OLLAMA_MODELS and GPU selection variables are not passed",
            "tool_choice is not supported by /v1/chat/completions",
            "HERA's local provider sends chat_template_kwargs, not reasoning_effort, so thinking cannot "
            "be turned off through it yet: this port is refused for models that think by default "
            "(model_thinks = false allows it)"),
    sources=(_s("https://github.com/ollama/ollama/blob/main/docs/faq.mdx"),
             _s("https://github.com/ollama/ollama/blob/main/docs/context-length.mdx"),
             _s("https://github.com/ollama/ollama/blob/main/docs/api/openai-compatibility.mdx"),
             _s("https://github.com/ollama/ollama/blob/main/docs/capabilities/thinking.mdx"),
             _s("https://github.com/ollama/ollama/blob/main/docs/gpu.mdx")),
    unverified=(("ready_path", "a root health endpoint was not found in the docs read; /v1/models is "
                 "documented and used instead"),
                ("dedicated_instance", "a second `ollama serve` on another port via OLLAMA_HOST is implied by "
                 "the FAQ, not stated as a supported setup"),
                ("platforms", "Windows exists for Ollama; HERA's host refuses native Windows anyway")))

VLLM = RuntimePort(
    id="vllm", display_name="vLLM (vllm serve)", detect=("vllm",), os=("linux",), backends=("cuda", "rocm"),
    arch=(), model_formats=("hf",), supervision="child",
    argv=("vllm", "serve", "{model}", "--host", "{host}", "--port", "{port}", "--max-model-len", "{context}"),
    env=(), context_control="flag",
    memory=MemoryLimit("flag", args=("--gpu-memory-utilization", "{memory_fraction}"),
                       note="a fraction of GPU memory for this instance, HERA's memory limit divided by the "
                       "GPU's total memory (capped at 0.95); refused if the GPU's memory is unknown"),
    thinking=ThinkingOff(
        "chat_template_kwarg", request_fields=(("chat_template_kwargs", {"enable_thinking": False}),),
        launch_args=("--default-chat-template-kwargs", '{"enable_thinking": false}'),
        note="documented for Qwen3-style templates; a template without enable_thinking ignores it "
             "(the conformance check catches that)"),
    ready_path="/health", models_path="/v1/models", base_path="/v1", loopback_default=UNVERIFIED,
    host_control="--host {host}",
    quirks=("the --host default is None in the source read; whether that binds every interface was not "
            "confirmed, so HERA always passes --host 127.0.0.1 and verifies the listener",
            "vLLM does not support native Windows; under WSL2 it is Linux",
            "tool calls need --enable-auto-tool-choice and a model-specific --tool-call-parser "
            "(runtimes.vllm.extra_args)",
            "--reasoning-parser extracts reasoning into message.reasoning (older: reasoning_content)",
            "request-level chat_template_kwargs override the --default-chat-template-kwargs default",
            "/health answers 200 when the engine is alive"),
    sources=(_s("https://github.com/vllm-project/vllm/blob/main/vllm/entrypoints/common/cli_args.py"),
             _s("https://github.com/vllm-project/vllm/blob/main/vllm/config/cache.py"),
             _s("https://github.com/vllm-project/vllm/blob/main/vllm/config/model.py"),
             _s("https://github.com/vllm-project/vllm/blob/main/vllm/entrypoints/serve/instrumentator/health.py"),
             _s("https://github.com/vllm-project/vllm/blob/main/docs/features/reasoning_outputs.md"),
             _s("https://github.com/vllm-project/vllm/blob/main/docs/features/tool_calling.md"),
             _s("https://github.com/vllm-project/vllm/blob/main/docs/getting_started/installation/gpu.md"),
             _s("https://pypi.org/project/vllm/ (0.34.0 was current); docs.vllm.ai was not reachable")),
    unverified=(("loopback_default", "host default is None in the source; effect not confirmed"),
                ("startup_time", "not measured; set startup_timeout_s generously"),
                ("backends", "Intel XPU and Apple (vllm-metal) exist upstream; only CUDA and ROCm are used here")))

EXTERNAL_PORT = RuntimePort(
    id=EXTERNAL, display_name="External endpoint (LM Studio, a running Ollama, any OpenAI-compatible server)",
    detect=(), os=("macos", "linux"), backends=BACKEND_ORDER, arch=(), model_formats=(), supervision="external",
    argv=(), env=(), context_control="none",
    memory=MemoryLimit("not_enforceable", note="HERA does not run it; only HERA's context cap applies"),
    thinking=ThinkingOff(
        "chat_template_kwarg", request_fields=(("chat_template_kwargs", {"enable_thinking": False}),),
        note="whether the server honours it depends on the server; `hera host check` proves it"),
    ready_path="/v1/models", models_path="/v1/models", base_path="/v1", loopback_default=UNVERIFIED,
    host_control="none: HERA only ever connects to 127.0.0.1:<port>",
    quirks=("HERA does not start, stop or evict it, and cannot tell what process listens on the port: "
            "the owner vouches for it (repository text sent to it skips the privacy gate, as for any "
            "local destination)",
            "memory is not freed before a sandbox job: eviction is a no-op"),
    sources=(_s("https://github.com/ollama/ollama/blob/main/docs/api/openai-compatibility.mdx"),),
    unverified=(("thinking", "depends on the server behind the port"),
                ("loopback_default", "not launched by HERA; the port must be a 127.0.0.1 listener the owner "
                 "started")))

PORTS: tuple = (MLX, LLAMA_CPP, OLLAMA, VLLM, EXTERNAL_PORT)
PORT_IDS = tuple(p.id for p in PORTS)
BY_ID = {p.id: p for p in PORTS}
CHOICES = PORT_IDS + (AUTO,)

# Auto-selection preference by the machine's best accelerator. A judgement, not a measurement: the
# simplest runtime that fits a single-user quantised model first. Edit it with evidence.
PREFERENCE = {"metal": ("mlx", "llama.cpp", "ollama"),
              "cuda": ("llama.cpp", "vllm", "ollama"),
              "rocm": ("llama.cpp", "vllm", "ollama"),
              "vulkan": ("llama.cpp", "ollama"),
              "cpu": ("llama.cpp", "ollama")}


# ---- the model and the verdicts ----------------------------------------------------------------------
@dataclass(frozen=True)
class ModelSpec:
    name: str = ""
    format: str = "auto"                     # one of FORMATS
    thinks_by_default: bool = True           # unknown models are assumed to think


@dataclass(frozen=True)
class PortVerdict:
    port_id: str
    status: str                              # "available" | "not_installed" | "incompatible"
    reason: str
    rank: int = 0                            # 1.. among compatible ports, 0 = incompatible

    def to_dict(self) -> dict:
        return {"port": self.port_id, "status": self.status, "reason": self.reason, "rank": self.rank}


@dataclass(frozen=True)
class Selection:
    ranked: tuple                            # PortVerdicts: compatible by preference, then incompatible
    pick: str | None                         # what "auto" would run (never "external")
    why: str

    def verdict(self, port_id: str) -> PortVerdict:
        return next(v for v in self.ranked if v.port_id == port_id)


def _backends(rec: CapabilityRecord) -> list[str]:
    return [b.name for b in rec.backends]


def _installed(port: RuntimePort, rec: CapabilityRecord) -> tuple[bool | None, str]:
    if rec.runtimes is None:
        return None, "could not tell whether it is installed (the runtime probe failed)"
    # llama-cli is recorded as llama.cpp too, but it cannot serve: it alone is not "installed"
    found = [r for r in rec.runtimes if r.name in port.detect and r.via != "llama-cli"]
    if found:
        found = sorted(found, key=lambda r: r.via != port.argv[0])   # name the program the supervisor launches
        r = found[0]
        return True, f"installed ({r.via} {r.version or 'version unknown'})"
    return False, "not installed on this machine"


def thinking_problem(port: RuntimePort, model: ModelSpec) -> str:
    """"" when thinking can be off for this model on this port, else why the port must be refused."""
    if not model.thinks_by_default:
        return ""
    ok, why = port.thinking.effective()
    return "" if ok else (f"{port.display_name.split(' (')[0]} cannot turn thinking off ({why}) and the "
                          "model thinks by default; HERA requires thinking off")


def incompatibility(port: RuntimePort, rec: CapabilityRecord, model: ModelSpec) -> str:
    """The one-line reason this port cannot run here, or "". Unknown facts count against the port
    (default-deny)."""
    name = port.display_name.split(" (")[0]
    if not rec.os:
        return "the operating system is unknown (the probe failed)"
    if rec.os == "windows":
        return "native Windows is not supported; run HERA under WSL2"
    have = _backends(rec)
    shown = [b for b in have if b != "cpu"] or ["cpu"]
    if not any(b in port.backends for b in have):
        need = " or ".join({"cuda": "CUDA", "rocm": "ROCm", "metal": "Metal"}.get(b, b) for b in port.backends)
        return (f"{name} needs {need}; this machine has {', '.join(shown)} only")
    if rec.os not in port.os:
        need = " or ".join({"macos": "macOS", "linux": "Linux"}.get(o, o) for o in port.os)
        return f"{name} needs {need}; this machine is {rec.os}"
    if port.arch and (rec.arch or "") not in port.arch:
        return f"{name} needs {'/'.join(port.arch)}; this machine is {rec.arch or 'of unknown architecture'}"
    if model.format != "auto" and port.model_formats and model.format not in port.model_formats:
        return (f"{name} runs {'/'.join(port.model_formats)} models; the configured model format is "
                f"{model.format}")
    return thinking_problem(port, model)


def select_ports(rec: CapabilityRecord, model: ModelSpec = ModelSpec()) -> Selection:
    """Every port with a verdict, deterministically: compatible and installed first, then compatible
    but not installed (both in PREFERENCE order for the machine's best accelerator), then the
    incompatible ones in registry order, each with a one-line reason. Pure: same record and model,
    same answer. `pick` is what runtime = "auto" runs: the first installed compatible port; the
    external port is never auto-picked (it needs an endpoint somebody started)."""
    have = _backends(rec)
    primary = next((b for b in BACKEND_ORDER if b in have), "cpu")
    pref = list(PREFERENCE.get(primary, PREFERENCE["cpu"]))
    order = pref + [p.id for p in PORTS if p.id not in pref and p.id != EXTERNAL] + [EXTERNAL]
    compatible: list[tuple[PortVerdict, bool]] = []
    incompatible: list[PortVerdict] = []
    for pid in order:
        port = BY_ID[pid]
        bad = incompatibility(port, rec, model)
        if bad:
            incompatible.append(PortVerdict(pid, "incompatible", bad))
        elif port.supervision == "external":
            compatible.append((PortVerdict(pid, "available",
                                           "an endpoint you started on 127.0.0.1 (not probed here)"), False))
        else:
            ok, why = _installed(port, rec)
            compatible.append((PortVerdict(pid, "available" if ok else "not_installed", why), bool(ok)))
    installed_first = [v for v, ok in compatible if ok and v.port_id != EXTERNAL]
    rest = [v for v, ok in compatible if not (ok and v.port_id != EXTERNAL)]
    ordered = installed_first + rest
    ranked = tuple(PortVerdict(v.port_id, v.status, v.reason, i + 1) for i, v in enumerate(ordered)) + \
        tuple(incompatible)
    pick = next((v.port_id for v in ranked if v.status == "available" and v.port_id != EXTERNAL), None)
    if pick:
        why = f"{BY_ID[pick].display_name} is the best installed compatible runtime"
    else:
        not_inst = [v.port_id for v in ranked if v.status == "not_installed"]
        why = ("no compatible runtime is installed" + (f"; compatible but not installed: {', '.join(not_inst)}"
                                                       if not_inst else "; none is compatible with this machine"))
    return Selection(ranked, pick, why)


# ---- configuration -------------------------------------------------------------------------------------
@dataclass(frozen=True)
class PortOverride:
    executable: str = ""
    extra_args: tuple = ()


def validate_extra_args(where: str, extra, port_id: str | None = None) -> tuple:
    """Extra arguments for one port (`port_id`; None: the strictest rule, for any port). Refused: anything
    that moves the host, port or socket, sets trust_remote_code, or chooses what the runtime loads (a
    model, adapter, LoRA, draft model, projector, tokenizer, repo, URL or plugin: SEC.3, modelpolicy.py),
    in every spelling, and for the argparse runtimes (MLX, vLLM) every abbreviation too. Called at
    config load and again by render_launch."""
    if not isinstance(extra, (list, tuple)) or not all(isinstance(a, str) and a and "\0" not in a for a in extra):
        raise ValueError(f"{where}: must be a list of non-empty strings")
    argparse_port = port_id is None or port_id in modelpolicy.ARGPARSE_RUNTIMES
    for a in extra:
        name = a.split("=", 1)[0].lower().replace("_", "-")
        abbreviated = (argparse_port and name.startswith("--") and len(name) > 2
                       and any(f.startswith(name) for f in _HOST_FLAGS))
        if _FORBIDDEN_EXTRA.match(a) or abbreviated:
            raise ValueError(f"{where}: {a!r} would change the host or port; HERA chooses them "
                             f"(127.0.0.1 and [local_model].port)")
    try:
        modelpolicy.check_extra_args(extra, runtime=port_id)
    except modelpolicy.ModelRefused as e:
        raise ValueError(f"{where}: {e}") from None
    return tuple(extra)


def parse_overrides(table) -> tuple:
    """`[local_model.runtimes."<port id>"]` tables -> ((id, PortOverride), ...). Unknown ports and keys are errors."""
    if table is None:
        return ()
    if not isinstance(table, Mapping):
        raise ValueError("local_model.runtimes: must be a table of per-port tables")
    out = []
    for pid in sorted(table):
        sub = table[pid]
        if pid not in BY_ID:
            raise ValueError(f"local_model.runtimes.{pid}: unknown runtime port (one of: {', '.join(PORT_IDS)})")
        if not isinstance(sub, Mapping):
            raise ValueError(f"local_model.runtimes.{pid}: must be a table")
        bad = set(sub) - {"executable", "extra_args"}
        if bad:
            raise ValueError(f"local_model.runtimes.{pid}: unknown setting(s): {', '.join(sorted(map(str, bad)))}")
        exe = sub.get("executable", "")
        if not isinstance(exe, str) or "\0" in exe:
            raise ValueError(f"local_model.runtimes.{pid}.executable: must be a string")
        if pid == EXTERNAL and (exe or sub.get("extra_args")):
            raise ValueError("local_model.runtimes.external: HERA does not launch it; nothing to override")
        extra = validate_extra_args(f"local_model.runtimes.{pid}.extra_args", sub.get("extra_args", ()), pid)
        out.append((pid, PortOverride(exe, extra)))
    return tuple(out)


def validate_runtime_choice(runtime: str, model: ModelSpec, host: str) -> None:
    """Load-time checks of the new `[local_model]` keys; ValueError names the key."""
    if runtime not in CHOICES:
        raise ValueError(f"local_model.runtime: must be one of {', '.join(CHOICES)}, got {runtime!r}")
    if host != LOOPBACK:
        raise ValueError(f"local_model.host: only {LOOPBACK} is allowed, got {host!r}")
    if model.format not in FORMATS:
        raise ValueError(f"local_model.model_format: must be one of {', '.join(FORMATS)}, got {model.format!r}")
    if runtime == AUTO:
        if not model.name:
            raise ValueError("local_model.model: required when runtime = \"auto\"")
        return
    port = BY_ID[runtime]
    if port.needs_model_argument and not model.name:
        raise ValueError(f"local_model.model: required for runtime = \"{runtime}\"")
    bad = thinking_problem(port, model)
    if bad:
        raise ValueError(f"local_model.runtime: {bad}")
    if model.format != "auto" and port.model_formats and model.format not in port.model_formats:
        raise ValueError(f"local_model.model_format: {runtime} runs {'/'.join(port.model_formats)} models, "
                         f"not {model.format}")


# ---- launching ---------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Launch:
    argv: tuple
    env: tuple                               # ((NAME, value), ...) on top of the scrubbed environment
    model_digests: tuple = ()                # the models.lock digests of what the child will load (SEC.3)


_PLACEHOLDER = re.compile(r"\{[a-z_]+\}")


def memory_fraction(limit_gb: float, vram_total_gb: float | None) -> float | None:
    """The memory limit (decimal GB) as a fraction of the GPU's total (GiB, as capability.py reports it),
    rounded down to two decimals and capped at 0.95; None when the GPU's memory is unknown."""
    if not isinstance(vram_total_gb, (int, float)) or vram_total_gb <= 0:
        return None
    frac = (limit_gb * 1e9) / (vram_total_gb * 1024 ** 3)
    return max(0.01, min(0.95, int(frac * 100) / 100))


def gpu_memory_gb(rec: CapabilityRecord | None) -> float | None:
    """Total memory in GiB of the largest CUDA or ROCm GPU in the record, or None."""
    if rec is None or not rec.gpus:
        return None
    sizes = [g.vram_total_gb for g in rec.gpus if g.api in ("cuda", "rocm") and g.vram_total_gb]
    return max(sizes) if sizes else None


def render_launch(port: RuntimePort, *, model: str, port_no: int, context: int, memory_gb: float,
                  vram_gb: float | None, enable_thinking: bool = False,
                  override: PortOverride = PortOverride(), host: str = LOOPBACK) -> Launch:
    """The exact argv and extra environment for one start. Plain placeholder replacement. Refuses a
    non-loopback host, a port that cannot be launched, and any placeholder left unfilled.

    SEC.3 loader policy, here so that no launch can skip it (modelhost.py starts a runtime only from
    what this returns; a raw `command` is checked by modelpolicy.check_command instead):
    - the extra arguments are checked again (`validate_extra_args`): none may choose what is loaded;
    - a port that loads {model} gets the resolved real path of a local file or folder whose every weight
      file is a GGUF or safetensors file with its SHA-256 in <HERA_HOME>/models.lock, checked before the
      runtime reads a byte (`modelpolicy.check_model`); never the configured string, a repo id, a URL or a
      relative path;
    - the final argv and environment may never set trust_remote_code, and (MLX, llama.cpp, vLLM) holds no
      stray plain argument the runtime could take as its model (`modelpolicy.check_rendered`).
    Ollama names its model per request from its own store: it is not covered (docs/MODELHOST.md)."""
    if host != LOOPBACK:
        raise ValueError(f"the model host only ever binds {LOOPBACK}, got {host!r}")
    if not port.supervised:
        raise ValueError(f"{port.id} is not launched by HERA")
    extra = validate_extra_args(f"runtimes.{port.id}.extra_args", override.extra_args, port.id)
    values = {"{model}": model, "{host}": host, "{port}": str(int(port_no)), "{context}": str(int(context)),
              "{memory_gb}": f"{memory_gb:g}"}
    if "{memory_fraction}" in "".join(port.memory.args + tuple(v for _, v in port.memory.env)):
        frac = memory_fraction(memory_gb, vram_gb)
        if frac is None:
            raise ValueError("cannot set the runtime's memory limit: the GPU's total memory is unknown "
                             "(run `python -m hera.capability`)")
        values["{memory_fraction}"] = f"{frac:g}"
    digests: tuple = ()
    if port.needs_model_argument:
        checked, digests = modelpolicy.check_model(model, file_only=port.model_is_local_file)
        values["{model}"] = str(checked)

    def replacement(m: re.Match) -> str:
        if m.group(0) not in values:
            raise ValueError(f"unfilled placeholder in the {port.id} launch template: {m.string!r}")
        return values[m.group(0)]

    def fill(text: str) -> str:
        # one pass over the template: a substituted value (the checked model path) is never rewritten
        return _PLACEHOLDER.sub(replacement, text)
    argv = [fill(a) for a in port.argv]
    if override.executable:
        argv[0] = os.path.expanduser(override.executable)      # as doctor._exe_found reads it
    env = [(k, fill(v)) for k, v in port.env]
    if port.memory.mode == "flag":
        argv += [fill(a) for a in port.memory.args]
    elif port.memory.mode == "env":
        env += [(k, fill(v)) for k, v in port.memory.env]
    if not enable_thinking:
        argv += list(port.thinking.launch_args)
        env += list(port.thinking.env)
    # text fill() did not produce; a filled template may hold braces that came from a value (a path)
    unfilled = [override.executable, *port.thinking.launch_args, *(v for _, v in port.thinking.env)]
    left = [t for t in unfilled if _PLACEHOLDER.search(t)]
    if left:
        raise ValueError(f"unfilled placeholder in the {port.id} launch template: {left[0]!r}")
    argv += list(extra)
    modelpolicy.check_no_remote_code(argv, env)
    if port.id in ("mlx", "llama.cpp", "vllm"):          # no plain argument the runtime could take as a model
        modelpolicy.check_rendered(argv, runtime=port.id)
    return Launch(tuple(argv), tuple(env), digests)


def probe_record() -> CapabilityRecord:
    """The machine's capability record (the existing probe; tests replace this function)."""
    return LocalCapabilityProvider().probe_record()


def describe(port: RuntimePort) -> dict:
    """The port as plain data (docs, `--json`)."""
    return {"id": port.id, "name": port.display_name, "supervision": port.supervision, "os": list(port.os),
            "backends": list(port.backends), "arch": list(port.arch), "model_formats": list(port.model_formats),
            "argv": list(port.argv), "env": [list(e) for e in port.env], "context_control": port.context_control,
            "memory": {"mode": port.memory.mode, "args": list(port.memory.args), "note": port.memory.note},
            "thinking_off": {"mode": port.thinking.mode, "request_fields": port.thinking.request_dict(),
                             "launch_args": list(port.thinking.launch_args), "effective": port.thinking.effective()[0]},
            "ready_path": port.ready_path, "models_path": port.models_path, "base_path": port.base_path,
            "loopback_default": port.loopback_default, "host_control": port.host_control,
            "quirks": list(port.quirks), "sources": [{"url": s.url, "checked": s.checked} for s in port.sources],
            "unverified": [{"field": f, "why": w} for f, w in port.unverified]}
