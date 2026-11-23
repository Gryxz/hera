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
name) and `blob/get` (at most one slice). A `.part` is truncated to whole slices at start.

Not here yet: tier 2 `serve` mode and its loopback forwarder (W4.8), the signed job token (SEC.2),
cancelling a running job and cleaning up outputs orphaned by a late fence (a later sandbox unit)."""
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
import threading
import time
from typing import Callable

from .. import sandbox
from ..artifacts.store import ArtifactCorrupt, ArtifactNotFound, LocalArtifactStore, check_id
from ..dhca import protocol as P
from ..dhca.leases import WEv, WState
from ..inference import InferenceRefused, parse_job_spec
from .runtime import LeaseSlot, LocalWorkerRuntime, _check_argv, _check_limits

WORKER_PROGRAM_VERSION = "1"
CAPABILITY_SCHEMA_VERSION = 1
DEFAULT_PATH = "/v1/dhca"
DEFAULT_WALL_S = 300                       # sandbox.Limits default
MAX_REQUEST_BYTES = P.REPLY_CAP_BYTES + 1 + P.SLICE_BYTES
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_HEX64 = frozenset("0123456789abcdef")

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
    to start when the sandbox mechanism is `none`)."""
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
        if not _is_hex64(self.coordinator_pin):
            raise ValueError("coordinator_pin must be 64 lower-case hex")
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


def pinned_certificate_der(pem_path: str, pin: str) -> bytes:
    """DER of the single certificate in `pem_path`; refuses unless it hashes to `pin`."""
    with open(pem_path, encoding="ascii") as f:
        text = f.read()
    if text.count("-----BEGIN CERTIFICATE-----") != 1:
        raise ValueError("coordinator_cert must hold exactly one certificate")
    der = ssl.PEM_cert_to_DER_cert(text.strip())
    if not hmac.compare_digest(hashlib.sha256(der).hexdigest(), pin):
        raise ValueError("coordinator certificate does not match coordinator_pin")
    return der


def server_tls_context(cfg: WorkerConfig) -> ssl.SSLContext:
    """D2, server side: TLS 1.3, this worker's certificate, a client certificate required and
    verified against the one pinned coordinator certificate; no session tickets, so every
    connection presents its certificate afresh. The pin itself is compared after the handshake."""
    pinned_certificate_der(cfg.coordinator_cert, cfg.coordinator_pin)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.num_tickets = 0
    ctx.load_cert_chain(cfg.cert_file, cfg.key_file)
    ctx.load_verify_locations(cafile=cfg.coordinator_cert)
    return ctx


# ================================================================ probe

def local_probe(worker_id: str, mechanism: str, *, sandbox_ok: bool,
                wall_ms: Callable[[], int] = _wall_ms) -> P.ProbeReply:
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
            "runtimes": (), "mode": "jobs", "max_concurrent": 1}
    digest = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return P.ProbeReply(probe_time_ms=wall_ms(), probe_hash=digest, **body)


# ================================================================ the service (transport-free)

class WorkerService:
    """Answers one decoded request at a time. `handle(body) -> (http_status, reply_body)`.

    Every lease change goes through the `LeaseSlot` (`dhca.leases.worker_step`). `_lock` guards the
    job thread and its outcome; a job thread only takes it to store its outcome."""

    def __init__(self, *, worker_id: str, store: LocalArtifactStore, runtime: LocalWorkerRuntime,
                 slot: LeaseSlot, max_wall_s: int, max_blob_bytes: int,
                 probe: Callable[[], P.ProbeReply]) -> None:
        if runtime.lease is not slot:
            raise ValueError("the runtime must run under the service's lease slot")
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

    # -- entry point ------------------------------------------------------------------------------
    def handle(self, body: bytes) -> tuple[int, bytes]:
        self.handled += 1
        try:
            msg, data = P.unframe(body)
        except P.ProtocolError:
            return 400, b""
        if msg.KIND not in P.REQUEST_KINDS:
            return 400, b""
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
        except (ArtifactNotFound, ArtifactCorrupt, InferenceRefused, OSError):
            return "unsupported"
        if spec.workload != "command" or spec.params["env"] or spec.requires:
            return "unsupported"
        limits = dict(spec.limits)
        wall = limits.get("wall_s", min(DEFAULT_WALL_S, self.max_wall_s))
        if wall > self.max_wall_s:                       # capped at offer acceptance
            return "unsupported"
        limits["wall_s"] = wall
        argv = list(spec.params["argv"])
        try:
            _check_argv(argv)
            _check_limits(limits)
            check_id(spec.inputs[0])
        except ValueError:
            return "unsupported"
        return argv, spec.inputs[0], limits

    def _on_offer(self, msg: P.OfferRequest, _data: bytes):
        def reply(status: str, reason: str = "none") -> P.OfferReply:
            return P.OfferReply(job_id=msg.job_id, epoch=msg.epoch, status=status, reason=reason)
        if msg.worker_id != self.worker_id:
            return reply("refused", "unsupported"), b""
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
                return reply("refused", plan), b""
            step = self.slot.apply(WEv.OFFER, **offer)
            if step.reply == "accepted":
                if "start_job" in step.actions:
                    argv, tree, limits = plan
                    self._outcome = None
                    self._job_token = token
                    self._job = threading.Thread(target=self._run_job, args=(token, argv, tree, limits),
                                                 name="hera-worker-job", daemon=True)
                    self._job.start()
                return reply("accepted"), b""
            if step.reply == "busy":
                return reply("busy"), b""
            return reply("refused", "stale_epoch"), b""

    def _run_job(self, token, argv, tree, limits) -> None:
        try:
            result = self.runtime.run(argv, cwd_artifact=tree, limits=limits)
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
            if h not in seen:
                seen.add(h)
                entries.append(P.OutputEntry(hash=h, size=self._size(h)))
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

    def _on_blob_has(self, msg: P.BlobHasRequest, _data: bytes):
        h = msg.hash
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
            return reply("bad_slice", 0)
        return reply("ok", 0)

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

class _Handler(http.server.BaseHTTPRequestHandler):
    """One POST per connection; replies carry no HTML and no software version."""
    server_version = "hera-worker/1"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args) -> None:       # no request lines or addresses in logs
        pass

    def send_error(self, code, message=None, explain=None) -> None:
        self._reply(code, b"")

    def _reply(self, code: int, body: bytes) -> None:
        self.close_connection = True
        self.send_response(code)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_POST(self) -> None:
        if self.path != self.server.dhca_path:
            return self._reply(404, b"")
        if self.headers.get("Transfer-Encoding") is not None:
            return self._reply(400, b"")
        lengths = self.headers.get_all("Content-Length") or []
        if len(lengths) != 1 or not lengths[0].strip().isdigit() or len(lengths[0].strip()) > 12:
            return self._reply(411, b"")
        n = int(lengths[0].strip())
        if n > MAX_REQUEST_BYTES:
            return self._reply(413, b"")               # oversize: dropped unread
        body = self.rfile.read(n)
        if len(body) != n:
            self.close_connection = True
            return None
        status, out = self.server.service.handle(body)
        self._reply(status, out)


class _MutualTLSServer(socketserver.TCPServer):
    """Single-threaded TCP server whose connections are TLS-wrapped, handshaken and pin-checked in
    `verify_request`, before socketserver builds any handler."""
    allow_reuse_address = True

    def __init__(self, address, service: WorkerService, context: ssl.SSLContext, pin: str, path: str,
                 handshake_timeout_s: float, request_timeout_s: float) -> None:
        self.service, self.context, self.pin, self.dhca_path = service, context, pin, path
        self.handshake_timeout_s, self.request_timeout_s = handshake_timeout_s, request_timeout_s
        self.rejected = 0                               # connections closed before any handler (tests)
        super().__init__(address, _Handler)

    def get_request(self):
        raw, addr = self.socket.accept()
        try:
            raw.settimeout(self.handshake_timeout_s)
            tls = self.context.wrap_socket(raw, server_side=True, do_handshake_on_connect=False)
        except Exception:
            raw.close()
            raise OSError("could not wrap connection") from None
        return tls, addr

    def verify_request(self, request, client_address) -> bool:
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
        return True

    def handle_error(self, request, client_address) -> None:
        print(f"hera-worker: request failed: {sys.exc_info()[0].__name__}", file=sys.stderr)


class WorkerServer:
    """The worker program: service + listener, built from a `WorkerConfig`."""

    def __init__(self, cfg: WorkerConfig, *, clock_ms: Callable[[], int] | None = None,
                 probe: Callable[[], P.ProbeReply] | None = None) -> None:
        mechanism = sandbox.detect_mechanism() if cfg.mechanism is None else cfg.mechanism
        if mechanism == "none" and not cfg.allow_unsandboxed:
            raise ValueError("no sandbox mechanism: a worker refuses to start (DHCA D4)")
        context = server_tls_context(cfg)
        store = LocalArtifactStore(cfg.store_root)
        slot = LeaseSlot() if clock_ms is None else LeaseSlot(clock_ms)
        runtime = LocalWorkerRuntime(store, mechanism=mechanism, allow_unsandboxed=cfg.allow_unsandboxed,
                                     lease=slot, workspace_root=cfg.workspace_root)
        if probe is None:
            def probe() -> P.ProbeReply:
                return local_probe(cfg.worker_id, mechanism, sandbox_ok=mechanism != "none")
        self.config = cfg
        self.service = WorkerService(worker_id=cfg.worker_id, store=store, runtime=runtime, slot=slot,
                                     max_wall_s=cfg.max_wall_s, max_blob_bytes=cfg.max_blob_bytes,
                                     probe=probe)
        self.server = _MutualTLSServer((cfg.host, cfg.port), self.service, context, cfg.coordinator_pin,
                                       cfg.path, cfg.handshake_timeout_s, cfg.request_timeout_s)
        self._thread: threading.Thread | None = None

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
    try:
        server.serve_forever()
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        server.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
