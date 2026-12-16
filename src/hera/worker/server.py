"""DHCA worker listener: the worker program's mTLS endpoint (docs/DHCA-v2.md D1, D2, sections 4, 5, 10).

The second network exception of README rule 3. It runs only in the worker process on the worker
machine (`python -m hera.worker.server --config worker.json`); no coordinator module imports
`hera.worker` (test). The coordinator makes every connection, through its egress gateway; this
module only answers. It opens no outbound connection and resolves no name: it binds an IPv4 address
literal.

Order of checks on every connection, all before any request handler runs:
1. TLS 1.3 handshake with the worker's own certificate; the peer must present a client certificate
   that verifies against the one coordinator certificate this worker trusts (no other CA is loaded).
2. The SHA-256 of that client certificate (DER) must equal the pinned `coordinator_pin`. A worker
   serves one coordinator (README rule 10). Anything else is closed without reading a byte.
Then, per request: POST to the configured path only; `Content-Length` required, no chunked body; a
body longer than one frame (64 KiB header + LF + 1 MiB slice) is dropped unread (413); the body is
decoded with the strict codec (`dhca.protocol.unframe`); only coordinator request kinds are served.
Anything the codec refuses gets 400 and an empty body. One request per connection, one connection at
a time (the server is single-threaded), so lease events reach the slot in one order.

Jobs (section 4): one `LeaseSlot`, one job at a time. An `offer` is accepted only when no earlier
`LocalWorkerRuntime.run` is still running: a fenced or released job keeps running until it exits or
hits its `wall_s` (the sandbox has no cancel yet), and until it has returned every new offer is
answered `busy`. The job spec (an artifact the coordinator uploaded earlier, `inference.parse_job_spec`)
must be a `command` job with no environment, and its `wall_s` must not exceed `max_wall_s`; an
absent `wall_s` becomes `min(300, max_wall_s)`. So no job, fenced or not, holds the worker longer
than `max_wall_s`. An `ok` result is reported as the command output record of docs/INFERENCE.md
section 5 (canonical JSON naming exit code, stdout, stderr and the output tree), stored as an
artifact and listed first in the result descriptor, followed by stdout and stderr.

Blobs (section 5): `blob/has`, `blob/put` (append to `tmp/<hash>.part` only at the committed size,
whole slices, fsynced; the object is adopted, size and hash checked, when the bytes hash to the
name) and `blob/get` (at most one slice). A `.part` is truncated to whole slices at start. The empty
object is never uploaded (a `blob/put` carries at least 1 byte): `blob/has` for it stores it here and
answers present (DHCA-4).

Pairing (unit R9.3, `dhca/pairing.py`): with `pairing_file` set, `hera worker pair` arms this same
listener for at most 10 minutes. While armed, new connections use `pairing_tls_context` (no client
certificate asked for, because the coordinator is not known yet) and reach only the pairing route:
POST to the configured path, one pair message of at most `pairing.MAX_PAIR_BYTES`, nothing else
served. The right one-time code pins the certificate in the message and switches the listener back
to the checks above with it; 3 wrong codes, expiry or success end the mode. The coordinator checks
this worker's certificate against the pasted fingerprint before it sends a byte (gateway worker path).

Tier 2 (unit W4.8, `worker/serve.py`): with `mode = "serve"` this listener also answers
`POST /v1/chat/completions` (`serve.SERVE_PATH`), after the same mutual-TLS and pin checks, with a
`Content-Length` of at most `serve.MAX_SERVE_REQUEST_BYTES`. The body goes to `serve.Forwarder`, which
forwards only the chat-completions subset to the model server on 127.0.0.1 through
`hera.modelhost.loopback_post`; this module opens no client connection itself. The modes are
exclusive (DHCA-v2 section 6): a `serve` worker refuses every `offer` (`wrong_mode`) and answers no
other job or blob request (409); a `jobs` worker has no chat route (404) and takes no serve settings.

Mirror mode (DACP): with `mode = "mirror"` the worker stores and serves blobs (`probe`, `blob/*`) and refuses
every `offer` (`wrong_mode`); it never starts a job thread and takes no serve settings.

Not here yet: the signed job token (SEC.2), cancelling a running job and cleaning up outputs
orphaned by a late fence (a later sandbox unit)."""
from __future__ import annotations

import argparse
import dataclasses
import hashlib
import hmac
import http.server
import ipaddress
import json
import os
import signal
import socketserver
import ssl
import stat
import sys
import tempfile
import threading
import time
from typing import Callable

from .. import sandbox
from ..artifacts.store import ArtifactCorrupt, ArtifactNotFound, LocalArtifactStore, check_id
from ..dhca import pairing as PR
from ..dhca import protocol as P
from ..dhca.leases import WEv, WState
from ..inference import InferenceRefused, parse_job_spec
from . import serve as SV
from .runtime import LeaseSlot, LocalWorkerRuntime, _check_argv, _check_limits

WORKER_PROGRAM_VERSION = "1"
CAPABILITY_SCHEMA_VERSION = 1
DEFAULT_PATH = "/v1/dhca"
DEFAULT_WALL_S = 300                       # sandbox.Limits default
MAX_REQUEST_BYTES = P.REPLY_CAP_BYTES + 1 + P.SLICE_BYTES
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_HEX64 = frozenset("0123456789abcdef")
_EMPTY = hashlib.sha256(b"").hexdigest()   # the empty object: its name gives its bytes, so it is never uploaded

# runtime reasons -> PollReply reasons
_POLL_REASON = {"timeout": "timeout", "sandbox_error": "sandbox_error", "internal": "internal",
                "sandbox_unavailable": "sandbox_error", "hash_mismatch": "hash_mismatch",
                "input_missing": "input_missing"}


def _wall_ms() -> int:
    return time.time_ns() // 1_000_000      # probe_time_ms only: audit, never a lease decision


# ================================================================ configuration

@dataclasses.dataclass(frozen=True)
class WorkerConfig:
    """Everything the worker program is told (a JSON object with these keys for `main`).

    `cert_file`/`key_file`: this worker's TLS certificate and key (PEM); the coordinator pins its
    fingerprint. `coordinator_cert`: the one coordinator's client certificate (PEM, exactly one
    certificate), the only trust anchor loaded. `coordinator_pin`: SHA-256 of that certificate (DER),
    64 lower-case hex; the file must match it or the worker refuses to start. `host`: an IPv4
    address literal to bind (never a name). `allow_unsandboxed`: tests only (D4: a worker refuses
    to start when the sandbox mechanism is `none`).

    Pairing (unit R9.3): `pairing_file` is the arm file `hera worker pair` writes on this machine
    (`<HERA_HOME>/worker-pairing.json`); empty means this worker is never paired that way. With it
    set, `coordinator_pin` may be empty: the pinned coordinator is then the certificate at
    `coordinator_cert`, which a successful pairing writes (before that, the worker serves nothing
    but pairing)."""
    worker_id: str
    host: str
    port: int
    cert_file: str
    key_file: str
    coordinator_cert: str
    coordinator_pin: str
    store_root: str
    workspace_root: str
    path: str = DEFAULT_PATH
    max_wall_s: int = 1800
    max_blob_bytes: int = 64 * 1024 ** 3
    handshake_timeout_s: float = 10.0
    request_timeout_s: float = 30.0
    mechanism: str | None = None
    allow_unsandboxed: bool = False
    pairing_file: str = ""
    mode: str = "jobs"
    serve_port: int = 0
    serve_model: str = ""
    serve_model_path: str = ""
    models_lock: str = ""
    serve_timeout_s: float = SV.DEFAULT_FORWARD_TIMEOUT_S
    serve_max_tokens: int = SV.DEFAULT_MAX_TOKENS
    train_enabled: bool = False
    train_backends: tuple = ()
    train_gpu: str = ""
    models_root: str = ""
    control_dir: str = ""

    def __post_init__(self) -> None:
        P.WORKER_ID.check(self.worker_id, "worker_id")
        try:
            addr = ipaddress.ip_address(self.host)
        except ValueError:
            raise ValueError("host must be an IP address literal (the worker resolves no name)") from None
        if addr.version != 4:
            raise ValueError("host must be an IPv4 address in v1")
        if type(self.port) is not int or not 0 <= self.port <= 65535:
            raise ValueError("port must be an integer in [0, 65535]")
        if self.coordinator_pin == "":
            if not self.pairing_file:
                raise ValueError("coordinator_pin must be 64 lower-case hex (it may be empty only when "
                                 "pairing_file is set: the worker is then paired by `hera worker pair`)")
        elif not _is_hex64(self.coordinator_pin):
            raise ValueError("coordinator_pin must be 64 lower-case hex")
        if not isinstance(self.pairing_file, str):
            raise ValueError("pairing_file must be a path or empty")
        if self.pairing_file and self.coordinator_pin:
            raise ValueError("with pairing_file set, leave coordinator_pin empty: pairing writes the "
                             "coordinator certificate, and its SHA-256 is the pin")
        if (type(self.path) is not str or not self.path.startswith("/") or len(self.path) > 256
                or any(c in self.path for c in "?#% \t\r\n")):
            raise ValueError("path must be a plain absolute path")
        for name in ("max_wall_s", "max_blob_bytes"):
            v = getattr(self, name)
            if type(v) is not int or v <= 0:
                raise ValueError(f"{name} must be a positive integer")
        if self.max_wall_s > 24 * 3600:
            raise ValueError("max_wall_s must be at most one day")
        for name in ("handshake_timeout_s", "request_timeout_s"):
            v = getattr(self, name)
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 < v <= 3600:
                raise ValueError(f"{name} must be a positive number of seconds")
        for name in ("cert_file", "key_file", "coordinator_cert", "store_root", "workspace_root"):
            if not isinstance(getattr(self, name), str) or not getattr(self, name):
                raise ValueError(f"{name} must be a path")
        if type(self.allow_unsandboxed) is not bool:
            raise ValueError("allow_unsandboxed must be a boolean")
        if type(self.train_enabled) is not bool:
            raise ValueError("train_enabled must be a boolean")
        if not isinstance(self.train_backends, (tuple, list)) or any(
                backend not in ("mlx", "torch", "fake") for backend in self.train_backends):
            raise ValueError("train_backends must contain only mlx, torch or fake")
        object.__setattr__(self, "train_backends", tuple(self.train_backends))
        if not isinstance(self.train_gpu, str) or (self.train_gpu and self.train_gpu not in sandbox.GPU_MODES):
            raise ValueError("train_gpu is not supported by this worker")
        if not isinstance(self.models_root, str) or not isinstance(self.control_dir, str):
            raise ValueError("models_root and control_dir must be paths or empty")
        if self.train_enabled:
            if self.mode != "jobs" or not self.train_backends or not self.models_root or not self.control_dir:
                raise ValueError("training requires jobs mode, backends, models_root and control_dir")
        elif self.train_backends or self.train_gpu or self.models_root or self.control_dir:
            raise ValueError("train settings require train_enabled")
        if self.mode not in ("jobs", "serve", "mirror"):
            raise ValueError('mode must be "jobs", "serve" or "mirror" (one per worker in v1)')
        if self.mode == "serve":
            serve_settings(self)                          # raises on a bad serve setting
            if self.path == SV.SERVE_PATH:
                raise ValueError(f"path must not be {SV.SERVE_PATH} (the serve route)")
        elif (self.serve_port, self.serve_model, self.serve_model_path, self.models_lock,
              self.serve_timeout_s, self.serve_max_tokens) != (0, "", "", "", SV.DEFAULT_FORWARD_TIMEOUT_S,
                                                               SV.DEFAULT_MAX_TOKENS):
            raise ValueError('serve settings need mode = "serve"; jobs, serve and mirror are exclusive per worker')


def serve_settings(cfg: WorkerConfig) -> SV.ServeSettings:
    """The serve-mode keys of `cfg`, validated (ValueError names the key)."""
    return SV.ServeSettings(port=cfg.serve_port, model=cfg.serve_model, model_path=cfg.serve_model_path,
                            lock=cfg.models_lock, timeout_s=cfg.serve_timeout_s, max_tokens=cfg.serve_max_tokens)


def load_config(path: str) -> WorkerConfig:
    with open(path, encoding="utf-8") as f:
        obj = json.load(f)
    if not isinstance(obj, dict):
        raise ValueError("worker config must be a JSON object")
    known = {f.name for f in dataclasses.fields(WorkerConfig)}
    unknown = set(obj) - known
    if unknown:
        raise ValueError(f"unknown worker config keys: {sorted(unknown)}")
    return WorkerConfig(**obj)


def _is_hex64(v: object) -> bool:
    return isinstance(v, str) and len(v) == 64 and set(v) <= _HEX64


def _single_certificate_der(pem_path: str) -> bytes:
    with open(pem_path, encoding="ascii") as f:
        text = f.read()
    if text.count("-----BEGIN CERTIFICATE-----") != 1:
        raise ValueError("coordinator_cert must hold exactly one certificate")
    return ssl.PEM_cert_to_DER_cert(text.strip())


def pinned_certificate_der(pem_path: str, pin: str) -> bytes:
    """DER of the single certificate in `pem_path`; refuses unless it hashes to `pin`."""
    der = _single_certificate_der(pem_path)
    if not hmac.compare_digest(hashlib.sha256(der).hexdigest(), pin):
        raise ValueError("coordinator certificate does not match coordinator_pin")
    return der


def coordinator_pin_of(cfg: WorkerConfig) -> str | None:
    """The pin this worker serves: `coordinator_pin` (the file must match it), or with an empty
    `coordinator_pin` the SHA-256 of the certificate pairing wrote at `coordinator_cert`; None when
    such a worker is not paired yet (no file)."""
    if cfg.coordinator_pin:
        pinned_certificate_der(cfg.coordinator_cert, cfg.coordinator_pin)
        return cfg.coordinator_pin
    if not os.path.lexists(cfg.coordinator_cert):
        return None
    check_private_file(cfg.coordinator_cert, "coordinator_cert", writable_only=True)
    return hashlib.sha256(_single_certificate_der(cfg.coordinator_cert)).hexdigest()


def check_private_file(path: str, what: str, *, writable_only: bool = False) -> None:
    """Refuse `path` unless it is a regular file (not a link) owned by this account that no one
    else can write (and, unless `writable_only`, read). Where ownership cannot be checked (no
    `os.geteuid`, such as native Windows) it is refused too: pairing trusts these files."""
    if not hasattr(os, "geteuid"):
        raise ValueError(f"{what}: this system cannot check who owns the file, so pairing is not supported here")
    # Open without following a final link and check what was opened (fstat of the descriptor), so the
    # file checked is the file named, not whatever a path lookup finds a moment later. O_NONBLOCK: a
    # FIFO planted at the path is not waited on.
    flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        if os.path.islink(path):                     # O_NOFOLLOW refused a link (ELOOP; EMLINK on FreeBSD)
            raise ValueError(f"{what} must be a plain file, not a link") from None
        raise
    try:
        st = os.fstat(fd)
    finally:
        os.close(fd)
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"{what} must be a plain file, not a link")
    if st.st_uid != os.geteuid():
        raise ValueError(f"{what} must belong to this account")
    if st.st_mode & (0o022 if writable_only else 0o077):
        mode = "644 or 600" if writable_only else "600"
        raise ValueError(f"{what} must not be {'writable' if writable_only else 'readable or writable'} "
                         f"by other users (chmod {mode})")


def _client_auth_context(cfg: WorkerConfig) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.num_tickets = 0
    ctx.load_cert_chain(cfg.cert_file, cfg.key_file)
    ctx.load_verify_locations(cafile=cfg.coordinator_cert)
    return ctx


def server_tls_context(cfg: WorkerConfig) -> ssl.SSLContext:
    """D2, server side: TLS 1.3, this worker's certificate, a client certificate required and
    verified against the one pinned coordinator certificate; no session tickets, so every
    connection presents its certificate afresh. The pin itself is compared after the handshake."""
    if coordinator_pin_of(cfg) is None:
        raise ValueError("this worker is not paired yet: no coordinator certificate")
    return _client_auth_context(cfg)


def pairing_tls_context(cfg: WorkerConfig) -> ssl.SSLContext:
    """Pairing mode only (R9.3): TLS 1.3 with this worker's certificate and NO client certificate
    request, because the coordinator is not known yet; its identity arrives in the pair message,
    which only the holder of the one-time code can make count. The coordinator side checks this
    worker's certificate against the pasted fingerprint before it sends a byte."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.verify_mode = ssl.CERT_NONE
    ctx.num_tickets = 0
    ctx.load_cert_chain(cfg.cert_file, cfg.key_file)
    return ctx


# ================================================================ probe

def local_probe(worker_id: str, mechanism: str, *, sandbox_ok: bool,
                wall_ms: Callable[[], int] = _wall_ms, mode: str = "jobs") -> P.ProbeReply:
    """A minimal capability record (section 3): a claim, used for scheduling only. GPUs and
    runtimes are not probed here (W4.4b); trust fields never appear."""
    os_name = {"linux": "linux", "darwin": "darwin"}.get(sys.platform)
    machine = os.uname().machine.lower() if hasattr(os, "uname") else ""
    arch = {"x86_64": "x86_64", "amd64": "x86_64", "arm64": "arm64", "aarch64": "arm64"}.get(machine)
    if os_name is None or arch is None:
        raise ValueError("a worker runs on Linux (or WSL2) or macOS, x86_64 or arm64")

    def pages(name: str) -> int:
        try:
            return max(0, int(os.sysconf(name)) * int(os.sysconf("SC_PAGE_SIZE")))
        except (ValueError, OSError, AttributeError):
            return 0
    body = {"worker_id": worker_id, "schema_version": CAPABILITY_SCHEMA_VERSION,
            "protocol_version": P.PROTOCOL_VERSION, "worker_program_version": WORKER_PROGRAM_VERSION,
            "os": os_name, "arch": arch, "sandbox_mechanism": mechanism, "sandbox_ok": sandbox_ok,
            "cpu_cores": max(1, min(4096, os.cpu_count() or 1)), "total_ram_bytes": pages("SC_PHYS_PAGES"),
            "free_ram_bytes_at_probe": pages("SC_AVPHYS_PAGES"), "backends": ("cpu",), "gpus": (),
            "runtimes": (), "mode": mode, "max_concurrent": 1}
    digest = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return P.ProbeReply(probe_time_ms=wall_ms(), probe_hash=digest, **body)


# ================================================================ the service (transport-free)

class WorkerService:
    """Answers one decoded request at a time. `handle(body) -> (http_status, reply_body)`.

    Every lease change goes through the `LeaseSlot` (`dhca.leases.worker_step`). `_lock` guards the
    job thread and its outcome; a job thread only takes it to store its outcome."""

    def __init__(self, *, worker_id: str, store: LocalArtifactStore, runtime: LocalWorkerRuntime,
                 slot: LeaseSlot, max_wall_s: int, max_blob_bytes: int,
                 probe: Callable[[], P.ProbeReply], mode: str = "jobs",
                 train_enabled: bool = False, train_backends: tuple = (), train_gpu: str = "",
                 models_root: str = "", control_dir: str = "",
                 eligible: Callable[[], bool] = lambda: True,
                 clear_control_on_start: bool = True) -> None:
        if runtime.lease is not slot:
            raise ValueError("the runtime must run under the service's lease slot")
        if mode not in ("jobs", "serve", "mirror"):
            raise ValueError('mode must be "jobs", "serve" or "mirror"')
        self.mode = mode
        self.train_enabled = train_enabled
        self.train_backends = tuple(train_backends)
        self.train_gpu = train_gpu
        self.models_root = models_root
        self.control_dir = control_dir
        self.eligible = eligible
        self._control_lock = threading.Lock()
        if control_dir:
            os.makedirs(control_dir, mode=0o700, exist_ok=True)
            if clear_control_on_start:
                self.set_control("")
        self.worker_id = worker_id
        self.store = store
        self.runtime = runtime
        self.slot = slot
        self.max_wall_s = max_wall_s
        self.max_blob_bytes = max_blob_bytes
        self._probe = probe
        self._lock = threading.Lock()
        self._job: threading.Thread | None = None
        self._job_token: tuple[str, int, str] | None = None
        self._outcome: tuple[tuple[str, int, str], dict] | None = None
        self._hashers: dict[str, tuple[int, "hashlib._Hash"]] = {}
        self.handled = 0                    # requests that reached the codec (tests)
        for entry in os.scandir(self.store.tmp_dir):
            if entry.name.endswith(".part") and _is_hex64(entry.name[:-5]):
                self._committed(entry.name[:-5])          # truncate to whole slices (restart)

    def set_control(self, state: str) -> None:
        if state not in ("", "yield", "throttle"):
            raise ValueError("unknown control state")
        if not self.control_dir:
            raise ValueError("control_dir is not configured")
        with self._control_lock:
            for name in ("yield", "throttle"):
                path = os.path.join(self.control_dir, name)
                if name == state:
                    try:
                        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    except FileExistsError:
                        continue
                    os.close(fd)
                else:
                    try:
                        os.unlink(path)
                    except FileNotFoundError:
                        pass

    # -- entry point ------------------------------------------------------------------------------
    def handle(self, body: bytes) -> tuple[int, bytes]:
        self.handled += 1
        try:
            msg, data = P.unframe(body)
        except P.ProtocolError:
            return 400, b""
        if msg.KIND not in P.REQUEST_KINDS:
            return 400, b""
        if self.mode == "serve" and msg.KIND not in ("probe", "offer"):
            return 409, b""                              # a serve worker holds no jobs and no blobs
        reply, out = getattr(self, "_on_" + msg.KIND.replace("/", "_"))(msg, data)
        return 200, P.frame(P.encode(reply), out)

    # -- probe ------------------------------------------------------------------------------------
    def _on_probe(self, msg: P.ProbeRequest, _data: bytes):
        return self._probe(), b""

    # -- jobs -------------------------------------------------------------------------------------
    def job_running(self) -> bool:
        """True while a `LocalWorkerRuntime.run` started here has not returned."""
        with self._lock:
            return self._job is not None and self._job.is_alive()

    def lease_held(self) -> bool:
        """True while a job runs here, or a lease is live (running, or done/failed and not yet
        collected or released). Expired leases are fenced first, by the worker's own clock."""
        if self.job_running():
            return True
        self.slot.apply(WEv.TICK)
        return self.slot.lease.state in (WState.RUNNING, WState.DONE, WState.FAILED)

    def wait_idle(self, timeout: float | None = None) -> bool:
        with self._lock:
            job = self._job
        if job is not None:
            job.join(timeout)
        return not self.job_running()

    def _plan(self, spec_hash: str):
        """(argv, tree, limits) for an acceptable command job spec, else a refusal reason."""
        try:
            spec = parse_job_spec(self.store.get(spec_hash))
            if spec.workload == "train":
                if not self.train_enabled or spec.params["backend"] not in self.train_backends or spec.requires:
                    return "unsupported"
                wall = spec.limits["wall_s"]
                if type(wall) is not int or wall > self.max_wall_s:
                    return "unsupported"
                if spec.params["entry"] == "train" and not self.eligible():
                    return "busy"
                model_dir = None
                if not (spec.params["entry"] == "tokenize" and spec.params["backend"] == "fake"):
                    model_hash = check_id(spec.model_ref[7:])
                    model_dir = os.path.join(self.models_root, model_hash)
                    if not os.path.isdir(model_dir):
                        if not self.store.has(model_hash):
                            return "unsupported"
                        os.makedirs(self.models_root, mode=0o700, exist_ok=True)
                        with tempfile.TemporaryDirectory(prefix=".hera-model-", dir=self.models_root) as temp:
                            staged = os.path.join(temp, "model")
                            self.store.materialize(model_hash, staged)
                            os.rename(staged, model_dir)
                argv = [sys.executable, "-m", "hera.dacp.trainer", "--entry", spec.params["entry"],
                        "--backend", spec.params["backend"]]
                if model_dir:
                    argv += ["--model-dir", model_dir]
                argv += ["--control-dir", self.control_dir]
                limits_obj = sandbox.Limits(wall_s=wall, cpu_s=min(wall * (os.cpu_count() or 1), 2**31 - 1),
                                            memory_mb=None, max_procs=512, max_output_bytes=2_000_000,
                                            max_file_mb=4096)
                read_only = [os.path.dirname(os.path.realpath(sandbox.__file__)), self.control_dir]
                if model_dir:
                    read_only.append(model_dir)
                gpu = None if spec.params["backend"] == "fake" else self.train_gpu or None
                return argv, spec.inputs[0], None, limits_obj, read_only, gpu
            if spec.workload != "command" or spec.params["env"] or spec.requires:
                return "unsupported"
            limits = dict(spec.limits)
            wall = limits.get("wall_s", min(DEFAULT_WALL_S, self.max_wall_s))
            if type(wall) is not int or wall > self.max_wall_s:      # capped at offer acceptance
                return "unsupported"
            limits["wall_s"] = wall
            argv = list(spec.params["argv"])
            _check_argv(argv)
            _check_limits(limits)
            check_id(spec.inputs[0])
        except (ArtifactNotFound, ArtifactCorrupt, InferenceRefused, OSError, ValueError,
                TypeError, IndexError, KeyError, RecursionError):
            return "unsupported"                         # never a dropped connection (W4.4b review)
        return argv, spec.inputs[0], limits, None, (), None

    def _on_offer(self, msg: P.OfferRequest, _data: bytes):
        def reply(status: str, reason: str = "none") -> P.OfferReply:
            return P.OfferReply(job_id=msg.job_id, epoch=msg.epoch, status=status, reason=reason)
        if self.mode == "mirror":
            return reply("refused", "wrong_mode"), b""    # a mirror stores blobs and runs nothing
        if msg.worker_id != self.worker_id:
            return reply("refused", "unsupported"), b""
        if self.mode != "jobs":
            return reply("refused", "wrong_mode"), b""    # jobs and serve are exclusive per worker
        if self.runtime.mechanism == "none" and not self.runtime.allow_unsandboxed:
            return reply("refused", "sandbox_unavailable"), b""
        token = (msg.job_id, msg.epoch, msg.lease_nonce)
        offer = dict(job_id=msg.job_id, epoch=msg.epoch, lease_nonce=msg.lease_nonce, ttl_ms=msg.ttl_ms)
        with self._lock:
            if self._job is not None and self._job.is_alive():
                lease = self.slot.lease
                if (lease.state is WState.RUNNING
                        and (lease.job_id, lease.epoch, lease.lease_nonce) == token):
                    step = self.slot.apply(WEv.OFFER, **offer)   # duplicate of the live offer
                    if step.reply == "accepted" and "start_job" not in step.actions:
                        return reply("accepted"), b""
                return reply("busy"), b""                # the previous run has not returned
            plan = self._plan(msg.job_spec_hash)
            if isinstance(plan, str):
                if plan == "busy":
                    return reply("busy"), b""
                return reply("refused", plan), b""
            step = self.slot.apply(WEv.OFFER, **offer)
            if step.reply == "accepted":
                if "start_job" in step.actions:
                    self._outcome = None
                    self._job_token = token
                    self._job = threading.Thread(target=self._run_job, args=(token, *plan),
                                                 name="hera-worker-job", daemon=True)
                    self._job.start()
                return reply("accepted"), b""
            if step.reply == "busy":
                return reply("busy"), b""
            return reply("refused", "stale_epoch"), b""

    def _run_job(self, token, argv, tree, limits, limits_obj=None, read_only=(), gpu=None) -> None:
        assert self.mode == "jobs", "only a jobs worker runs a job"
        try:
            if limits_obj is None:
                result = self.runtime.run(argv, cwd_artifact=tree, limits=limits)
            else:
                result = self.runtime.run(argv, cwd_artifact=tree, limits=limits, limits_obj=limits_obj,
                                          read_only=read_only, gpu=gpu)
        except Exception:                                # never leave the slot RUNNING
            self.slot.finish(token, ok=False)
            result = {"status": "failed", "reason": "internal"}
        if result.get("status") == "ok":
            try:
                record = json.dumps({"exit": result["exit_code"], "stderr": result["stderr_hash"],
                                     "stdout": result["stdout_hash"], "timed_out": result["timed_out"],
                                     "tree": result["output_manifest_hash"], "truncated": result["truncated"]},
                                    sort_keys=True, separators=(",", ":")).encode("ascii")
                result = dict(result, record_hash=self.store.put(record), record_size=len(record))
                if limits_obj is not None:
                    paths = ("out/delta.hdt", "out/receipt.json", "out/preflight.json",
                             "out/eval-report.json", "out/tokens.tok")
                    by_path = {entry["path"]: entry for entry in result["outputs"]}
                    result["workload"] = "train"
                    result["extra_outputs"] = [{"hash": by_path[p]["hash"], "size": by_path[p]["size"]}
                                               for p in paths if p in by_path]
            except (OSError, ValueError, TypeError):
                result = dict(result, status="failed", reason="internal")
        with self._lock:
            self._outcome = (token, result)

    def _outcome_for(self, token) -> dict | None:
        with self._lock:
            if self._outcome is not None and self._outcome[0] == token:
                return self._outcome[1]
            return None

    def _epoch_for(self, job_id: str, epoch: int, current: bool) -> int:
        return epoch if current else self.slot.lease.highest(job_id)

    def _on_poll(self, msg: P.PollRequest, _data: bytes):
        token = (msg.job_id, msg.epoch, msg.lease_nonce)
        step = self.slot.apply(WEv.POLL, job_id=msg.job_id, epoch=msg.epoch, lease_nonce=msg.lease_nonce)
        status, reason = step.reply, "none"
        if status in ("done", "failed"):
            out = self._outcome_for(token)
            if out is None:
                status = "running"                       # finished, outcome not stored yet
            elif out.get("status") == "ok":
                status = "done"
            else:
                status, reason = "failed", _POLL_REASON.get(out.get("reason"), "internal")
        epoch = 0 if status == "unknown_job" else self._epoch_for(msg.job_id, msg.epoch, status != "fenced")
        return P.PollReply(job_id=msg.job_id, epoch=epoch, status=status, reason=reason), b""

    def _on_result(self, msg: P.ResultRequest, _data: bytes):
        token = (msg.job_id, msg.epoch, msg.lease_nonce)
        step = self.slot.apply(WEv.RESULT, job_id=msg.job_id, epoch=msg.epoch, lease_nonce=msg.lease_nonce)
        status = step.reply
        epoch = 0 if status == "unknown_job" else msg.epoch
        if status != "ok":
            return P.ResultReply(job_id=msg.job_id, epoch=epoch, status=status, exit_code=0), b""
        out = self._outcome_for(token)
        if out is None:
            return P.ResultReply(job_id=msg.job_id, epoch=epoch, status="not_done", exit_code=0), b""
        if out.get("status") != "ok":                    # the output record could not be stored
            return P.ResultReply(job_id=msg.job_id, epoch=epoch, status="fenced", exit_code=0), b""
        entries, seen = [], set()
        for h in (out["record_hash"], out["stdout_hash"], out["stderr_hash"]):
            if out.get("workload") == "train" or h not in seen:
                seen.add(h)
                entries.append(P.OutputEntry(hash=h, size=self._size(h)))
        if out.get("workload") == "train":
            entries.extend(P.OutputEntry(**item) for item in out["extra_outputs"])
        code = out["exit_code"] if type(out["exit_code"]) is int else -1
        return P.ResultReply(job_id=msg.job_id, epoch=epoch, status="ok", exit_code=code,
                             output_manifest_hash=out["output_manifest_hash"], outputs=tuple(entries)), b""

    def _on_release(self, msg: P.ReleaseRequest, _data: bytes):
        token = (msg.job_id, msg.epoch, msg.lease_nonce)
        step = self.slot.apply(WEv.RELEASE, job_id=msg.job_id, epoch=msg.epoch, lease_nonce=msg.lease_nonce)
        released = step.reply == "released"
        if released:
            with self._lock:
                if self._outcome is not None and self._outcome[0] == token:
                    self._outcome = None
        epoch = self._epoch_for(msg.job_id, msg.epoch, released)
        return P.ReleaseReply(job_id=msg.job_id, epoch=epoch, released=released), b""

    # -- blobs ------------------------------------------------------------------------------------
    def _part(self, h: str):
        return self.store.tmp_dir / f"{check_id(h)}.part"

    def _size(self, h: str) -> int:
        return os.lstat(self.store.object_path(h)).st_size

    def _committed(self, h: str) -> int:
        """Size of `tmp/<h>.part` cut down to whole slices (a torn last slice is dropped)."""
        p = self._part(h)
        try:
            st = os.lstat(p)
        except FileNotFoundError:
            return 0
        if not stat.S_ISREG(st.st_mode):
            raise OSError("partial upload is not a regular file")
        whole = st.st_size - st.st_size % P.SLICE_BYTES
        if whole != st.st_size:
            fd = os.open(p, os.O_WRONLY | _NOFOLLOW | _CLOEXEC)
            try:
                os.ftruncate(fd, whole)
                os.fsync(fd)
            finally:
                os.close(fd)
            self._hashers.pop(h, None)
        return whole

    def _hasher(self, h: str, committed: int):
        known = self._hashers.get(h)
        if known is not None and known[0] == committed:
            return known[1]
        digest = hashlib.sha256()
        if committed:
            fd = os.open(self._part(h), os.O_RDONLY | _NOFOLLOW | _CLOEXEC)
            try:
                left = committed
                while left:
                    block = os.read(fd, min(P.SLICE_BYTES, left))
                    if not block:
                        raise OSError("partial upload shrank")
                    digest.update(block)
                    left -= len(block)
            finally:
                os.close(fd)
        if len(self._hashers) >= 16:
            self._hashers.clear()
        self._hashers[h] = (committed, digest)
        return digest

    def _adopt_leftover(self, h: str) -> None:
        """A crash between the last slice's fsync and adoption leaves a complete `.part` of whole
        slices; it can never be resumed (committed == size), so adopt it now (or drop it if bad)."""
        try:
            committed = self._committed(h)
            if not committed or self._hasher(h, committed).hexdigest() != h:
                return
        except OSError:
            return
        self._hashers.pop(h, None)
        try:
            self.store.adopt_part(h, committed)
        except (ArtifactCorrupt, ArtifactNotFound, ValueError, OSError):
            self._drop_part(h)

    def _make_empty(self) -> None:
        """Store the empty object. No `blob/put` can carry it, so the coordinator only asks `blob/has`
        for it (its own `download` makes it the same way). If the store cannot write it, `blob/has`
        answers absent and the coordinator does not offer the job to this worker."""
        try:
            self.store.put(b"")
        except OSError:
            pass

    def _on_blob_has(self, msg: P.BlobHasRequest, _data: bytes):
        h = msg.hash
        if not self.store.has(h):
            self._adopt_leftover(h)
        if h == _EMPTY and not self.store.has(h):
            self._make_empty()
        if self.store.has(h):
            return P.BlobHasReply(hash=h, present=True, size=self._size(h), committed=0), b""
        try:
            committed = self._committed(h)
        except OSError:
            committed = 0
        return P.BlobHasReply(hash=h, present=False, size=0, committed=committed), b""

    def _on_blob_put(self, msg: P.BlobPutRequest, data: bytes):
        h = msg.hash

        def reply(status: str, committed: int) -> tuple:
            return P.BlobPutReply(hash=h, status=status, committed=committed), b""
        if not self.store.has(h):
            self._adopt_leftover(h)
        if self.store.has(h):
            return reply("ok", 0)                        # already stored: nothing partial
        try:
            committed = self._committed(h)
        except OSError:
            return reply("refused", 0)
        if msg.offset != committed:
            return reply("bad_offset", committed)
        if committed + msg.length > self.max_blob_bytes:
            return reply("refused", committed)
        try:
            candidate = self._hasher(h, committed).copy()
        except OSError:
            return reply("refused", committed)
        candidate.update(data)
        complete = candidate.hexdigest() == h
        if msg.length < P.SLICE_BYTES and not complete:
            return reply("bad_slice", committed)         # a short slice must be the last one
        fd = os.open(self._part(h), os.O_WRONLY | os.O_CREAT | os.O_APPEND | _NOFOLLOW | _CLOEXEC, 0o600)
        try:
            try:
                view = memoryview(data)
                while view:
                    view = view[os.write(fd, view):]
                os.fsync(fd)
            except OSError:
                os.ftruncate(fd, committed)
                self._hashers.pop(h, None)
                return reply("refused", committed)
        finally:
            os.close(fd)
        size = committed + msg.length
        self._hashers[h] = (size, candidate)
        if not complete:
            return reply("ok", size)
        self._hashers.pop(h, None)
        try:
            self.store.adopt_part(h, size)
        except (ArtifactCorrupt, ArtifactNotFound, ValueError, OSError):
            self._drop_part(h)                           # W4.5 review: nothing partial is left behind
            return reply("bad_slice", 0)
        return reply("ok", 0)

    def _drop_part(self, h: str) -> None:
        """Delete `tmp/<h>.part` after a failed adoption, so the next upload starts at 0."""
        self._hashers.pop(h, None)
        try:
            os.unlink(self._part(h))
        except FileNotFoundError:
            pass
        except OSError:
            pass                                         # `_committed` refuses a non-regular one later

    def _on_blob_get(self, msg: P.BlobGetRequest, _data: bytes):
        h = msg.hash

        def refuse(status: str) -> tuple:
            return P.BlobGetReply(hash=h, offset=msg.offset, length=0, status=status), b""
        try:
            fd = os.open(self.store.object_path(h), os.O_RDONLY | _NOFOLLOW | _CLOEXEC)
        except OSError:
            return refuse("absent")
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                return refuse("absent")
            if msg.offset >= st.st_size:
                return refuse("bad_offset")
            n = min(msg.length, st.st_size - msg.offset)
            chunks, got = [], 0
            while got < n:
                block = os.pread(fd, n - got, msg.offset + got)
                if not block:
                    return refuse("absent")
                chunks.append(block)
                got += len(block)
        finally:
            os.close(fd)
        out = b"".join(chunks)
        return P.BlobGetReply(hash=h, offset=msg.offset, length=n, status="ok",
                              slice_sha256=hashlib.sha256(out).hexdigest()), out


# ================================================================ HTTP over mutual TLS

class _CountingReader:
    """The handler's input stream, counting every byte read after the TLS handshake (tests assert
    that a coordinator which refused this worker's certificate sent nothing)."""

    def __init__(self, f, server) -> None:
        self._f, self._server = f, server

    def read(self, n=-1):
        b = self._f.read(n)
        self._server.bytes_received += len(b)
        return b

    def readline(self, limit=-1):
        b = self._f.readline(limit)
        self._server.bytes_received += len(b)
        return b

    def __getattr__(self, name):
        return getattr(self._f, name)


class _Handler(http.server.BaseHTTPRequestHandler):
    """One POST per connection; replies carry no HTML and no software version."""
    server_version = "hera-worker/1"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    def setup(self) -> None:
        super().setup()
        self.rfile = _CountingReader(self.rfile, self.server)

    def log_message(self, format, *args) -> None:       # no request lines or addresses in logs
        pass

    def send_error(self, code, message=None, explain=None) -> None:
        self._reply(code, b"")

    def _reply(self, code: int, body: bytes, content_type: str = "application/octet-stream") -> None:
        self.close_connection = True
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _read_body(self, cap: int, max_digits: int) -> bytes | None:
        """The request body, or None after replying: 400 for a chunked body, 411 unless there is
        exactly one plain ASCII-digit `Content-Length` (W4.4b review: a non-ASCII digit used to drop the
        connection), 413 over `cap` (dropped unread)."""
        if self.headers.get("Transfer-Encoding") is not None:
            self._reply(400, b"")
            return None
        lengths = self.headers.get_all("Content-Length") or []
        value = lengths[0].strip() if len(lengths) == 1 and isinstance(lengths[0], str) else ""
        if not value or not value.isascii() or not value.isdigit() or len(value) > max_digits:
            self._reply(411, b"")
            return None
        n = int(value)
        if n > cap:
            self._reply(413, b"")                      # oversize: dropped unread
            return None
        body = self.rfile.read(n)
        if len(body) != n:
            self.close_connection = True
            return None
        return body

    def do_POST(self) -> None:
        if self.server.is_pairing_connection(self.request):
            return self._pair_post()
        if self.server.forwarder is not None and self.path == SV.SERVE_PATH:
            return self._serve_post()
        if self.path != self.server.dhca_path:
            return self._reply(404, b"")
        body = self._read_body(MAX_REQUEST_BYTES, 12)
        if body is None:
            return None
        status, out = self.server.service.handle(body)
        self._reply(status, out)

    def _serve_post(self) -> None:
        """Tier 2 (W4.8): one chat request, forwarded by `serve.Forwarder` to 127.0.0.1 only."""
        body = self._read_body(SV.MAX_SERVE_REQUEST_BYTES, 12)
        if body is None:
            return None
        status, out = self.server.forwarder.handle(body)
        self._reply(status, out, content_type="application/json")

    def _pair_post(self) -> None:
        """The pairing route (R9.3): only on a connection accepted in pairing mode, only the one
        pair message, at most `pairing.MAX_PAIR_BYTES`; it reaches nothing but `_Pairing.attempt`."""
        if self.path != self.server.dhca_path:
            return self._reply(404, b"")
        body = self._read_body(PR.MAX_PAIR_BYTES, 6)
        if body is None:
            return None
        status, out = self.server.pair(body)
        self._reply(status, out)


class _DeadlineSSLSocket(ssl.SSLSocket):
    """A TLS connection whose receives share one absolute deadline (`_hera_deadline`, set in
    `verify_request` once the handshake passed). A socket timeout alone restarts on every receive, so
    a peer dripping one byte at a time could hold this single-threaded listener for as long as it
    liked, the pairing window included (session B #57)."""

    def recv_into(self, buffer, nbytes=None, flags=0):
        deadline = getattr(self, "_hera_deadline", None)
        if deadline is not None:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError("request took too long")
            prev = self.gettimeout()
            self.settimeout(rem if prev is None else min(prev, rem))
            try:
                return super().recv_into(buffer, nbytes, flags)
            finally:
                self.settimeout(prev)        # the reply's sends keep the normal per-send timeout
        return super().recv_into(buffer, nbytes, flags)


class _MutualTLSServer(socketserver.TCPServer):
    """Single-threaded TCP server whose connections are TLS-wrapped, handshaken and pin-checked in
    `verify_request`, before socketserver builds any handler."""
    allow_reuse_address = True

    def __init__(self, address, service: WorkerService, context: ssl.SSLContext | None, pin: str | None,
                 path: str, handshake_timeout_s: float, request_timeout_s: float,
                 pairing: "_Pairing | None" = None, forwarder: SV.Forwarder | None = None) -> None:
        self.service, self.context, self.pin, self.dhca_path = service, context, pin, path
        self.forwarder = forwarder                      # serve mode only (W4.8); None in jobs mode
        self.handshake_timeout_s, self.request_timeout_s = handshake_timeout_s, request_timeout_s
        self.pairing = pairing
        self._pairing_conn = None                       # the one connection accepted in pairing mode
        self.rejected = 0                               # connections closed before any handler (tests)
        self.bytes_received = 0                         # bytes read by handlers after the handshake (tests)
        super().__init__(address, _Handler)

    def get_request(self):
        raw, addr = self.socket.accept()
        pairing = self.pairing is not None and self.pairing.armed()
        context = self.pairing.context if pairing else self.context
        if context is None:                             # not paired, and pairing mode is off
            raw.close()
            self.rejected += 1
            raise OSError("not paired")
        try:
            raw.settimeout(self.handshake_timeout_s)
            context.sslsocket_class = _DeadlineSSLSocket
            tls = context.wrap_socket(raw, server_side=True, do_handshake_on_connect=False)
        except Exception:
            raw.close()
            raise OSError("could not wrap connection") from None
        self._pairing_conn = tls if pairing else None
        return tls, addr

    def is_pairing_connection(self, request) -> bool:
        return self._pairing_conn is not None and request is self._pairing_conn

    def close_request(self, request) -> None:
        if request is self._pairing_conn:
            self._pairing_conn = None
        super().close_request(request)

    def service_actions(self) -> None:
        if self.pairing is not None:
            self.pairing.tick()

    def pair(self, body: bytes) -> tuple[int, bytes]:
        """One pair message (pairing route only). On the right code: pin the sent certificate,
        switch this listener to normal pinned mTLS with it, and end pairing mode."""
        status, out, pem = self.pairing.attempt(body)
        if pem is not None:
            try:
                pin, context = self.pairing.adopt(pem)        # disk changes only once this succeeded
                self.context, self.pin = context, pin
                _log(f"paired with a coordinator (certificate {pin[:12]}...); pinned mutual TLS from now on")
            except Exception as e:                      # the code is burned either way
                _log(f"pairing failed while storing the coordinator certificate: {type(e).__name__}")
                out = PR.encode_pair_reply("failed")
        return status, out

    def verify_request(self, request, client_address) -> bool:
        if self.is_pairing_connection(request):         # no client certificate is asked for in pairing mode
            try:
                request.do_handshake()
            except (OSError, ValueError):
                self.rejected += 1
                return False
            request.settimeout(self.request_timeout_s)
            request._hera_deadline = time.monotonic() + self.request_timeout_s
            return True
        try:
            request.do_handshake()
            der = request.getpeercert(binary_form=True)
        except (OSError, ValueError):                  # no or untrusted client certificate, not TLS
            self.rejected += 1
            return False
        if not der or not hmac.compare_digest(hashlib.sha256(der).hexdigest(), self.pin):
            self.rejected += 1
            return False
        request.settimeout(self.request_timeout_s)
        request._hera_deadline = time.monotonic() + self.request_timeout_s
        return True

    def handle_error(self, request, client_address) -> None:
        print(f"hera-worker: request failed: {sys.exc_info()[0].__name__}", file=sys.stderr)


def _log(text: str) -> None:
    """The listener's own notices (stderr). Never a code, a key or a full certificate."""
    print(f"hera-worker: {text}", file=sys.stderr, flush=True)


class _Pairing:
    """Pairing mode on this listener (unit R9.3, `hera/dhca/pairing.py`).

    `hera worker pair` writes `cfg.pairing_file` (the SHA-256 of a one-time code, an expiry and
    this worker's certificate fingerprint). `tick`, run by the listener between connections, takes
    it once: the file must be a regular file of this account that no one else can read or write,
    it is deleted on reading, and its fingerprint must be this listener's own certificate. While
    the code lives, every new connection gets `context` (no client certificate asked for) and may
    carry one pair message to the pairing route, and nothing else; normal requests wait. The mode
    ends after `pairing.TTL_S`, `pairing.MAX_TRIES` wrong codes, or the first right one."""

    def __init__(self, cfg: WorkerConfig, clock: Callable[[], float],
                 lease_held: Callable[[], bool] = lambda: False) -> None:
        self.cfg, self.clock, self.lease_held = cfg, clock, lease_held
        self.state: PR.PairingState | None = None
        with open(cfg.cert_file, encoding="ascii") as f:
            text = f.read()
        start = text.find("-----BEGIN CERTIFICATE-----")
        end = text.find("-----END CERTIFICATE-----", start)
        if start < 0 or end < 0:
            raise ValueError("cert_file holds no certificate")
        self.own_fingerprint = hashlib.sha256(
            ssl.PEM_cert_to_DER_cert(text[start:end + len("-----END CERTIFICATE-----")])).hexdigest()
        self.context = pairing_tls_context(cfg)

    def armed(self) -> bool:
        if self.state is not None and not self.state.is_open(self.clock()):
            _log(f"pairing mode ended: {self._why(self.state.ended)}")
            self.state = None
        return self.state is not None

    @staticmethod
    def _why(ended: str | None) -> str:
        return {"expired": "the code expired (10 minutes)", "locked": "3 wrong codes (locked)",
                "paired": "paired"}.get(ended or "", "closed")

    def tick(self) -> None:
        self.armed()
        path = self.cfg.pairing_file
        try:
            fd = os.open(path, os.O_RDONLY | _NOFOLLOW | _CLOEXEC | getattr(os, "O_NONBLOCK", 0))  # a FIFO is not waited on
        except FileNotFoundError:
            return
        except OSError:
            self._discard(path, "it is not a plain file")
            return
        problem = None
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                problem = "it is not a plain file"
            elif not hasattr(os, "geteuid"):
                problem = "this system cannot check who owns the file, so pairing is not supported here"
            elif st.st_uid != os.geteuid() or st.st_mode & 0o077:
                problem = "it must belong to this account and be readable by it only (mode 600)"
            elif self.lease_held():
                problem = ("a job from the paired coordinator is still running or not collected; pairing would "
                           "pause it. Run `hera worker pair` again when it has finished")
            data = os.read(fd, PR.MAX_ARM_BYTES + 1)
        except OSError:
            problem, data = "it could not be read", b""
        finally:
            os.close(fd)
        if not self._discard(path, problem):
            return
        try:
            code_sha256, expires_at, fingerprint = PR.decode_arm(data, self.clock())
        except PR.PairingError as e:
            _log(f"pairing file refused: {e}")
            return
        if not hmac.compare_digest(fingerprint, self.own_fingerprint):
            _log("pairing file refused: it names a different certificate than this listener's cert_file; "
                 "point cert_file and key_file at <HERA_HOME>/certs/worker.crt and worker.key")
            return
        self.state = PR.PairingState(code_sha256, expires_at)
        left = max(0, int(expires_at - self.clock()))
        _log(f"pairing mode on for {left} s (worker certificate {fingerprint[:12]}...); "
             "until it ends this listener answers only the pair message")

    def _discard(self, path: str, problem: str | None) -> bool:
        """Delete the arm file (a code arms the listener once). False if refused or not deleted."""
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        except OSError:
            _log("pairing file refused: it could not be deleted after reading")
            return False
        if problem is not None:
            _log(f"pairing file refused: {problem}")
            return False
        return True

    def attempt(self, body: bytes) -> tuple[int, bytes, str | None]:
        """(http status, reply, the coordinator certificate PEM on success). A body that is not a
        well-formed pair message is refused (400) before any code is compared."""
        try:
            code, pem, _der = PR.decode_pair_request(body)
        except PR.PairingError:
            return 400, b"", None
        if not self.armed():
            return 200, PR.encode_pair_reply("closed"), None
        result = self.state.attempt(code, self.clock())
        if result == "paired":
            self.state = None
            return 200, PR.encode_pair_reply("paired"), pem
        if result == "wrong_code":
            _log(f"pairing: a wrong code was sent ({self.state.tries_left} tries left)")
        else:
            _log(f"pairing mode ended: {self._why(result)}")
            self.state = None
        return 200, PR.encode_pair_reply(result), None

    def adopt(self, pem: str) -> tuple[str, ssl.SSLContext]:
        """Make `pem` the pinned coordinator: write it to a temporary file next to `coordinator_cert`,
        build and check the new TLS context and pin from it, and only then rename it over
        `coordinator_cert`. Returns (pin, context) for the caller to swap in. On any failure the
        temporary file is removed and the old certificate on disk is untouched."""
        der = PR.cert_der(pem)
        target = self.cfg.coordinator_cert
        tmp = target + ".pairing-tmp"
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW | _CLOEXEC, 0o644)
            try:
                with os.fdopen(fd, "wb") as f:
                    fd = -1
                    f.write(pem.encode("ascii"))
                    f.flush()
                    os.fsync(f.fileno())
            finally:
                if fd != -1:
                    os.close(fd)
            staged = dataclasses.replace(self.cfg, coordinator_cert=tmp)
            pin = coordinator_pin_of(staged)
            if pin != hashlib.sha256(der).hexdigest():
                raise ValueError("the staged coordinator certificate does not read back")
            context = _client_auth_context(staged)
            os.replace(tmp, target)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return pin, context


def _train_eligible(control_dir: str, now_s: float) -> bool:
    try:
        heartbeat = os.path.join(control_dir, "monitor")
        monitor = os.stat(heartbeat, follow_symlinks=False)
        if not stat.S_ISREG(monitor.st_mode) or abs(now_s - monitor.st_mtime) > 30:
            return False
        for flag in ("yield", "throttle"):
            try:
                os.lstat(os.path.join(control_dir, flag))
            except FileNotFoundError:
                continue
            return False
        # A publisher withdraws the previous heartbeat before touching the flags.
        current = os.stat(heartbeat, follow_symlinks=False)
        return (monitor.st_dev, monitor.st_ino, monitor.st_mtime_ns) == (
            current.st_dev, current.st_ino, current.st_mtime_ns)
    except OSError:
        return False


class WorkerServer:
    """The worker program: service + listener, built from a `WorkerConfig`."""

    def __init__(self, cfg: WorkerConfig, *, clock_ms: Callable[[], int] | None = None,
                 probe: Callable[[], P.ProbeReply] | None = None,
                 pair_clock: Callable[[], float] | None = None) -> None:
        mechanism = sandbox.detect_mechanism() if cfg.mechanism is None else cfg.mechanism
        if mechanism == "none" and not cfg.allow_unsandboxed:
            raise ValueError("no sandbox mechanism: a worker refuses to start (DHCA D4)")
        pin = coordinator_pin_of(cfg)
        context = _client_auth_context(cfg) if pin is not None else None
        pairing = None
        store = LocalArtifactStore(cfg.store_root)
        slot = LeaseSlot() if clock_ms is None else LeaseSlot(clock_ms)
        runtime = LocalWorkerRuntime(store, mechanism=mechanism, allow_unsandboxed=cfg.allow_unsandboxed,
                                     lease=slot, workspace_root=cfg.workspace_root)
        # serve mode: the served model must pass SEC.3 against this worker's models.lock first
        forwarder = SV.Forwarder(serve_settings(cfg)) if cfg.mode == "serve" else None
        if probe is None:
            def probe() -> P.ProbeReply:
                return local_probe(cfg.worker_id, mechanism, sandbox_ok=mechanism != "none", mode=cfg.mode)
        self.config = cfg
        self.forwarder = forwarder
        def eligible() -> bool:
            return not cfg.train_enabled or _train_eligible(cfg.control_dir, time.time())

        self.service = WorkerService(worker_id=cfg.worker_id, store=store, runtime=runtime, slot=slot,
                                     max_wall_s=cfg.max_wall_s, max_blob_bytes=cfg.max_blob_bytes,
                                     probe=probe, mode=cfg.mode, train_enabled=cfg.train_enabled,
                                     train_backends=cfg.train_backends, train_gpu=cfg.train_gpu,
                                     models_root=cfg.models_root, control_dir=cfg.control_dir, eligible=eligible,
                                     clear_control_on_start=False)
        if cfg.train_enabled:
            control = os.lstat(cfg.control_dir)
            if (not stat.S_ISDIR(control.st_mode) or control.st_mode & 0o022
                    or (hasattr(os, "geteuid") and control.st_uid != os.geteuid())):
                raise ValueError("control_dir must be a directory owned by this account and writable only by it")
        if cfg.pairing_file:
            pairing = _Pairing(cfg, pair_clock or time.time, self.service.lease_held)
        self.server = _MutualTLSServer((cfg.host, cfg.port), self.service, context, pin,
                                       cfg.path, cfg.handshake_timeout_s, cfg.request_timeout_s, pairing,
                                       forwarder)
        self._thread: threading.Thread | None = None
        if pairing is not None:
            pairing.tick()                              # a code written before the listener started

    @property
    def paired(self) -> bool:
        return self.server.pin is not None

    @property
    def address(self) -> tuple[str, int]:
        host, port = self.server.server_address[:2]
        return host, port

    def serve_forever(self) -> None:
        self.server.serve_forever(poll_interval=0.2)

    def start(self) -> "WorkerServer":
        """Serve on a background thread (tests and embedding)."""
        self._thread = threading.Thread(target=self.serve_forever, name="hera-worker-listener", daemon=True)
        self._thread.start()
        return self

    def close(self, *, wait_job_s: float | None = 0) -> None:
        if self._thread is not None:
            self.server.shutdown()
            self._thread.join(10)
        self.server.server_close()
        if wait_job_s:
            self.service.wait_idle(wait_job_s)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m hera.worker.server",
                                 description="HERA DHCA worker listener (runs on the worker machine only)")
    ap.add_argument("--config", required=True, help="worker config, a JSON object (see WorkerConfig)")
    args = ap.parse_args(argv)
    try:
        server = WorkerServer(load_config(args.config))
    except (OSError, ValueError, TypeError, ssl.SSLError) as e:
        print(f"hera-worker: refusing to start: {e}", file=sys.stderr)
        return 2

    def stop(_signum, _frame):
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, stop)
    host, port = server.address
    print(f"listening {host}:{port}", flush=True)
    if not server.paired:
        _log("not paired yet: run `hera worker pair` on this computer; until then only pairing is served")
    try:
        server.serve_forever()
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        server.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
