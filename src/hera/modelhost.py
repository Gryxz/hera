"""Supervisor for the local model host (S5b): a child process that speaks the OpenAI-compatible
HTTP protocol on 127.0.0.1. This module starts, health-checks, leases, evicts, reloads and restarts
that child. It knows nothing about the model: the real MLX worker is S5.

Rules (from the measured Mac baseline, docs/MODELHOST.md):

- peak memory = fixed overhead + kilobytes per context token, so the context cap follows from the
  memory limit (`context_cap`);
- reloading takes about three seconds, so the model is evicted before every sandbox job and after
  60 seconds idle, and only one local generation runs at a time (`ModelHost.lease`);
- HERA never adopts a process it did not start: content sent to a local destination skips the
  privacy gate, so whatever listens on the port must be a child HERA spawned itself.

Standard library only. The only network use is `http.client` and `socket` connecting to 127.0.0.1
(health checks, the model list, the "is the port free" probe, the one n_probs completion helper
`ModelHost.n_probs_completion` used by `hera probe local`, `list_loopback_models` used by `hera setup`, and
`loopback_post`, the tier 2 forwarder of the worker program, unit W4.8); `loopback_url` is the one place a URL is
built. No request or response content is ever logged here.

Which runtime runs (MLX, llama.cpp, Ollama, vLLM, an external endpoint) is data: `runtimes.py`. A
`[local_model]` with `runtime = ...` builds the child's command, readiness path and thinking-off
launch arguments from the chosen port; a raw `command` is checked by `modelpolicy.check_command` (SEC.3),
and when it runs a known runtime its child is told to stay offline too (SEC.3b).

Every operating-system specific call (sessions and process groups, `os.uname`, `/proc`, `sysctl`/`vm_stat`,
listener ownership) sits in a small private function marked "OS:" below, so a later port to another
platform swaps those and nothing else. Importing this module is safe on native Windows; starting a
host there is refused with a message to use WSL2.
"""
from __future__ import annotations

import atexit
import contextlib
import http.client
import io
import json
import math
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator, Mapping, Sequence

LOOPBACK = "127.0.0.1"
EVICTED, STARTING, READY, FAILED, NO_ROOM = "evicted", "starting", "ready", "failed", "no_room"
STATES = (EVICTED, STARTING, READY, FAILED, NO_ROOM)
TERM_GRACE_S = 5.0                 # SIGTERM, then this long, then SIGKILL
ENV_KEEP = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "SYSTEMROOT")
_POLL_S = 0.05
RUNTIME_MARKER = "hera-runtime:"   # `command` of a settings object that names a runtime port (never run)
LEGACY_MODELS_PATH = "/v1/models"


class HostError(Exception):
    """Base of every refusal the model host can give."""


class HostUnavailable(HostError):
    """No model can be loaded now: no room in memory, or the restart budget is used up."""


class HostStartError(HostError):
    """The child could not be started or did not become healthy; it has been reaped."""


class HostBusy(HostError):
    """A lease is active: a second lease, an eviction or a reset has to wait."""


# ---- settings ---------------------------------------------------------------------------------------
_KEYS = ("host_memory_limit_gb", "max_context_tokens", "enable_thinking", "command", "port",
         "fixed_overhead_gb", "kv_kb_per_token", "min_context_tokens", "reserve_gb",
         "idle_evict_seconds", "evict_before_sandbox", "startup_timeout_s", "health_timeout_s",
         "health_failures_to_restart", "max_restarts", "restart_window_s",
         "runtime", "model", "model_format", "model_thinks", "host", "runtimes")


def _number(key: str, v, lo: float, hi: float, *, lo_open: bool = False) -> float:
    ok = (not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(v)
          and (v > lo if lo_open else v >= lo) and v <= hi)
    if not ok:
        raise ValueError(f"local_model.{key}: must be a finite number {'above' if lo_open else 'from'} "
                         f"{lo:g} {'up to' if lo_open else 'to'} {hi:g}, got {v!r}")
    return float(v)


def _integer(key: str, v, lo: int, hi: int) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
        raise ValueError(f"local_model.{key}: must be an integer from {lo} to {hi}, got {v!r}")
    return v


@dataclass(frozen=True)
class HostSettings:
    """The ``[local_model]`` table of hera.toml, validated. An empty ``command`` means there is no
    supervised host (a local provider then simply points at whatever the user runs)."""
    host_memory_limit_gb: float = 9.0
    max_context_tokens: int = 12000
    enable_thinking: bool = False
    command: tuple = ()
    port: int = 8091
    fixed_overhead_gb: float = 8.0
    kv_kb_per_token: float = 81.0
    min_context_tokens: int = 2048
    reserve_gb: float = 0.5
    idle_evict_seconds: float = 60.0
    evict_before_sandbox: bool = True
    startup_timeout_s: float = 60.0
    health_timeout_s: float = 2.0
    health_failures_to_restart: int = 3
    max_restarts: int = 3
    restart_window_s: float = 600.0
    # runtime ports (runtimes.py); runtime == "" means the raw `command` above, as always
    runtime: str = ""
    model: str = ""
    model_format: str = "auto"
    model_thinks: bool = True            # unknown models are assumed to think by default
    host: str = LOOPBACK
    runtime_overrides: tuple = ()        # ((port id, runtimes.PortOverride), ...)

    @classmethod
    def from_table(cls, table) -> "HostSettings":
        """Parse and validate a ``[local_model]`` table. ValueError names the offending key."""
        if not isinstance(table, Mapping):
            raise ValueError("local_model: must be a table")
        unknown = set(table) - set(_KEYS)
        if unknown:
            raise ValueError(f"local_model: unknown setting(s): {', '.join(sorted(map(str, unknown)))}")
        d = cls()
        t = dict(table)
        out: dict = {}
        num = (("host_memory_limit_gb", 0, 1024, True), ("fixed_overhead_gb", 0, 1024, False),
               ("kv_kb_per_token", 0, 1e6, True), ("reserve_gb", 0, 1024, False),
               ("idle_evict_seconds", 0, 86400, True), ("startup_timeout_s", 0, 3600, True),
               ("health_timeout_s", 0, 60, True), ("restart_window_s", 0, 86400, True))
        for key, lo, hi, lo_open in num:
            out[key] = _number(key, t[key], lo, hi, lo_open=lo_open) if key in t else getattr(d, key)
        ints = (("max_context_tokens", 256, 10_000_000), ("min_context_tokens", 1, 10_000_000),
                ("port", 1024, 65535), ("health_failures_to_restart", 1, 100), ("max_restarts", 0, 100))
        for key, lo, hi in ints:
            out[key] = _integer(key, t[key], lo, hi) if key in t else getattr(d, key)
        for key in ("enable_thinking", "evict_before_sandbox"):
            if key in t and not isinstance(t[key], bool):
                raise ValueError(f"local_model.{key}: must be true or false, got {t[key]!r}")
            out[key] = t.get(key, getattr(d, key))
        cmd = t.get("command", ())
        if (not isinstance(cmd, (list, tuple)) or not all(isinstance(c, str) and c and "\0" not in c
                                                          for c in cmd)):
            raise ValueError("local_model.command: must be a list of non-empty strings")
        if cmd:
            from . import modelpolicy                    # SEC.3: the model a raw command names, its flags
            try:
                modelpolicy.check_command(cmd, verify=False)
            except modelpolicy.ModelRefused as e:
                raise ValueError(f"local_model.command: {e}") from None
            hatch = modelpolicy.escape_hatch(cmd)            # allowed: the owner's documented escape hatch
            if hatch:
                print(f"warning: {hatch}", file=sys.stderr)
        out["command"] = tuple(cmd)
        if "runtime" in t or "runtimes" in t or any(k in t for k in ("model", "model_format", "model_thinks", "host")):
            out.update(cls._runtime_fields(t, out))
        if out["min_context_tokens"] > out["max_context_tokens"]:
            raise ValueError("local_model.min_context_tokens: must not exceed max_context_tokens")
        return cls(**out)

    @staticmethod
    def _runtime_fields(t: dict, out: dict) -> dict:
        """The runtime-port keys, validated (the logic and the port table live in runtimes.py)."""
        from . import runtimes
        for key in ("runtime", "model", "model_format", "host"):
            if key in t and not isinstance(t[key], str):
                raise ValueError(f"local_model.{key}: must be a string, got {t[key]!r}")
        if "model_thinks" in t and not isinstance(t["model_thinks"], bool):
            raise ValueError(f"local_model.model_thinks: must be true or false, got {t['model_thinks']!r}")
        if "model" in t and ("\0" in t["model"] or t["model"].startswith("-")):
            raise ValueError("local_model.model: must not start with '-' or contain a NUL byte")
        runtime = t.get("runtime", "")
        overrides = runtimes.parse_overrides(t.get("runtimes"))
        if not runtime:
            if overrides or any(k in t for k in ("model", "model_format", "model_thinks", "host")):
                raise ValueError("local_model: model, model_format, model_thinks, host and runtimes only "
                                 "apply with a runtime = \"...\" (or use the raw command)")
            return {}
        if out["command"]:
            raise ValueError("local_model: set either runtime or command, not both")
        spec = runtimes.ModelSpec(t.get("model", ""), t.get("model_format", "auto"), t.get("model_thinks", True))
        runtimes.validate_runtime_choice(runtime, spec, t.get("host", LOOPBACK))
        return {"runtime": runtime, "model": spec.name, "model_format": spec.format,
                "model_thinks": spec.thinks_by_default, "host": LOOPBACK, "runtime_overrides": overrides,
                "command": (RUNTIME_MARKER + runtime,)}

    @classmethod
    def from_config(cls, cfg) -> "HostSettings":
        """The one parser of ``cfg.local_model`` (``config.load`` calls it, so a bad table fails at load)."""
        return cls.from_table(cfg.local_model)

    def argv(self, port: int, context: int) -> list[str]:
        """The command with ``{port}`` and ``{context}`` filled in (plain replacement, no formatting)."""
        return [c.replace("{port}", str(port)).replace("{context}", str(context)) for c in self.command]


# ---- the context cap ------------------------------------------------------------------------------------
def context_cap(*, limit_gb: float, overhead_gb: float, kv_kb_per_token: float,
                available_gb: float | None, reserve_gb: float, max_tokens: int, min_tokens: int) -> int:
    """How many context tokens fit: peak memory = overhead + kv x tokens, decimal units (1 GB = 1e9
    bytes, 1 KB = 1e3 bytes). The effective limit is the host limit, or free memory minus a reserve
    when that is lower (None = free memory unknown: use the limit). Clamped to ``max_tokens``;
    0 means no room to load (fewer than ``min_tokens`` fit, or any input is not a usable number)."""
    values = (limit_gb, overhead_gb, kv_kb_per_token, reserve_gb)
    if not all(isinstance(v, (int, float)) and math.isfinite(v) for v in values) or kv_kb_per_token <= 0:
        return 0
    eff = limit_gb
    if available_gb is not None:
        if not isinstance(available_gb, (int, float)) or not math.isfinite(available_gb):
            return 0
        eff = min(limit_gb, available_gb - reserve_gb)
    room = eff - overhead_gb
    if room <= 0:
        return 0
    cap = min(math.floor(room * 1e9 / (kv_kb_per_token * 1e3)), max_tokens)
    return cap if cap >= min_tokens else 0


# ---- free memory ---------------------------------------------------------------------------------------
def parse_meminfo(text: str) -> int | None:
    """MemAvailable from /proc/meminfo text, in bytes (the file's "kB" are 1024 bytes); None if absent."""
    m = re.search(r"^MemAvailable:\s+(\d+)\s*kB\s*$", text, re.MULTILINE)
    return int(m.group(1)) * 1024 if m else None


def parse_vm_stat(text: str) -> int | None:
    """Free + inactive + speculative pages x page size from macOS `vm_stat` output, in bytes. The
    page size comes from the header line. A missing page size, free or inactive count gives None;
    a missing speculative count counts as zero (the smaller, safer number)."""
    size = re.search(r"page size of (\d+) bytes", text)
    if not size:
        return None
    pages: dict[str, int] = {}
    for name in ("free", "inactive", "speculative"):
        m = re.search(rf"^Pages {name}:\s+(\d+)\.?\s*$", text, re.MULTILINE)
        if m:
            pages[name] = int(m.group(1))
    if "free" not in pages or "inactive" not in pages:
        return None
    return (pages["free"] + pages["inactive"] + pages.get("speculative", 0)) * int(size.group(1))


# OS: everything that differs between macOS, Linux and (not supported) native Windows is below, in
# small private functions, so a port to another platform swaps these and nothing else.
def _is_native_windows() -> bool:
    return os.name == "nt"


def _platform_name() -> str:
    """"Linux", "Darwin", or "" when it cannot be told (native Windows has no os.uname)."""
    try:
        return os.uname().sysname
    except (AttributeError, OSError):
        return ""


def _read_proc_meminfo() -> str:
    with open("/proc/meminfo", encoding="ascii", errors="replace") as fh:
        return fh.read()


def _run_vm_stat() -> str | None:
    r = subprocess.run(["/usr/bin/vm_stat"], capture_output=True, timeout=5, check=False,
                       env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"})
    return r.stdout.decode("ascii", "replace") if r.returncode == 0 else None


def available_memory_bytes() -> int | None:
    """Memory that could be used without swapping, or None when it cannot be told (any other
    platform, any failure)."""
    try:
        system = _platform_name()
        if system == "Linux":
            return parse_meminfo(_read_proc_meminfo())
        if system == "Darwin":
            text = _run_vm_stat()
            return parse_vm_stat(text) if text is not None else None
    except Exception:
        return None
    return None


def refuse_unsupported_platform() -> None:
    """Native Windows cannot supervise a model server (sessions, process groups and the listener
    check are POSIX): say so and name the way out."""
    if _is_native_windows():
        raise HostStartError("the local model host does not run on native Windows; run HERA under WSL2 "
                             "(Windows Subsystem for Linux) and start it there")


# ---- small helpers ---------------------------------------------------------------------------------------
def loopback_url(port: int, path: str = "") -> str:
    """The only place this module builds a URL: always http://127.0.0.1:<port>."""
    return f"http://{LOOPBACK}:{int(port)}{path}"


MAX_LISTED_MODELS = 200
MAX_MODEL_LIST_BYTES = 1_000_000


def list_loopback_models(port: int, *, host: str = LOOPBACK, timeout: float = 2.0) -> list[str]:
    """`hera setup`: which models does a server the owner already runs on this computer list?
    One ``GET /v1/models`` on 127.0.0.1:<port>, nothing else: any other host is refused before a
    connection is made (no name is resolved), no content and no key is sent, no redirect is followed.
    Returns at most MAX_LISTED_MODELS string ids exactly as the server sent them. They are UNTRUSTED:
    the caller validates a name before showing or writing it. HostError when nothing answers or the
    answer is not an OpenAI-style model list (the server's own text is never put in the message)."""
    if host != LOOPBACK:
        raise HostError(f"only {LOOPBACK} is probed for a model server")
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ValueError("port must be an integer from 1 to 65535")
    conn = http.client.HTTPConnection(LOOPBACK, port, timeout=timeout)
    try:
        conn.request("GET", LEGACY_MODELS_PATH, headers={"Accept": "application/json"})
        resp = conn.getresponse()
        body = resp.read(MAX_MODEL_LIST_BYTES + 1)
        if resp.status != 200:
            raise HostError(f"GET {LEGACY_MODELS_PATH} answered HTTP {int(resp.status)}")
        if len(body) > MAX_MODEL_LIST_BYTES:
            raise HostError(f"GET {LEGACY_MODELS_PATH} answered more than {MAX_MODEL_LIST_BYTES} bytes")
        data = json.loads(body)["data"]
        if not isinstance(data, list):
            raise TypeError
        return [m["id"] for m in data[:MAX_LISTED_MODELS] if isinstance(m, dict) and isinstance(m.get("id"), str)]
    except (OSError, http.client.HTTPException) as e:
        raise HostError(f"GET {LEGACY_MODELS_PATH} on port {port} failed ({type(e).__name__})") from None
    except (ValueError, KeyError, TypeError, RecursionError):
        raise HostError(f"GET {LEGACY_MODELS_PATH} on port {port} did not return a model list") from None
    finally:
        conn.close()


LOOPBACK_POST_PATHS = ("/v1/chat/completions",)
MAX_LOOPBACK_POST_TIMEOUT_S = 600.0


class _DeadlineSocket:
    """A connected loopback socket whose every send and receive may wait only for what is left of
    one total deadline: the time left is recomputed before each operation, so a reply dripped one
    byte at a time cannot outlast the deadline. Counts `makefile` users like a socket does, so
    http.client can close the connection while its response is still being read."""

    def __init__(self, sock, deadline: float, monotonic: Callable[[], float]) -> None:
        self._sock, self._deadline, self._monotonic = sock, deadline, monotonic
        self._io_refs, self._closed = 0, False

    def _arm(self) -> None:
        left = self._deadline - self._monotonic()
        if left <= 0:
            raise TimeoutError("loopback deadline passed")
        self._sock.settimeout(left)

    def sendall(self, data, *args):
        self._arm()
        return self._sock.sendall(data, *args)

    def send(self, data, *args):
        self._arm()
        return self._sock.send(data, *args)

    def recv_into(self, buffer, *args):
        self._arm()
        return self._sock.recv_into(buffer, *args)

    def recv(self, n, *args):
        self._arm()
        return self._sock.recv(n, *args)

    def makefile(self, mode="rb", buffering=None, **_kw):
        if mode != "rb":
            raise ValueError("only binary reading is supported")
        self._io_refs += 1
        return io.BufferedReader(socket.SocketIO(self, "rb"))

    def _decref_socketios(self) -> None:
        self._io_refs -= 1
        if self._closed and self._io_refs <= 0:
            self._sock.close()

    def fileno(self) -> int:
        return self._sock.fileno()

    def close(self) -> None:
        self._closed = True
        if self._io_refs <= 0:
            self._sock.close()

    def __getattr__(self, name):
        return getattr(self._sock, name)


def loopback_post(port: int, path: str, body: bytes, *, timeout: float, max_reply_bytes: int,
                  monotonic: Callable[[], float] = time.monotonic) -> tuple[int, bytes]:
    """Tier 2 (DHCA v2 D3, section 6; unit W4.8): the worker program's one forwarding request. One
    ``POST`` of ``body`` (JSON) to 127.0.0.1:<port><path>, where ``path`` is one of
    ``LOOPBACK_POST_PATHS``; no other host can be named, no name is resolved, no proxy is used and no
    redirect is followed. ``timeout`` (at most ``MAX_LOOPBACK_POST_TIMEOUT_S``) is ONE total deadline
    over connect, request and every read of the reply, measured on ``monotonic``: the time left is
    recomputed before each receive (`_DeadlineSocket`), so a slow-drip reply ends at the deadline.

    Returns (HTTP status, reply body). At most ``max_reply_bytes`` + 1 bytes are read, so the caller
    can tell an oversize reply from one that fits. HostError when nothing answers in time; the
    message names only the exception type, never content. Nothing is logged."""
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ValueError("port must be an integer from 1 to 65535")
    if path not in LOOPBACK_POST_PATHS:
        raise ValueError("path is not a forwarding path")
    if not isinstance(body, bytes):
        raise ValueError("body must be bytes")
    if (isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout)
            or not 0 < timeout <= MAX_LOOPBACK_POST_TIMEOUT_S):
        raise ValueError(f"timeout must be a number of seconds above 0 up to {MAX_LOOPBACK_POST_TIMEOUT_S:g}")
    if isinstance(max_reply_bytes, bool) or not isinstance(max_reply_bytes, int) or max_reply_bytes <= 0:
        raise ValueError("max_reply_bytes must be a positive integer")
    deadline = monotonic() + float(timeout)
    conn = http.client.HTTPConnection(LOOPBACK, port, timeout=float(timeout))
    try:
        conn.connect()
        left = deadline - monotonic()
        if left <= 0:
            raise TimeoutError("loopback deadline passed")
        conn.sock = _DeadlineSocket(conn.sock, deadline, monotonic)
        conn.request("POST", path, body=body, headers={"Content-Type": "application/json",
                                                        "Accept": "application/json"})
        resp = conn.getresponse()
        data = resp.read(max_reply_bytes + 1)
        status = int(resp.status)
    except (OSError, http.client.HTTPException) as e:
        raise HostError(f"POST {path} on port {port} failed ({type(e).__name__})") from None
    finally:
        conn.close()
    if monotonic() > deadline:
        raise HostError(f"POST {path} on port {port} took longer than {float(timeout):g} s")
    return status, data


def scrubbed_env(environ: Mapping[str, str], port: int, context: int) -> dict[str, str]:
    """The child's environment: a few harmless variables plus the port and context it must use.
    No API keys and nothing else from the parent."""
    env = {k: environ[k] for k in ENV_KEEP if k in environ}
    env["HERA_MODELHOST_PORT"] = str(port)
    env["HERA_MODELHOST_CONTEXT"] = str(context)
    return env


def _spawn_kwargs() -> dict:
    """OS: the child leads its own session and process group, so the whole group can be signalled."""
    return {"start_new_session": True}


def _default_spawn(argv: Sequence[str], env: dict, log) -> subprocess.Popen:
    """Own session (so the whole group can be killed), no stdin, output appended to the log file
    (never a pipe: an unread pipe can block the child)."""
    return subprocess.Popen(list(argv), stdin=subprocess.DEVNULL, stdout=log, stderr=log, env=env,
                            **_spawn_kwargs())


_SIGTERM = signal.SIGTERM
_SIGKILL = getattr(signal, "SIGKILL", signal.SIGTERM)       # native Windows has no SIGKILL


def _killpg(pgid: int, sig: int) -> None:
    """OS: signal a whole process group; a group that is gone, or not ours, is not an error."""
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError, AttributeError):
        pass


# ---- who listens on the port ------------------------------------------------------------------------
OURS, FOREIGN, NOT_LOOPBACK, UNKNOWN = "ours", "foreign", "not_loopback", "unknown"


def parse_proc_net_tcp(text: str, port: int) -> list[tuple[int, str]] | None:
    """LISTEN sockets on `port` from /proc/net/tcp or tcp6 text: [(inode, local address)]; None if the
    text is not in the expected shape. Addresses are returned as "127.0.0.1", "::1", "0.0.0.0", "::"
    or the raw hex when unrecognised."""
    lines = text.splitlines()
    if not lines or "local_address" not in lines[0]:
        return None
    out: list[tuple[int, str]] = []
    for line in lines[1:]:
        f = line.split()
        if len(f) < 10:
            continue
        addr, _, hexport = f[1].partition(":")
        if f[3] != "0A" or not hexport or int(hexport, 16) != port:
            continue
        if addr == "0100007F":
            host = "127.0.0.1"
        elif addr == "00000000":
            host = "0.0.0.0"
        elif addr == "00000000000000000000000001000000":
            host = "::1"
        elif addr == "0" * 32:
            host = "::"
        elif addr == "0000000000000000FFFF00000100007F":
            host = "127.0.0.1"                              # an IPv4-mapped loopback address
        else:
            host = addr
        out.append((int(f[9]), host))
    return out


def _proc_group_socket_inodes(pgid: int) -> set[int]:
    """OS (Linux): socket inodes held by processes of the process group `pgid`."""
    inodes: set[int] = set()
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat", encoding="ascii", errors="replace") as fh:
                stat = fh.read()
            if int(stat.rsplit(")", 1)[1].split()[2]) != pgid:     # field 5 of stat: the process group
                continue
            for fd in os.listdir(f"/proc/{name}/fd"):
                try:
                    link = os.readlink(f"/proc/{name}/fd/{fd}")
                except OSError:
                    continue
                if link.startswith("socket:["):
                    inodes.add(int(link[8:-1]))
        except (OSError, ValueError, IndexError):
            continue
    return inodes


def _lsof_listeners(port: int) -> list[tuple[int, str]] | None:
    """OS (macOS): [(pid, address)] of LISTEN sockets on `port` from lsof; None if lsof cannot tell."""
    try:
        r = subprocess.run(["/usr/sbin/lsof", "-nP", "-a", f"-iTCP:{int(port)}", "-sTCP:LISTEN", "-Fpn"],
                           capture_output=True, timeout=10, check=False, stdin=subprocess.DEVNULL,
                           env={"PATH": "/usr/sbin:/usr/bin:/bin", "LC_ALL": "C"})
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode not in (0, 1):
        return None
    out: list[tuple[int, str]] = []
    pid = None
    for line in r.stdout.decode("ascii", "replace").splitlines():
        if line.startswith("p") and line[1:].isdigit():
            pid = int(line[1:])
        elif line.startswith("n") and pid is not None:
            host = line[1:].rsplit(":", 1)[0]
            out.append((pid, {"*": "0.0.0.0", "[::1]": "::1", "[::]": "::"}.get(host, host)))
    return out


def listener_owner(port: int, pgid: int) -> tuple[str, str]:
    """Who listens on 127.0.0.1:`port`, judged against the child HERA spawned (its process group
    `pgid`): ("ours", ...) only when every listener is held by that group and every address is
    loopback; ("not_loopback", ...) when the child listens on an address that is not loopback;
    ("foreign", ...) when a listener is not provably the child's; ("unknown", ...) when this
    platform cannot tell (no /proc, no lsof). Fails closed: unreadable means not proven."""
    try:
        system = _platform_name()
        if system == "Linux":
            found: list[tuple[int, str]] = []
            for name in ("/proc/net/tcp", "/proc/net/tcp6"):
                try:
                    with open(name, encoding="ascii", errors="replace") as fh:
                        got = parse_proc_net_tcp(fh.read(), port)
                except OSError:
                    got = [] if name.endswith("tcp6") else None   # no IPv6 table is normal
                if got is None:
                    return UNKNOWN, f"could not read {name}"
                found += got
            if not found:
                return UNKNOWN, "no listening socket on the port is visible in /proc/net/tcp"
            mine = _proc_group_socket_inodes(pgid)
            for inode, addr in found:
                if inode not in mine:
                    return FOREIGN, f"a listener on {addr}:{port} does not belong to the process HERA started"
            bad = sorted({a for _, a in found if a not in ("127.0.0.1", "::1")})
            if bad:
                return NOT_LOOPBACK, f"the model server listens on {', '.join(bad)}, not only on {LOOPBACK}"
            return OURS, ""
        if system == "Darwin":
            got = _lsof_listeners(port)
            if got is None:
                return UNKNOWN, "lsof could not list the listeners"
            if not got:
                return UNKNOWN, "lsof sees no listener on the port"
            for pid, addr in got:
                try:
                    if os.getpgid(pid) != pgid:
                        return FOREIGN, (f"process {pid} listening on {addr}:{port} was not started by HERA")
                except OSError:
                    return FOREIGN, f"process {pid} listening on {addr}:{port} is not accessible"
            bad = sorted({a for _, a in got if a not in ("127.0.0.1", "::1")})
            if bad:
                return NOT_LOOPBACK, f"the model server listens on {', '.join(bad)}, not only on {LOOPBACK}"
            return OURS, ""
    except Exception as e:
        return UNKNOWN, f"the listener check failed ({type(e).__name__})"
    return UNKNOWN, "this platform cannot tell who listens on a port"


@dataclass(frozen=True)
class Lease:
    """What a lease gives: the base URL of the running host and the context cap in force."""
    url: str
    context_cap: int


# ---- the supervisor ------------------------------------------------------------------------------------
class ModelHost:
    """Supervises one child process. No background threads: ``tick()`` is driven by the caller.

    ``clock`` drives idle eviction and the restart window (inject a fake one in tests); startup and
    health waits use real time. ``spawn(argv, env, log_file) -> Popen`` can be replaced in tests."""

    def __init__(self, settings: HostSettings, *, home, clock: Callable[[], float] = time.monotonic,
                 memory: Callable[[], int | None] | None = None,
                 spawn: Callable | None = None, capability: Callable | None = None,
                 owner_check: Callable | None = None) -> None:
        self.settings = settings
        self.home = Path(home)
        self._clock = clock
        self._memory = memory if memory is not None else available_memory_bytes
        self._spawn = spawn or _default_spawn
        self._capability = capability          # () -> CapabilityRecord; default: the real probe (runtimes.py)
        self._owner_check = owner_check or listener_owner
        self._port = None                      # the resolved runtimes.RuntimePort (None: raw command)
        self._external_up = False
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._state = EVICTED
        self._leased = False
        self._cap = 0
        self._last_used = 0.0
        self._needs_restart = ""           # why the next start replaces a failed child ("" = first start)
        self._restarts: list[float] = []
        self._last_error = ""
        self._failed_marker = self.home / "logs" / "modelhost.failed"
        if self._failed_marker.exists():     # a person has to run `hera host reset`
            self._state = FAILED
            self._last_error = "restart budget used up in an earlier run; run `hera host reset`"

    # -- paths and events
    @property
    def _log_path(self) -> Path:
        return self.home / "logs" / "modelhost.log"

    def _event(self, kind: str, **detail) -> None:
        """One JSON line per event. Details are small facts (ports, exit codes, reasons), never
        request or response content. Best effort: a log that cannot be written never stops the host."""
        rec = {"time": time.time(), "event": kind, "pid": self._proc.pid if self._proc else None,
               "detail": detail}
        try:
            path = self.home / "logs" / "modelhost.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, sort_keys=True) + "\n")
        except OSError:
            pass

    # -- small queries
    def _recent_restarts(self) -> int:
        now = self._clock()
        self._restarts = [t for t in self._restarts if now - t < self.settings.restart_window_s]
        return len(self._restarts)

    def _available_gb(self) -> float | None:
        try:
            b = self._memory()
        except Exception:
            return None
        return b / 1e9 if isinstance(b, (int, float)) and math.isfinite(b) and b >= 0 else None

    def _compute_cap(self, *, resident: bool = False) -> int:
        """``resident``: the model is already loaded by a server HERA does not run (runtime =
        "external"), so free memory already excludes its weights and they are not counted twice; the
        host limit still bounds the whole model and the KV cache must still fit in free memory."""
        s = self.settings
        avail = self._available_gb()
        if resident and avail is not None:
            avail += s.fixed_overhead_gb
        return context_cap(limit_gb=s.host_memory_limit_gb, overhead_gb=s.fixed_overhead_gb,
                           kv_kb_per_token=s.kv_kb_per_token, available_gb=avail,
                           reserve_gb=s.reserve_gb, max_tokens=s.max_context_tokens,
                           min_tokens=s.min_context_tokens)

    # -- the runtime port (runtimes.py) this host runs, if any
    def _external(self) -> bool:
        return self.settings.runtime == "external"

    def _record(self):
        """The machine's capability record (only asked for by `auto` and for a GPU memory fraction)."""
        from . import runtimes
        return (self._capability or runtimes.probe_record)()

    def _resolve_port(self):
        """The RuntimePort to launch: the configured one (explicit configuration always wins) or, for
        `auto`, the best installed compatible one for this machine. None for a raw command."""
        s = self.settings
        if not s.runtime:
            return None
        if self._port is not None:
            return self._port
        from . import runtimes
        if s.runtime != runtimes.AUTO:
            self._port = runtimes.BY_ID[s.runtime]
            self._event("runtime", port=s.runtime, how="configured")
            return self._port
        sel = runtimes.select_ports(self._record(), runtimes.ModelSpec(s.model, s.model_format, s.model_thinks))
        if sel.pick is None:
            why = "; ".join(f"{v.port_id}: {v.reason}" for v in sel.ranked if v.status != "available")
            raise HostStartError(f"runtime = \"auto\": {sel.why} ({why})")
        self._port = runtimes.BY_ID[sel.pick]
        self._event("runtime", port=sel.pick, how="auto")
        return self._port

    def _ready_path(self) -> str:
        return self._port.ready_path if self._port is not None else LEGACY_MODELS_PATH

    @staticmethod
    def _port_in_use_probe(port: int) -> bool:
        """True unless a connection to the port is cleanly refused (fail closed: anything else
        means something may be listening)."""
        try:
            with socket.create_connection((LOOPBACK, port), timeout=1.0):
                return True
        except ConnectionRefusedError:
            return False
        except OSError:
            return True

    def _probe(self, timeout: float) -> bool:
        """The readiness path (GET /v1/models for a raw command; the port's own for a runtime port)
        on 127.0.0.1 answers 200."""
        conn = http.client.HTTPConnection(LOOPBACK, self.settings.port, timeout=timeout)
        try:
            conn.request("GET", self._ready_path())
            resp = conn.getresponse()
            resp.read()
            return resp.status == 200
        except (OSError, http.client.HTTPException):
            return False
        finally:
            conn.close()

    def fetch_models(self, timeout: float = 5.0) -> list[str]:
        """The model ids the endpoint lists (GET <models path>, 127.0.0.1 only). HostError when the
        endpoint does not answer or answers something that is not an OpenAI-style model list."""
        path = self._port.models_path if self._port is not None else LEGACY_MODELS_PATH
        conn = http.client.HTTPConnection(LOOPBACK, self.settings.port, timeout=timeout)
        try:
            conn.request("GET", path)
            resp = conn.getresponse()
            body = resp.read(1_000_000)
            if resp.status != 200:
                raise HostError(f"GET {path} answered HTTP {resp.status}")
            data = json.loads(body)["data"]
            return [str(m["id"]) for m in data]
        except (OSError, http.client.HTTPException) as e:
            raise HostError(f"GET {path} failed ({type(e).__name__})") from None
        except (ValueError, KeyError, TypeError):
            raise HostError(f"GET {path} did not return a model list") from None
        finally:
            conn.close()

    def n_probs_completion(self, prompt: str, *, n_probs: int, max_tokens: int = 1, model: str = "",
                           timeout: float = 60.0, max_reply_bytes: int = 1_000_000,
                           enable_thinking: bool | None = None) -> tuple[int, bytes]:
        """One chat completion on 127.0.0.1 that asks for the top ``n_probs`` candidates of every
        generated token: llama.cpp's ``n_probs`` and the OpenAI-style ``logprobs``/``top_logprobs``
        the same servers accept. Takes the lease for its one generation (HostBusy if one is active).
        Returns (HTTP status, reply body cut at ``max_reply_bytes``); HostError when nothing answers.
        ``enable_thinking`` overrides the setting for this one call (None: the setting; INF.3's score
        passes False). Neither the prompt nor the reply is logged. Interpreting the reply is the
        caller's job."""
        if isinstance(n_probs, bool) or not isinstance(n_probs, int) or not 1 <= n_probs <= 100:
            raise ValueError("n_probs must be an integer from 1 to 100")
        if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or not 1 <= max_tokens <= 4096:
            raise ValueError("max_tokens must be an integer from 1 to 4096")
        if enable_thinking is not None and not isinstance(enable_thinking, bool):
            raise ValueError("enable_thinking must be true, false or None")
        thinking = self.settings.enable_thinking if enable_thinking is None else enable_thinking
        body: dict = {"messages": [{"role": "user", "content": str(prompt)}], "max_tokens": max_tokens,
                      "temperature": 0, "n_probs": n_probs, "logprobs": True, "top_logprobs": min(n_probs, 20),
                      "chat_template_kwargs": {"enable_thinking": thinking}}
        if model:
            body["model"] = model
        with self.lease():
            port = self._port
            if port is not None and not thinking and port.thinking.mode == "request_field":
                body.update(dict(port.thinking.request_fields))
            path = (port.base_path if port is not None else "/v1") + "/chat/completions"
            payload = json.dumps(body).encode("utf-8")
            conn = http.client.HTTPConnection(LOOPBACK, self.settings.port, timeout=timeout)
            try:
                conn.request("POST", path, body=payload, headers={"Content-Type": "application/json"})
                resp = conn.getresponse()
                return resp.status, resp.read(max_reply_bytes)
            except (OSError, http.client.HTTPException) as e:
                raise HostError(f"POST {path} failed ({type(e).__name__})") from None
            finally:
                conn.close()

    def status(self) -> dict:
        """State, pid, port, context cap, free memory (bytes, None if unknown), restarts inside the
        window, whether something is already listening on the port, and the last error."""
        with self._lock:
            pid = self._proc.pid if self._proc is not None else None
            snap = {"state": self._state, "pid": pid, "port": self.settings.port,
                    "context_cap": self._cap if self._proc is not None else 0,
                    "leased": self._leased, "restarts_in_window": self._recent_restarts(),
                    "last_error": self._last_error}
        try:
            mem = self._memory()
        except Exception:
            mem = None
        if self.settings.runtime:
            snap["runtime"] = self._port.id if self._port is not None else self.settings.runtime
        snap["available_memory_bytes"] = mem if isinstance(mem, int) and not isinstance(mem, bool) else None
        snap["port_in_use"] = pid is None and self._port_in_use_probe(self.settings.port)
        return snap

    # -- killing
    def _kill_child(self) -> None:
        """SIGTERM the whole process group, SIGKILL after the grace period, reap the leader, then
        sweep the group once more so no grandchild outlives it. Never raises."""
        proc, self._proc = self._proc, None
        if proc is None:
            return
        atexit.unregister(self._kill_at_exit)
        pgid = proc.pid                      # start_new_session makes the child its own group leader
        try:
            if proc.poll() is None:
                _killpg(pgid, _SIGTERM)
                try:
                    proc.wait(timeout=TERM_GRACE_S)
                except subprocess.TimeoutExpired:
                    _killpg(pgid, _SIGKILL)
                    proc.wait(timeout=10)
            _killpg(pgid, _SIGKILL)    # stragglers (also after a crash of the leader)
        except Exception:
            _killpg(pgid, _SIGKILL)
            try:
                proc.wait(timeout=10)
            except Exception:
                pass
        self._cap = 0

    def _kill_at_exit(self) -> None:
        try:
            self._kill_child()
        except Exception:
            pass

    def _note_exit(self, why: str) -> None:
        """The child is gone or unusable: record it, reap it, and make the next start a restart."""
        code = self._proc.poll() if self._proc is not None else None
        self._event(why, exit_code=code)
        self._last_error = (f"the model host process exited with code {code}" if why == "crash"
                            else "the model host stopped answering health checks")
        self._kill_child()
        self._needs_restart = why
        self._state = EVICTED

    def _enter_failed(self, reason: str) -> None:
        self._kill_child()
        self._state = FAILED
        self._last_error = reason
        self._event("failed", reason=reason)
        try:
            self._failed_marker.parent.mkdir(parents=True, exist_ok=True)
            self._failed_marker.write_text(json.dumps({"time": time.time(), "reason": reason}) + "\n",
                                           encoding="utf-8")
        except OSError:
            pass

    # -- starting
    def _refuse(self, kind: str, message: str, **detail) -> None:
        """Refuse to start without having started anything (no restart is counted for it)."""
        self._state = EVICTED
        self._last_error = message
        self._event(kind, **detail)
        raise HostStartError(message)

    def _no_room(self, message: str = "not enough free memory to load the model") -> None:
        self._state = NO_ROOM
        self._last_error = message
        self._event("no_room", available_gb=self._available_gb())
        raise HostUnavailable(self._last_error)

    def _ensure_external(self) -> None:
        """An endpoint the owner runs on 127.0.0.1: HERA never starts, stops or adopts-by-guessing it;
        a lease only confirms that it answers."""
        try:
            refuse_unsupported_platform()
        except HostStartError as e:
            self._refuse("platform_refused", str(e))
        s = self.settings
        cap = self._compute_cap(resident=True)
        if cap == 0:
            self._no_room("not enough free memory for the context cache: the external server's own memory "
                          "is already counted as loaded (fixed_overhead_gb), and what is left after "
                          f"reserve_gb = {s.reserve_gb} does not fit min_context_tokens at "
                          f"kv_kb_per_token = {s.kv_kb_per_token}")
        for _ in range(s.health_failures_to_restart):
            if self._probe(s.health_timeout_s):
                break
            time.sleep(_POLL_S)
        else:
            self._state, self._external_up = EVICTED, False
            self._last_error = (f"the external endpoint on {LOOPBACK}:{s.port} is not answering "
                                "(HERA does not start it)")
            self._event("external_down", port=s.port)
            raise HostUnavailable(self._last_error)
        if not self._external_up:
            self._event("ready", port=s.port, context_cap=cap, runtime="external")
        self._cap, self._state, self._external_up, self._last_error = cap, READY, True, ""
        self._last_used = self._clock()

    def _start(self) -> None:
        try:
            refuse_unsupported_platform()
        except HostStartError as e:
            self._refuse("platform_refused", str(e))
        cap = self._compute_cap()
        if cap == 0:
            self._no_room()
        s = self.settings
        port = s.port
        try:
            rt = self._resolve_port()
        except HostStartError as e:
            self._refuse("runtime_refused", str(e))
        if self._port_in_use_probe(port):
            # never adopt a process HERA did not start: local destinations skip the privacy gate
            hint = ("; an Ollama that is already running is used with runtime = \"external\""
                    if s.runtime == "ollama" else "")
            self._refuse("port_in_use", f"something is already listening on 127.0.0.1:{port}; HERA will "
                         f"not use it{hint}", port=port)
        argv: list[str]
        env = scrubbed_env(os.environ, port, cap)
        if rt is None:
            from . import modelpolicy
            try:                                         # SEC.3: the checked real path goes on the command
                argv = list(modelpolicy.check_command(s.argv(port, cap), verify=True))
            except modelpolicy.ModelRefused as e:
                self._refuse("runtime_refused", f"local_model.command: {e}")
            if modelpolicy.raw_runtime(argv):                # a known runtime: never a download either
                env = {**env, **dict(modelpolicy.OFFLINE_ENV)}
        else:
            from . import modelpolicy, runtimes
            if rt.model_is_local_file and not Path(s.model).is_file():
                self._refuse("runtime_refused", f"local_model.model {s.model!r} is not a file: {rt.id} "
                             "needs the path of a local model file (HERA never downloads one)")
            try:
                vram = runtimes.gpu_memory_gb(self._record()) if rt.memory.mode == "flag" else None
                launch = runtimes.render_launch(
                    rt, model=s.model, port_no=port, context=cap, memory_gb=s.host_memory_limit_gb,
                    vram_gb=vram, enable_thinking=s.enable_thinking,
                    override=dict(s.runtime_overrides).get(rt.id, runtimes.PortOverride()), host=s.host)
            except ValueError as e:
                self._refuse("runtime_refused", f"cannot build the {rt.id} command: {e}")
            # never a download: a model that vanishes after the check must not be fetched instead (SEC.3)
            argv, env = list(launch.argv), {**env, **dict(launch.env), **dict(modelpolicy.OFFLINE_ENV)}
        if self._needs_restart:
            if self._recent_restarts() >= self.settings.max_restarts:
                self._enter_failed(f"the model host failed {self.settings.max_restarts + 1} times within "
                                   f"{self.settings.restart_window_s:g} s; run `hera host reset`")
                raise HostUnavailable(self._last_error)
            self._restarts.append(self._clock())
            self._event("restart", after=self._needs_restart)
        self._log_path.parent.mkdir(parents=True, exist_ok=True)
        self._state = STARTING
        try:
            with open(self._log_path, "ab") as log:
                self._proc = self._spawn(argv, env, log)
        except (OSError, ValueError, TypeError) as e:
            self._start_failed(f"could not start the model host process ({type(e).__name__})")
        atexit.register(self._kill_at_exit)
        self._event("start", port=port, context_cap=cap, **({"runtime": rt.id} if rt is not None else {}))
        t0 = time.monotonic()
        deadline = t0 + self.settings.startup_timeout_s
        while True:
            if self._proc.poll() is not None:
                taken = " (the port is now held by another process)" if self._port_in_use_probe(port) else ""
                self._start_failed(f"the model host process exited during startup "
                                   f"(code {self._proc.poll()}){taken}")
            if self._probe(self.settings.health_timeout_s):
                break
            if time.monotonic() >= deadline:
                self._start_failed(f"the model host did not become healthy within "
                                   f"{self.settings.startup_timeout_s:g} s")
            time.sleep(_POLL_S)
        self._verify_listener(port, rt is not None)
        self._cap = cap
        self._state = READY
        self._needs_restart = ""
        self._last_error = ""
        self._last_used = self._clock()
        self._event("ready", port=port, context_cap=cap, startup_s=round(time.monotonic() - t0, 3))

    def _verify_listener(self, port: int, strict: bool) -> None:
        """The race between HERA's "is the port free" check and the child's bind: whatever answered the
        health probe must be the child HERA spawned (its process group), listening on loopback only.
        Anything else kills the child and refuses, so nothing is ever sent to a stranger. When the
        platform cannot tell, a runtime port refuses (default-deny) and a raw command goes on as before."""
        verdict, detail = self._owner_check(port, self._proc.pid)
        if verdict == OURS:
            return
        if verdict == UNKNOWN and not strict:
            self._event("owner_unverified", port=port, reason=detail)
            return
        self._event("port_taken", port=port, verdict=verdict)
        if verdict == UNKNOWN:
            self._start_failed(f"cannot prove that what answers on {LOOPBACK}:{port} is the process HERA "
                               f"started ({detail}); refused")
        elif verdict == NOT_LOOPBACK:
            self._start_failed(f"{detail}; refused (HERA only uses a server bound to {LOOPBACK})")
        else:
            self._start_failed(f"{LOOPBACK}:{port} is answered by a process HERA did not start "
                               f"({detail}); refused, nothing was sent to it")

    def _start_failed(self, message: str) -> None:
        self._event("start_failed", reason=message)
        self._kill_child()
        self._state = EVICTED
        self._last_error = message
        self._needs_restart = self._needs_restart or "start_failure"
        raise HostStartError(message)

    def _ensure_loaded(self) -> None:
        """Make sure a healthy child is running: keep a good one, replace a dead or hung one."""
        if self._external():
            self._ensure_external()
            return
        if self._proc is not None:
            if self._proc.poll() is not None:
                self._note_exit("crash")
            else:
                s = self.settings
                for _ in range(s.health_failures_to_restart):
                    if self._probe(s.health_timeout_s):
                        return
                    if self._proc.poll() is not None:
                        break
                    time.sleep(_POLL_S)
                self._note_exit("crash" if self._proc.poll() is not None else "hang")
        self._start()

    # -- the public operations
    @contextlib.contextmanager
    def lease(self) -> Iterator[Lease]:
        """Exclusive use of the loaded model for one generation. Loads (or reloads) it if needed,
        refuses with HostBusy if another lease is active (it never waits), and cannot be evicted
        until the block ends."""
        with self._lock:
            if self._leased:
                raise HostBusy("the local model is in use by another request")
            if self._state == FAILED:
                raise HostUnavailable(self._last_error or "the model host has failed; run `hera host reset`")
            self._leased = True
        try:
            self._ensure_loaded()
            try:
                yield Lease(loopback_url(self.settings.port), self._cap)
            finally:
                self._last_used = self._clock()
                if self._proc is not None and self._proc.poll() is not None:
                    self._note_exit("crash")
        finally:
            with self._lock:
                self._leased = False

    def evict(self, reason: str) -> None:
        """Stop the child (whole process group) and reap it. HostBusy while leased; does nothing
        when nothing is loaded."""
        with self._lock:
            if self._leased:
                raise HostBusy("cannot evict the model while it is in use")
            self._evict_locked(reason)

    def _evict_locked(self, reason: str) -> None:
        if self._proc is None and self._external_up:      # an external endpoint is not HERA's to stop
            self._external_up, self._cap, self._state = False, 0, EVICTED
            return
        if self._proc is None:
            return
        self._event("evict", reason=reason)
        self._kill_child()
        if self._state in (READY, STARTING):
            self._state = EVICTED

    def before_sandbox_job(self) -> None:
        """Strict alternation: the model is out of memory before a sandbox job runs."""
        if self.settings.evict_before_sandbox:
            self.evict("before sandbox job")

    def tick(self) -> None:
        """Housekeeping, called by whoever drives the host: evict after ``idle_evict_seconds`` without
        use; notice a child that exited on its own (recorded; it is restarted by the next lease)."""
        with self._lock:
            if self._leased or self._proc is None:
                return
            if self._proc.poll() is not None:
                self._note_exit("crash")
            elif self._clock() - self._last_used >= self.settings.idle_evict_seconds:
                self._evict_locked("idle")

    def reset(self) -> None:
        """A person clears the `failed` state (and the restart history) so the host can start again."""
        with self._lock:
            if self._leased:
                raise HostBusy("cannot reset while the model is in use")
            self._kill_child()
            self._restarts.clear()
            self._needs_restart = ""
            self._last_error = ""
            self._state = EVICTED
            try:
                self._failed_marker.unlink()
            except FileNotFoundError:
                pass
            self._event("reset")


# ---- the sandbox hook ---------------------------------------------------------------------------------
def sandbox_hook(hosts: Sequence[ModelHost]) -> Callable[[], None]:
    """A callback for `sandbox.before_each_job`: evict every host before a sandbox job. It never
    raises (a busy or failing host is logged and the job goes on), so a model host problem cannot
    crash the coordinator."""
    def hook() -> None:
        for h in hosts:
            try:
                h.before_sandbox_job()
            except HostBusy:
                h._event("evict_skipped", reason="in use")
            except Exception:
                h._event("evict_failed", reason="unexpected error")
    return hook
