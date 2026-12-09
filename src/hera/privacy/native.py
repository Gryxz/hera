"""The Python side of the `hera-gateway` child (DR-RUST-2 sections 3.3 to 3.5, 4.4, 4.5 and 12).

The child holds the keys and opens every outbound connection; Python keeps every decision. This
module starts the child, speaks protocol 1 to it over its stdin and stdout, and offers it to
`Gateway` through the seams the gateway already has:

- `NativeTransport.resolve` stands in for `Gateway.resolver` (`_system_resolve`);
- `NativeTransport.connect_tool` and `connect_worker` stand in for `Gateway.connector` and
  `Gateway.worker_connector` (`_pinned_connect`, `_worker_connect`). Their connection objects send
  `open` when the gateway connects and the request as an `exchange` on the held connection, so the
  gateway still writes its transmission row between the two (amendment A1, section 12.2);
- `NativeTransport.post` replaces the urllib body of `Gateway._post` for model destinations.

`select` is called from `Gateway.__init__` only when the caller injected none of the three seams.
It reads `HERA_GATEWAY` (`auto`, the default, `rust` or `python`; any other value fails closed)
and, when the child is used, attaches a `NativeTransport` to the gateway.

Every reason string a send can produce is one the Python transport already produces, chosen from
the failure's `(code, stage)` with `_EXCEPTION_NAMES`, except three that describe situations that
did not exist before: `transport error: NativeGatewayUnavailable` (the child cannot be used),
`transport error: NativeGatewayError` (it crashed or broke the protocol), and `PROXY_NEEDS_PYTHON`
(owner decision D-PROXY: `HERA_GATEWAY=rust` cannot carry `HERA_HTTPS_PROXY` in phase 1).

Not reproducible exactly
------------------------
These differences from the Python transport are known and accepted by the plan:

- `connect_failed`, at the connect or at the handshake: Python may raise an `OSError` subclass
  other than `ConnectionRefusedError` (for example `ConnectionAbortedError`); the reason here says
  `OSError`. On the model path both are `transport error: URLError`, as in Python.
- `connection_closed` at the handshake: Python raises `SSLEOFError` or `ConnectionResetError`
  depending on how the peer hung up; the reason here says `SSLEOFError`.
- `tls_failed`: Python names the `SSLError` subclass; the reason here says `SSLError`.
- urllib's timeout on the model path applies to each socket operation; the child's deadline
  covers the whole exchange. A model reply that drips in slower than the deadline ends here with
  `TOOL_TIMEOUT` where Python would have waited. A deadline while reading the body of a 3xx, 4xx
  or 5xx model reply is `transport error: TimeoutError` in Python and `TOOL_TIMEOUT` here.
- Model replies of 16 MiB or more: Python reads them whole; here they end with
  `OVERSIZE_RESPONSE` (the frame limit).
- Response caps of 16 MiB or more for tools and workers are cut at 16 MiB by the frame limit.
- Payloads over 16 MiB cannot be framed and end with `transport error: NativeGatewayError`.
- A header name that is not ASCII, or a header value outside Latin-1, is `ValueError` here;
  http.client raises `UnicodeEncodeError`, an exception that would carry the value, which may be
  a key.
- Python's model path judges no address. If the child refuses a model host's address
  (`address_not_global`), the reason is `transport error: URLError`, as for any failure before
  the reply.
- The model POST says `User-Agent: hera-gateway/1`; urllib says `Python-urllib/3.x` and adds
  `Connection: close`. Only the bytes on the wire differ, not the result or the row.
- A model URL with a tab after its port: urllib keeps the tab in the `Host` header, the child
  sends the host and port without it. Only the bytes on the wire differ. Where else a tab, CR or
  LF makes urllib refuse a model URL, `_urllib_refusal` refuses it the same way (NATIVE-1).
- The tool and worker seams name no destination, so with several of one kind on one host and
  port `connect` may open another one than the request is for (`_choose`). `request` then opens
  the right one after the "sent" row is written; if that fails, the result is a transport error
  that may have arrived, with no `NOT_DELIVERED`. Destinations on one host and path that `_choose`
  cannot tell apart and that differ in more than cap and timeout (a pin, a client certificate),
  or of which none has both the largest cap and the largest timeout, end with
  `transport error: NativeGatewayError` where Python would have sent. A second worker at the same
  URL whose own headers add exactly `User-Agent` or `Content-Type` as `_post_worker` sends them
  is taken for the sending one, with its cap and timeout.
- A model destination whose own headers name `Host`: Python sends it; the child refuses the
  exchange (`invalid_request` at `check`), so the send ends with
  `transport error: NativeGatewayError`, before any byte leaves the machine.
- A response head whose JSON form does not fit a frame header (64 KiB: a few very long headers)
  is `response_too_large` from the child: `OVERSIZE_RESPONSE` on the model path and
  `transport error: NativeGatewayError` on the tool and worker paths. Python reads it.
- Under `HERA_GATEWAY=rust` with the child unusable, a tool send, or a worker send to a host
  name, is blocked as "... did not resolve": the gateway rewrites every resolver exception
  (GW:803, GW:1156). Nothing falls back; `describe` names the cause.
- One child serves one call at a time. A model send that waits for another call spends the wait
  out of its own deadline: the child is given what is left, and a send whose deadline passed while
  it waited ends with `TOOL_TIMEOUT` and nothing sent (NATIVE-2, NATIVE-5); the Python transport
  does not wait.
"""
from __future__ import annotations

import atexit
import itertools
import json
import math
import os
import queue
import re
import struct
import subprocess
import threading
import time
import urllib.parse
from collections import deque
from dataclasses import dataclass
from typing import BinaryIO, Callable, Iterable, Mapping, Sequence

from .gateway import (OVERSIZE_RESPONSE, PROXY_ENV, TOOL_TIMEOUT, Destination, ProxyUnsupported,
                      SendResult, remote_proxy_for)

PROTOCOL_VERSION = 1
MAX_HEADER_LEN = 65_536                 # hera-ipc `frame::MAX_HEADER_LEN`
MAX_BODY_LEN = 16_777_216               # hera-ipc `frame::MAX_BODY_LEN`
BINARY_ENV = "HERA_GATEWAY_BIN"
MODE_ENV = "HERA_GATEWAY"
MODES = ("auto", "rust", "python")
TEST_SEAMS = "test-seams"               # the feature a test build reports in `hello_ok`

HELLO_TIMEOUT_S = 5.0
RESOLVE_TIMEOUT_S = 30.0
REPLY_GRACE_S = 5.0                     # waited beyond an exchange's own deadline before giving up
_U32_MAX = 2 ** 32 - 1
_U64_MAX = 2 ** 64 - 1
_STDERR_LINES = 50

# Removed from the child's environment (section 3.4): the child must never find a proxy setting.
_PROXY_VARIABLES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
                    "http_proxy", "https_proxy", "all_proxy", "no_proxy", PROXY_ENV)

# The closed lists of hera-ipc `codes.rs`, in declaration order.
FAILURE_CODES = (
    "unknown_destination", "target_outside_prefix", "invalid_request", "cleartext_refused",
    "resolve_failed", "address_not_global", "connect_failed", "tls_failed", "pin_mismatch",
    "write_failed", "read_failed", "redirect_refused", "deadline", "response_too_large",
    "malformed_response", "connect_refused", "connection_reset", "connection_closed",
    "broken_pipe", "certificate_invalid", "incomplete_body", "too_many_headers", "line_too_long",
    "unknown_protocol", "invalid_chunk_size",
)
STAGES = ("check", "resolve", "connect", "handshake", "write", "read")

PROXY_NEEDS_PYTHON = ("transport error: ProxyUnsupported: HERA_GATEWAY=rust cannot send through "
                      "HERA_HTTPS_PROXY yet; set HERA_GATEWAY=auto or HERA_GATEWAY=python")


# ---- exceptions -------------------------------------------------------------------------------
class NativeGatewayUnavailable(Exception):
    """The child cannot be used: the binary is missing or does not start, `hello` failed, it speaks
    another protocol version, it is a test build nobody allowed, or `HERA_GATEWAY` is unknown."""


class NativeGatewayRefused(NativeGatewayUnavailable):
    """The binary is refused for what its answer to `hello` says it is: another protocol version
    (a `hello_ok` of another `proto`, or `fatal` `unsupported_proto`, as the Rust child answers a
    protocol it does not speak), or a test build nobody allowed. Unlike a crash or a hang, that
    does not change from one start to the next, so the process does not start it again (NATIVE-3)."""


class NativeGatewayError(Exception):
    """The child crashed, stopped answering or broke the protocol, or it and this client disagree
    about a destination. `may_have_arrived` is True when the request frame of an `exchange` had
    been written, so the request may have left the machine."""

    def __init__(self, message: str, *, may_have_arrived: bool = False) -> None:
        super().__init__(message)
        self.may_have_arrived = may_have_arrived


class NativeGatewayBusy(TimeoutError):
    """Another call held the client past this call's own time; nothing was sent to the child. A
    `TimeoutError`, as `NativeConnection.connect` raises when the client stays busy."""


# Stand-ins for exception classes of `ssl`, `socket` and `http.client`, which this module may not
# import (tests/test_network_isolation.py). The gateway's reason strings use only the class name,
# so each has exactly the name of the class it stands for.
class gaierror(OSError):  # noqa: N801 - the name of socket.gaierror
    """Stands for `socket.gaierror`: the name did not resolve."""


class SSLError(OSError):
    """Stands for `ssl.SSLError`: the TLS handshake failed."""


class SSLCertVerificationError(SSLError, ValueError):
    """Stands for `ssl.SSLCertVerificationError`: the server's certificate failed verification."""


class SSLEOFError(SSLError):
    """Stands for `ssl.SSLEOFError`: the peer closed the connection during the handshake."""


class HTTPException(Exception):
    """Stands for `http.client.HTTPException`, raised for a response head with too many headers."""


class InvalidURL(HTTPException):
    """Stands for `http.client.InvalidURL`: a request target with a control character or space."""


class BadStatusLine(HTTPException):
    """Stands for `http.client.BadStatusLine`: the status line cannot be parsed."""


class UnknownProtocol(HTTPException):
    """Stands for `http.client.UnknownProtocol`: an HTTP version http.client does not speak."""


class LineTooLong(HTTPException):
    """Stands for `http.client.LineTooLong`: a head or chunk-size line over 65,536 bytes."""


class IncompleteRead(HTTPException):
    """Stands for `http.client.IncompleteRead`: the body ended early."""


class RemoteDisconnected(ConnectionResetError, BadStatusLine):
    """Stands for `http.client.RemoteDisconnected`: closed before the status line."""


_EXCEPTIONS: dict[str, type[BaseException]] = {cls.__name__: cls for cls in (
    gaierror, TimeoutError, OSError, ConnectionRefusedError, ConnectionResetError, BrokenPipeError,
    SSLError, SSLCertVerificationError, SSLEOFError, HTTPException, BadStatusLine, UnknownProtocol,
    LineTooLong, IncompleteRead, RemoteDisconnected, ValueError)}


# ---- the one (code, stage) table --------------------------------------------------------------
_TRANSPORT_STAGES = ("connect", "handshake", "write", "read")

# The class name of the Python exception each failure stands for, keyed by (code, stage). It is
# the name the gateway puts in `transport error: <name>` on the tool and worker paths, and on the
# model path at stage `read` (urllib wraps everything earlier in URLError). A pair missing here
# means the child and this client disagree: NativeGatewayError. `pin_mismatch` at the handshake is
# not an exception at all (`NativeConnection.connect`), and `response_too_large` only ends a model
# exchange (`_model_failure`).
#
# The rows cover every pair hera-gateway can send. `Failure::from_io` (failure.rs) classifies an
# I/O error at whatever stage it happened, so refused, reset, broken pipe and the two TLS codes
# can come at any transport stage where the socket or TLS is in use, and the fallback for any
# other OSError is `connect_failed` at both `connect` and `handshake` (`fallback_code`). Python
# names the same exception class whatever the stage.
_EXCEPTION_NAMES: dict[tuple[str, str], str] = {
    (code, stage): name
    for code, stages, name in (
        ("resolve_failed", ("resolve",), "gaierror"),
        ("deadline", ("resolve", *_TRANSPORT_STAGES), "TimeoutError"),
        ("connect_refused", _TRANSPORT_STAGES, "ConnectionRefusedError"),
        ("connect_failed", ("connect", "handshake"), "OSError"),
        ("connection_reset", _TRANSPORT_STAGES, "ConnectionResetError"),
        ("broken_pipe", _TRANSPORT_STAGES, "BrokenPipeError"),
        ("tls_failed", ("handshake", "write", "read"), "SSLError"),
        ("certificate_invalid", ("handshake", "write", "read"), "SSLCertVerificationError"),
        ("connection_closed", ("handshake",), "SSLEOFError"),
        ("connection_closed", ("read",), "RemoteDisconnected"),
        ("write_failed", ("write",), "OSError"),
        ("read_failed", ("read",), "OSError"),
        ("malformed_response", ("read",), "BadStatusLine"),
        ("unknown_protocol", ("read",), "UnknownProtocol"),
        ("line_too_long", ("read",), "LineTooLong"),
        ("too_many_headers", ("read",), "HTTPException"),
        ("incomplete_body", ("read",), "IncompleteRead"),
        ("invalid_chunk_size", ("read",), "ValueError"),
    )
    for stage in stages
}


def exception_name(code: str, stage: str) -> str:
    """The class name a failure stands for, or `NativeGatewayError` for a pair the table lacks."""
    return _EXCEPTION_NAMES.get((code, stage), NativeGatewayError.__name__)


def seam_exception(code: str, stage: str) -> BaseException:
    """The exception a seam raises for a `failure` frame. Its text names only the code and stage."""
    name = _EXCEPTION_NAMES.get((code, stage))
    if name is None:
        return NativeGatewayError(f"the gateway child answered {code} at {stage}")
    return _EXCEPTIONS[name](f"gateway child: {code} at {stage}")


def _model_failure(code: str, stage: str, may_have_arrived: bool) -> SendResult:
    """The `SendResult` of `Gateway._post` for a model exchange that ended in a `failure`.

    Mirrors `_post`: a timeout is `TOOL_TIMEOUT`; urllib wraps every error raised before the reply
    in `URLError`; errors while reading the reply keep their own class name. `may_have_arrived`
    comes from the frame, which applies `_may_have_arrived`'s rule (hera-ipc `may_have_arrived`),
    also for a pair that cannot occur here: trusting the frame is the side that counts the send."""
    if code == "deadline":
        reason = TOOL_TIMEOUT
    elif (code, stage) == ("response_too_large", "read"):
        return SendResult(sent=False, reason=OVERSIZE_RESPONSE, transport_error=True,
                          may_have_arrived=True)
    elif (code, stage) in _EXCEPTION_NAMES or (code, stage) == ("address_not_global", "resolve"):
        reason = "transport error: " + (_EXCEPTION_NAMES[(code, stage)] if stage == "read"
                                        else "URLError")
    else:
        reason = "transport error: NativeGatewayError"
    return SendResult(sent=False, reason=reason, transport_error=True,
                      may_have_arrived=may_have_arrived)


def _transport_failure(name: str, *, may_have_arrived: bool) -> SendResult:
    return SendResult(sent=False, reason=f"transport error: {name}", transport_error=True,
                      may_have_arrived=may_have_arrived)


# ---- frames -----------------------------------------------------------------------------------
class ProtocolError(Exception):
    """A frame or reply from the child that protocol 1 does not allow. The child is killed."""


def encode_frame(header: dict, body: bytes = b"") -> bytes:
    """One frame (section 3.4): length-prefixed JSON header, length-prefixed body.

    Refuses, before anything is written, a header or body over the limits of hera-ipc."""
    data = json.dumps(header, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    if not 1 <= len(data) <= MAX_HEADER_LEN:
        raise NativeGatewayError(f"a {header.get('type')} header is too long to frame")
    if len(body) > MAX_BODY_LEN:
        raise NativeGatewayError(f"a {header.get('type')} body is too long to frame")
    return struct.pack(">I", len(data)) + data + struct.pack(">I", len(body)) + bytes(body)


def read_frame(stream: BinaryIO) -> tuple[bytes, bytes] | None:
    """Read one raw frame; None when the stream ends cleanly before it. Mirrors hera-ipc
    `read_frame`: a length is checked before the bytes it announces are read."""
    prefix = stream.read(4)
    if not prefix:
        return None
    header_len = _length(prefix)
    if not 1 <= header_len <= MAX_HEADER_LEN:
        raise ProtocolError("reply header length out of range")
    header = _read_exactly(stream, header_len)
    body_len = _length(_read_exactly(stream, 4))
    if body_len > MAX_BODY_LEN:
        raise ProtocolError("reply body length out of range")
    return header, _read_exactly(stream, body_len)


def _length(prefix: bytes) -> int:
    if len(prefix) != 4:
        raise ProtocolError("the stream ended inside a frame")
    return struct.unpack(">I", prefix)[0]


def _read_exactly(stream, n: int) -> bytes:
    data = stream.read(n) if n else b""
    if len(data) != n:
        raise ProtocolError("the stream ended inside a frame")
    return data


def _uint(limit: int) -> Callable[[object], bool]:
    return lambda v: type(v) is int and 0 <= v <= limit


def _text(v: object) -> bool:
    return type(v) is str


def _texts(v: object) -> bool:
    return type(v) is list and all(type(x) is str for x in v)


def _pairs(v: object) -> bool:
    return type(v) is list and all(type(p) is list and len(p) == 2 and _texts(p) for p in v)


def _optional_text(v: object) -> bool:
    return v is None or type(v) is str


def _one_of(values: tuple[str, ...]) -> Callable[[object], bool]:
    return lambda v: type(v) is str and v in values


# Every reply type of protocol 1 with its exact fields (hera-ipc `ChildMessage`). Unknown and
# missing fields are refused, as `deny_unknown_fields` refuses them on the Rust side.
_REPLY_FIELDS: dict[str, dict[str, Callable[[object], bool]]] = {
    "hello_ok": {"proto": _uint(_U32_MAX), "version": _text, "features": _texts},
    "configured": {"names": _texts},
    "response": {"id": _uint(_U64_MAX), "status": _uint(65_535), "headers": _pairs,
                 "address": _text, "peer_cert_sha256": _optional_text},
    "failure": {"id": _uint(_U64_MAX), "code": _one_of(FAILURE_CODES), "stage": _one_of(STAGES),
                "may_have_arrived": lambda v: type(v) is bool},
    "fatal": {"code": _text},
    "resolved": {"id": _uint(_U64_MAX), "addresses": _texts},
    "opened": {"id": _uint(_U64_MAX), "address": _text, "peer_cert_sha256": _optional_text},
    "closed": {"id": _uint(_U64_MAX)},
}
_REPLIES_WITH_BODY = {"response", "opened"}


@dataclass(frozen=True)
class Reply:
    """One decoded frame from the child."""
    type: str
    fields: dict
    body: bytes = b""


def decode_reply(header: bytes, body: bytes) -> Reply:
    """Check one raw frame from the child against protocol 1. Error texts never quote the frame."""
    try:
        obj = json.loads(header.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise ProtocolError("a reply header is not UTF-8 JSON") from None
    kind = obj.pop("type", None) if isinstance(obj, dict) else None
    schema = _REPLY_FIELDS.get(kind) if isinstance(kind, str) else None
    if schema is None:
        raise ProtocolError("a reply has no known type")
    if set(obj) != set(schema) or not all(check(obj[name]) for name, check in schema.items()):
        raise ProtocolError(f"a {kind} reply does not match protocol {PROTOCOL_VERSION}")
    if body and kind not in _REPLIES_WITH_BODY:
        raise ProtocolError(f"a {kind} reply has a body")
    return Reply(kind, obj, body)


# ---- one child process ------------------------------------------------------------------------
class _ChildLost(Exception):
    """The child went away. `written`: the request frame had been written before it did."""

    def __init__(self, written: bool) -> None:
        super().__init__("the gateway child stopped")
        self.written = written


_END = object()                         # queued by the reader when the child's stdout ends


class _Child:
    """One running `hera-gateway` process, its reply reader and its stderr drain."""

    def __init__(self, argv: list[str], env: dict[str, str]) -> None:
        try:
            self.process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                            stderr=subprocess.PIPE, env=env, close_fds=True)
        except (OSError, ValueError) as e:
            raise NativeGatewayUnavailable(f"hera-gateway could not start: {type(e).__name__}") \
                from None
        self.stderr_tail: deque[str] = deque(maxlen=_STDERR_LINES)
        self._replies: queue.Queue = queue.Queue()
        threading.Thread(target=self._read_replies, daemon=True).start()
        threading.Thread(target=self._drain_stderr, daemon=True).start()

    def alive(self) -> bool:
        return self.process.poll() is None

    def write(self, frame: bytes, timeout: float) -> None:
        """Write one whole frame within `timeout` seconds. A child that is gone, or a pipe that
        breaks, is `_ChildLost` with nothing written: a frame cut short is refused whole by the
        child (`truncated_frame`). A child that has not taken the frame in time, because it stopped
        reading its stdin, is killed (NATIVE-2): `NativeGatewayError`, which says the frame may
        have arrived unless the write failed when the child died."""
        if not self.alive():
            raise _ChildLost(written=False)
        failed: list[BaseException] = []

        def put() -> None:
            try:
                self.process.stdin.write(frame)
                self.process.stdin.flush()
            except (OSError, ValueError) as e:
                failed.append(e)
        writer = threading.Thread(target=put, daemon=True)
        writer.start()
        writer.join(max(timeout, 0.0))
        if writer.is_alive():
            self.process.kill()             # the blocked write fails once the child is gone
            writer.join(5)
            if not writer.is_alive():       # closing stdin under a blocked write would wait on it
                self.kill()
            raise NativeGatewayError("the gateway child did not read a request in time",
                                     may_have_arrived=not failed)
        if failed:
            raise _ChildLost(written=False)

    def read(self, timeout: float) -> Reply:
        """The next reply. No reply in time, or a protocol error, kills the child."""
        try:
            item = self._replies.get(timeout=max(timeout, 0.0))
        except queue.Empty:
            self.kill()
            raise NativeGatewayError("the gateway child did not answer in time",
                                     may_have_arrived=True) from None
        if item is _END:
            raise _ChildLost(written=True)
        if isinstance(item, ProtocolError):
            self.kill()
            raise NativeGatewayError(f"protocol error: {item}", may_have_arrived=True)
        return item

    def kill(self) -> None:
        try:
            self.process.kill()
            self.process.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass
        self._close_pipes()

    def shutdown(self) -> None:
        """Ask the child to exit (`shutdown`, then end of stdin); kill it if it does not."""
        try:
            self.write(encode_frame({"type": "shutdown"}), 2)
            self.process.stdin.close()
            self.process.wait(timeout=2)
        except (_ChildLost, NativeGatewayError, OSError, ValueError, subprocess.TimeoutExpired):
            pass
        self.kill()

    def _close_pipes(self) -> None:
        for pipe in (self.process.stdin, self.process.stdout, self.process.stderr):
            try:
                pipe.close()
            except (OSError, ValueError):
                pass

    def _read_replies(self) -> None:
        try:
            while (frame := read_frame(self.process.stdout)) is not None:
                self._replies.put(decode_reply(*frame))
        except ProtocolError as e:
            self._replies.put(e)
            return
        except (OSError, ValueError):
            pass
        self._replies.put(_END)

    def _drain_stderr(self) -> None:
        try:
            for line in iter(lambda: self.process.stderr.readline(4096), b""):
                self.stderr_tail.append(line.decode("utf-8", "replace").rstrip("\n"))
        except (OSError, ValueError):
            pass


def child_environment(extra_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """`os.environ` without any proxy setting (section 3.4), plus `extra_env`."""
    env = {k: v for k, v in os.environ.items() if k not in _PROXY_VARIABLES}
    env.update(extra_env or {})
    return env


@dataclass(frozen=True)
class Held:
    """The connection the child holds after an `opened` (amendment A1)."""
    id: int
    dest: str
    generation: int


# ---- the client -------------------------------------------------------------------------------
class Client:
    """Owns one child: starts it, says `hello`, keeps it configured, and restarts it after a crash.

    Restart rule (section 4.4): if the child is gone, or the request frame cannot be written, the
    child is restarted once and the call retried. After the frame of an `exchange` was written, a
    lost child is never asked again: the result is a `NativeGatewayError` with `may_have_arrived`.
    `hello`, `configure`, `resolve`, `open` and `close` are safe to send again once.

    The lock is re-entrant. Each round trip takes it, waiting no longer than its own timeout, and a
    connection holds it from `open` until it is closed, so no other call can drop the held
    connection in between (amendment A1)."""

    def __init__(self, argv: Sequence[str | os.PathLike], *, allow_test_binary: bool = False,
                 test_resolve: Iterable[tuple[str, str]] = (),
                 test_connect: Iterable[tuple[str, str]] = (), test_allow_loopback: bool = False,
                 extra_env: Mapping[str, str] | None = None) -> None:
        self.argv = [str(a) for a in argv]
        self.allow_test_binary = allow_test_binary
        self.version: str | None = None
        self.features: tuple[str, ...] = ()
        self._env = child_environment(extra_env)
        self._test_fields = _test_seam_fields(test_resolve, test_connect, test_allow_loopback)
        self._lock = threading.RLock()
        self._child: _Child | None = None
        self._generation = 0
        self._configured: list[dict] | None = None
        self._held: Held | None = None
        self._ids = itertools.count(1)

    # -- lifetime
    def start(self) -> None:
        """Start the child and check its `hello_ok`, if it is not running."""
        with self._lock:
            self._running_child()

    def close(self) -> None:
        """Shut the child down. The next call starts a new one."""
        with self._lock:
            if self._child is not None:
                self._child.shutdown()
            self._forget_child()

    def acquire(self, timeout: float) -> bool:
        return self._lock.acquire(timeout=max(timeout, 0.0))

    def release(self) -> None:
        self._lock.release()

    def stderr_tail(self) -> list[str]:
        """The child's last stderr lines, for diagnostics. The child never writes a key there."""
        return list(self._child.stderr_tail) if self._child is not None else []

    # -- requests
    def resolve(self, wanted: list[dict], dest: str) -> Reply:
        """`resolve`: answered by `resolved` or `failure`. Leaves a held connection as it is."""
        header = {"type": "resolve", "id": next(self._ids), "dest": dest}
        return self._request(header, wanted=wanted, timeout=RESOLVE_TIMEOUT_S,
                             expect=("resolved", "failure"))

    def open(self, wanted: list[dict], dest: str, address: str, deadline_ms: int) -> Reply:
        """`open`: answered by `opened` (the connection is then held) or `failure`."""
        with self._lock:
            header = {"type": "open", "id": next(self._ids), "dest": dest, "address": address,
                      "deadline_ms": deadline_ms}
            reply = self._request(header, wanted=wanted, timeout=deadline_ms / 1000 + REPLY_GRACE_S,
                                  expect=("opened", "failure"))
            if reply.type == "opened":
                self._held = Held(header["id"], dest, self._generation)
            return reply

    def held(self) -> Held | None:
        return self._held

    def exchange(self, wanted: list[dict], dest: str, method: str, target: str,
                 headers: list[tuple[str, str]], body: bytes, deadline_ms: int) -> Reply:
        """A one-shot `exchange` (model destinations): restarted once if nothing was written. The
        wait for the client comes out of `deadline_ms` (NATIVE-5)."""
        header = _exchange_header(next(self._ids), dest, method, target, headers, deadline_ms)
        return self._request(header, body, wanted=wanted, resend=False,
                             timeout=deadline_ms / 1000 + REPLY_GRACE_S,
                             expect=("response", "failure"))

    def held_exchange(self, held: Held, method: str, target: str, headers: list[tuple[str, str]],
                      body: bytes, deadline_ms: int) -> Reply:
        """An `exchange` on the held connection. Never restarted and never sent again: the held
        connection dies with the child."""
        with self._lock:
            child = self._child
            if self._held != held or child is None or not child.alive():
                self._held = None
                raise NativeGatewayError("the gateway child no longer holds this connection")
            self._held = None
            header = _exchange_header(held.id, held.dest, method, target, headers, deadline_ms)
            try:
                return self._once(child, header, body, deadline_ms / 1000 + REPLY_GRACE_S,
                                  ("response", "failure"))
            except _ChildLost as lost:
                self._forget_child()
                raise NativeGatewayError("the gateway child stopped",
                                         may_have_arrived=lost.written) from None

    def close_held(self, held: Held) -> None:
        """`close` the held connection, if the child still holds this one."""
        with self._lock:
            child = self._child
            if self._held != held or child is None or not child.alive():
                return
            self._held = None
            try:
                self._once(child, {"type": "close", "id": held.id}, b"", HELLO_TIMEOUT_S,
                           ("closed",))
            except _ChildLost:
                self._forget_child()

    # -- the round trip
    def _request(self, header: dict, body: bytes = b"", *, wanted: list[dict] | None,
                 timeout: float, expect: tuple[str, ...], resend: bool = True) -> Reply:
        """Send one request to a running, configured child and return its reply, restarting the
        child once by the rule in the class docstring. The wait for the client and the round trips
        share one deadline, `timeout` from the call (NATIVE-5); starting and configuring the child
        have bounds of their own and do not count. Another call that holds the client for longer
        than `timeout` makes this one `NativeGatewayBusy`, with nothing sent (NATIVE-2), and so
        does a deadline that has passed by the time the request would be written. An `exchange`
        gives the child what is left of the deadline less the reply grace."""
        end = time.monotonic() + timeout
        if not self._lock.acquire(timeout=max(timeout, 0.0)):
            raise NativeGatewayBusy("the gateway child stayed busy past the deadline")
        try:
            for attempt in (1, 2):
                set_up = time.monotonic()
                child = self._running_child()
                try:
                    if wanted is not None:
                        self._ensure_configured(child, wanted)
                    end += time.monotonic() - set_up
                    left = end - time.monotonic()
                    own = left - REPLY_GRACE_S if header["type"] == "exchange" else left
                    if own <= 0:
                        raise NativeGatewayBusy("the gateway child stayed busy past the deadline")
                    if header["type"] == "exchange":    # the child gets what is left (NATIVE-5)
                        header = {**header,
                                  "deadline_ms": min(header["deadline_ms"], _milliseconds(own))}
                    if header["type"] != "resolve":
                        self._held = None       # open, exchange and close all drop it (A1)
                    return self._once(child, header, body, left, expect)
                except _ChildLost as lost:
                    self._forget_child()
                    if attempt == 1 and (resend or not lost.written):
                        continue
                    raise NativeGatewayError("the gateway child stopped",
                                             may_have_arrived=lost.written) from None
            raise AssertionError("unreachable")
        finally:
            self._lock.release()

    def _once(self, child: _Child, header: dict, body: bytes, timeout: float,
              expect: tuple[str, ...]) -> Reply:
        """Write one frame and read its reply, both within `timeout` seconds. A reply of the wrong
        type or id kills the child, and so does a frame it does not read in time."""
        frame, end = encode_frame(header, body), time.monotonic() + timeout
        try:
            child.write(frame, timeout)
            reply = child.read(end - time.monotonic())
        except NativeGatewayError:
            self._forget_child()
            raise
        if reply.type not in expect or reply.fields.get("id") != header.get("id"):
            self._forget_child()
            raise NativeGatewayError(f"the gateway child answered a {header['type']} out of turn",
                                     may_have_arrived=True)
        return reply

    def _running_child(self) -> _Child:
        if self._child is not None and self._child.alive():
            return self._child
        self._forget_child()
        child = _Child(self.argv, self._env)
        try:
            self._hello(child)
        except (NativeGatewayError, NativeGatewayUnavailable, _ChildLost) as e:
            child.kill()
            if isinstance(e, NativeGatewayUnavailable):
                raise
            raise NativeGatewayUnavailable(f"hera-gateway failed hello: {e}") from None
        self._child = child
        self._generation += 1
        return child

    def _hello(self, child: _Child) -> None:
        child.write(encode_frame({"type": "hello", "proto": PROTOCOL_VERSION}), HELLO_TIMEOUT_S)
        reply = child.read(HELLO_TIMEOUT_S)
        if reply.type == "fatal" and reply.fields["code"] == "unsupported_proto":
            raise NativeGatewayRefused(f"hera-gateway does not speak protocol {PROTOCOL_VERSION} "
                                       "(it answered hello with unsupported_proto)")
        if reply.type != "hello_ok":
            raise NativeGatewayError(f"answered hello with {reply.type}")
        if reply.fields["proto"] != PROTOCOL_VERSION:
            raise NativeGatewayRefused(f"hera-gateway speaks protocol {reply.fields['proto']}, "
                                       f"not {PROTOCOL_VERSION}")
        if TEST_SEAMS in reply.fields["features"] and not self.allow_test_binary:
            raise NativeGatewayRefused("hera-gateway is a test build (test-seams); "
                                       "only tests may use it")
        self.version, self.features = reply.fields["version"], tuple(reply.fields["features"])

    def _ensure_configured(self, child: _Child, wanted: list[dict]) -> None:
        """Send `configure` when the child's destinations differ from `wanted`. Losing the child
        here counts as nothing of the caller's request written."""
        if self._configured == wanted:
            return
        self._held = None
        header = {"type": "configure", "destinations": wanted, **self._test_fields}
        try:
            reply = self._once(child, header, b"", HELLO_TIMEOUT_S, ("configured",))
        except _ChildLost:
            raise _ChildLost(written=False) from None
        except NativeGatewayError as e:
            raise NativeGatewayError(str(e), may_have_arrived=False) from None
        if reply.fields["names"] != [d["name"] for d in wanted]:
            self._forget_child()
            raise NativeGatewayError("the gateway child configured other destinations")
        self._configured = wanted

    def _forget_child(self) -> None:
        if self._child is not None:
            self._child.kill()
        self._child, self._configured, self._held = None, None, None


def _exchange_header(id_: int, dest: str, method: str, target: str,
                     headers: list[tuple[str, str]], deadline_ms: int) -> dict:
    return {"type": "exchange", "id": id_, "dest": dest, "method": method, "target": target,
            "headers": [list(h) for h in headers], "deadline_ms": deadline_ms}


def _test_seam_fields(test_resolve: Iterable[tuple[str, str]],
                      test_connect: Iterable[tuple[str, str]], test_allow_loopback: bool) -> dict:
    """The `configure` fields of a `test-seams` build, only those given (section 4.6 item 4)."""
    fields: dict = {}
    if test_resolve:
        fields["test_resolve"] = [list(pair) for pair in test_resolve]
    if test_connect:
        fields["test_connect"] = [list(pair) for pair in test_connect]
    if test_allow_loopback:
        fields["test_allow_loopback"] = True
    return fields


# ---- destinations -----------------------------------------------------------------------------
def _milliseconds(seconds: float) -> int:
    """Seconds as a u32 millisecond count, rounded up, at least 1."""
    if not math.isfinite(seconds):
        return _U32_MAX
    return min(max(math.ceil(seconds * 1000), 1), _U32_MAX)


def _host_and_port(d: Destination) -> tuple[str, int] | None:
    """The host and port the gateway resolves and connects to for `d` (GW:752, GW:1176, urllib)."""
    try:
        parts = urllib.parse.urlsplit(d.url)
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        return None
    host = parts.hostname or ""
    if d.worker is not None:
        host = host.rstrip(".")
    port = port if port is not None else (443 if scheme == "https" else 80)
    return (host, port) if host and 1 <= port <= 65_535 else None


def child_destination(key: str, d: Destination, default_timeout: float) -> dict | None:
    """The hera-ipc `Destination` for the Python destination registered under `key`, or None
    when the child could not take it (not http or https, no host, a bad port or header, a worker
    without a valid pin). The gateway refuses those before the transport anyway (GW:888).

    `secret_headers` carries every header of `d.headers` (section 4.1). Tool and worker bodies
    are capped at the gateway's cap plus one byte, which is what it reads (GW:1084, GW:1227)."""
    where = _host_and_port(d)
    if not key or where is None or not _plain_headers(d.headers):
        return None
    parts = urllib.parse.urlsplit(d.url)
    if d.tool is not None:
        kind, path, timeout_s = "tool", parts.path, d.tool.timeout_s
        cap = min(d.tool.max_response_bytes + 1, MAX_BODY_LEN)
    elif d.worker is not None:
        kind, path, timeout_s = "worker", parts.path or "/", d.worker.timeout_s
        cap = min(d.worker.max_response_bytes + 1, MAX_BODY_LEN)
    else:
        kind, path = "model", parts.path or "/"
        timeout_s, cap = d.timeout_s if d.timeout_s is not None else default_timeout, MAX_BODY_LEN
    if not path.startswith("/") or (d.worker is not None and d.tool is not None):
        return None
    out = {"name": key, "kind": kind, "scheme": parts.scheme.lower(), "host": where[0],
           "port": where[1], "path_prefix": path,
           "secret_headers": [[name, value] for name, value in d.headers.items()],
           "local": bool(d.local), "timeout_ms": _milliseconds(float(timeout_s)),
           "max_response_bytes": cap}
    if d.worker is not None:
        w = d.worker
        if not (isinstance(w.fingerprint, str) and re.fullmatch(r"[0-9a-f]{64}", w.fingerprint)):
            return None
        out["worker"] = {"client_cert_path": str(w.client_cert),
                         "client_key_path": str(w.client_key), "pin_sha256": w.fingerprint}
    return out


def _plain_headers(headers) -> bool:
    return isinstance(headers, Mapping) and all(
        type(k) is str and type(v) is str for k, v in headers.items())


def child_destinations(gateway) -> list[dict]:
    """Every destination of `gateway` the child can take, in key order: what `configure` sends."""
    out = []
    for key in sorted(gateway.destinations):
        d = child_destination(key, gateway.destinations[key], gateway.timeout)
        if d is not None:
            out.append(d)
    return out


# ---- request checks, as http.client makes them ------------------------------------------------
_TARGET_FORBIDDEN = re.compile("[\x00-\x20\x7f]")                       # http.client 3.13
_LEGAL_HEADER_NAME = re.compile(rb"[^:\s][^:\r\n]*")
_ILLEGAL_HEADER_VALUE = re.compile(rb"\n(?![ \t])|\r(?![ \t\n])")


def check_request(target: str, headers: Mapping) -> None:
    """Refuse a request http.client would refuse, before anything is sent: `InvalidURL` for a
    control character or space in the target and the real `UnicodeEncodeError` for a non-ASCII
    target, as http.client raises them; `ValueError` for a header name that is not ASCII or not
    legal, and for a header value outside Latin-1 or with a bare CR or LF. A header value may be
    a key, so no text here, and no exception attached here, ever holds one."""
    if _TARGET_FORBIDDEN.search(target):
        raise InvalidURL("URL can't contain control characters")
    target.encode("ascii")
    for name, value in headers.items():
        if not _legal_header_name(name):
            raise ValueError("invalid header name")
        if not _legal_header_value(value):
            raise ValueError("invalid header value")


def _legal_header_name(name) -> bool:
    try:
        return _LEGAL_HEADER_NAME.fullmatch(str(name).encode("ascii")) is not None
    except UnicodeEncodeError:
        return False


def _legal_header_value(value) -> bool:
    if isinstance(value, (str, int)):
        try:
            value = str(value).encode("latin-1")
        except UnicodeEncodeError:
            return False
    return isinstance(value, bytes) and _ILLEGAL_HEADER_VALUE.search(value) is None


# urllib.parse's `_splittype` and `_splithost`, with which `urllib.request.Request` reads a URL
_URLLIB_TYPE = re.compile("([^/:]+):(.*)", re.DOTALL)
_URLLIB_HOST = re.compile("//([^/#?]*)(.*)", re.DOTALL)


def _urllib_refusal(url: str, own_headers: Mapping) -> str | None:
    """The class name of the exception urllib raises for a model POST to `url` before it
    connects, or None if it would connect (NATIVE-1).

    The rest of this module reads URLs with `urlsplit`, which removes every tab, CR and LF
    (Python 3.9.5 and later). urllib does not, so `url` is read here as `urllib.request.Request`
    reads it: `unwrap`, the fragment dropped, `_splittype`, `_splithost`, the host unquoted. It
    is then checked in urllib's order: a scheme other than http or https, or no host, is
    `URLError`; a port that is not a number (http.client `_get_hostport`), or a control
    character or space in the host (`_validate_host`), is `InvalidURL`; the target is checked
    as `check_request` checks it, and so is the `Host` header urllib adds unless `own_headers`
    name one (a bare CR or LF there is `ValueError`)."""
    url = urllib.parse.unwrap(url)
    url = url.rpartition("#")[0] if "#" in url else url
    typed = _URLLIB_TYPE.match(url)
    hosted = _URLLIB_HOST.match(typed.group(2)) if typed else None
    if typed is None or typed.group(1).lower() not in ("http", "https") or not hosted \
            or not hosted.group(1):
        return "URLError"               # "unknown url type", "no host given"
    host, target = urllib.parse.unquote(hosted.group(1)), hosted.group(2) or "/"
    colon, bracket = host.rfind(":"), host.rfind("]")
    name, port = (host[:colon], host[colon + 1:]) if colon > bracket else (host, "")
    try:
        int(port or "0")
    except ValueError:
        return "InvalidURL"
    if name[:1] == "[" and name[-1:] == "]":
        name = name[1:-1]
    if _TARGET_FORBIDDEN.search(name):
        return "InvalidURL"
    own_host = any(str(header).lower() == "host" for header in own_headers)
    try:
        check_request(target, {} if own_host else {"Host": host})
    except (InvalidURL, ValueError) as e:
        return type(e).__name__
    return None


# ---- the transport ----------------------------------------------------------------------------
class NativeTransport:
    """The gateway's seams backed by the child. One transport serves one `Gateway`.

    Built with `client=None` it is the unavailable transport of `HERA_GATEWAY=rust` (or of an
    unknown `HERA_GATEWAY` value): every send is refused with `NativeGatewayUnavailable`, and
    nothing falls back to the Python transport."""

    def __init__(self, client: Client | None, *, mode: str = "rust", why: str = "") -> None:
        self.client, self.mode = client, mode
        self.why = why or "the gateway child is not available"
        self.gateway = None

    def attach(self, gateway) -> None:
        """Install this transport's seams on `gateway`."""
        self.gateway = gateway
        gateway.resolver = self.resolve
        gateway.connector = self.connect_tool
        gateway.worker_connector = self.connect_worker
        gateway.native = self

    def carries(self, proxies: Mapping) -> bool:
        """Whether a model send with these proxies goes through the child (D-PROXY). False only
        under `auto` when `HERA_HTTPS_PROXY` applies: that send uses the Python transport. Under
        `rust` the child takes it, and `post` refuses it."""
        return not proxies or self.mode != "auto"

    def transport_for(self, dest: Destination) -> str:
        """`rust` or `python`: the transport a `send` to `dest` uses, for `hera doctor` and the
        transmission row (section 4.5). Never raises: an https:// proxy (`ProxyUnsupported`) or
        a URL `urlsplit` rejects counts as no proxy, so the row is still written (R7-A)."""
        try:
            proxies = remote_proxy_for(dest) if dest.tool is None and dest.worker is None else {}
        except ValueError:                  # ProxyUnsupported is a ValueError
            proxies = {}
        return "rust" if self.carries(proxies) else "python"

    def require_client(self) -> Client:
        if self.client is None:
            raise NativeGatewayUnavailable(self.why)
        return self.client

    def wanted(self) -> list[dict]:
        return child_destinations(self.gateway)

    # -- the model path
    def post(self, gateway, dest: Destination, payload: bytes, proxies: Mapping) -> SendResult:
        """The transport of `Gateway._post` for a model destination: one one-shot `exchange`.
        Never raises; every outcome is a `SendResult` as `_post` would return it (GW:1104)."""
        try:
            return self._post(gateway, dest, payload, proxies)
        except NativeGatewayUnavailable:
            return _transport_failure("NativeGatewayUnavailable", may_have_arrived=False)
        except NativeGatewayBusy:               # another call held the client past the deadline
            return SendResult(sent=False, reason=TOOL_TIMEOUT, transport_error=True,
                              may_have_arrived=False)
        except NativeGatewayError as e:
            return _transport_failure("NativeGatewayError", may_have_arrived=e.may_have_arrived)
        except Exception:                       # unknown: unrecorded spend is the unsafe side
            return _transport_failure("NativeGatewayError", may_have_arrived=True)

    def _post(self, gateway, dest: Destination, payload: bytes, proxies: Mapping) -> SendResult:
        client = self.require_client()
        if proxies:
            return SendResult(sent=False, reason=PROXY_NEEDS_PYTHON, transport_error=True,
                              may_have_arrived=False)
        wanted = child_destinations(gateway)
        key = _key_of(gateway, dest)
        if key is None or key not in (d["name"] for d in wanted):
            raise NativeGatewayError("the destination is not configured in the gateway child")
        refusal = _urllib_refusal(dest.url, dest.headers)
        if refusal is not None:                 # raised by urllib before it connects
            return _transport_failure(refusal, may_have_arrived=True)
        parts = urllib.parse.urlsplit(dest.url)
        if "@" in parts.netloc:
            return _userinfo_failure(parts.netloc)
        target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        headers = _model_headers(dest, parts.netloc)
        try:
            check_request(target, {**dict(headers), **dest.headers})
        except (InvalidURL, ValueError) as e:   # raised by http.client inside urllib, unwrapped
            return _transport_failure(type(e).__name__, may_have_arrived=True)
        timeout = dest.timeout_s if dest.timeout_s is not None else gateway.timeout
        reply = client.exchange(wanted, key, "POST", target, headers, payload,
                                _milliseconds(float(timeout)))
        if reply.type == "response":
            return SendResult(sent=True, status=reply.fields["status"], body=reply.body)
        f = reply.fields
        return _model_failure(f["code"], f["stage"], f["may_have_arrived"])

    # -- the seams of the tool and worker paths
    def resolve(self, host: str, port: int) -> list[str]:
        """`Gateway.resolver`: every address the child resolves `host` to. Raises on any failure;
        the gateway turns that into "... did not resolve" (GW:803, GW:1156)."""
        client = self.require_client()
        wanted = self.wanted()
        candidates = _candidates(wanted, ("tool", "worker"), host, port)
        if not candidates:
            raise NativeGatewayError("no configured destination has this host")
        reply = client.resolve(wanted, candidates[0]["name"])
        if reply.type == "failure":
            raise seam_exception(reply.fields["code"], reply.fields["stage"])
        if not reply.fields["addresses"]:
            raise NativeGatewayError("the gateway child resolved no address")
        return list(reply.fields["addresses"])

    def connect_tool(self, address: str, port: int, server_hostname: str,
                     timeout: float) -> NativeConnection:
        """`Gateway.connector`."""
        return NativeConnection(self, "tool", address, port, server_hostname, timeout)

    def connect_worker(self, address: str, port: int, server_hostname: str, timeout: float,
                       context=None) -> NativeConnection:
        """`Gateway.worker_connector`. `context` is ignored: the child loads the client
        certificate and key itself, from the paths in `configure`."""
        return NativeConnection(self, "worker", address, port, server_hostname, timeout)


def _key_of(gateway, dest: Destination) -> str | None:
    """The key `dest` is registered under (`_post` receives the object, not its key)."""
    keys = sorted(gateway.destinations)
    for same in (lambda d: d is dest, lambda d: d == dest):
        for key in keys:
            if same(gateway.destinations[key]):
                return key
    return None


def _userinfo_failure(netloc: str) -> SendResult:
    """The result of `_post` for a model URL with user information (`user:pass@host`), which
    urllib passes on as part of the host. Mirrors http.client's `_get_hostport`: text after the
    last `:` that is not a port number is `InvalidURL`, raised unwrapped before any byte is sent;
    otherwise the name `user@host` does not resolve and urllib wraps the error in `URLError`.
    Nothing is sent to the child, so the user information never leaves `dest.url`."""
    colon, bracket = netloc.rfind(":"), netloc.rfind("]")
    port = netloc[colon + 1:] if colon > bracket else ""
    if port and not port.isdigit():
        return _transport_failure("InvalidURL", may_have_arrived=True)
    return _transport_failure("URLError", may_have_arrived=False)


def _model_headers(dest: Destination, netloc: str) -> list[tuple[str, str]]:
    """The headers urllib adds to a model POST, less any the destination sets itself."""
    own = {name.lower() for name in dest.headers}
    added = (("Host", netloc), ("User-Agent", "hera-gateway/1"),
             ("Content-Type", "application/x-www-form-urlencoded"))
    return [(name, value) for name, value in added if name.lower() not in own]


def _candidates(wanted: list[dict], kinds: tuple[str, ...], host: str, port: int) -> list[dict]:
    """The configured destinations of these kinds at `host` and `port`, in key order."""
    return [d for d in wanted if d["kind"] in kinds and d["host"] == host and d["port"] == port]


class NativeResponse:
    """The response of one exchange, read like `http.client.HTTPResponse`."""

    def __init__(self, status: int, headers: list, body: bytes) -> None:
        self.status, self.headers = status, [tuple(h) for h in headers]
        self._body, self._offset = body, 0

    def read(self, n: int | None = None) -> bytes:
        end = len(self._body) if n is None or n < 0 else min(self._offset + n, len(self._body))
        chunk, self._offset = self._body[self._offset:end], end
        return chunk

    def getheaders(self) -> list[tuple[str, str]]:
        return list(self.headers)


class NativeConnection:
    """One tool or worker call through the child, driven by `Gateway._call_tool` or
    `_post_worker` like `_PinnedHTTPSConnection`: `connect` sends `open` (connect, TLS, pin check;
    no request byte), `request` checks and keeps the request, `getresponse` sends it as an
    `exchange` on the held connection, and `close` sends `close` if it was never used.

    The connection holds the client's lock from `connect` to `close`."""

    def __init__(self, transport: NativeTransport, kind: str, address: str, port: int,
                 server_hostname: str, timeout: float) -> None:
        self.transport, self.kind = transport, kind
        self.address, self.port, self.host, self.timeout = address, port, server_hostname, timeout
        self._deadline: float | None = None
        self._monotonic: Callable[[], float] | None = None
        self._client: Client | None = None
        self._held: Held | None = None
        self._der: bytes | None = None
        self._pending: tuple | None = None

    def set_deadline(self, deadline: float, monotonic: Callable[[], float]) -> None:
        self._deadline, self._monotonic = deadline, monotonic

    def _time_left(self) -> float:
        """Seconds left on the gateway's deadline (`timeout` without one), as `_left` (GW:440)."""
        if self._deadline is None:
            return float(self.timeout)
        left = self._deadline - self._monotonic()
        if left <= 0:
            raise TimeoutError("call deadline passed")
        return left

    def connect(self) -> None:
        """`open` a configured destination of this kind at this host and port.

        The seam names no destination, so the one with the longest `timeout_ms` is opened first:
        the child bounds an `open` by that and by `deadline_ms`, the gateway's own time left.
        A worker whose certificate does not match the pin of the one opened is tried with the
        next pin configured there; the gateway compares the certificate with its own pin anyway
        (GW:1219-1226). When no pin matches, the connection is closed and `peer_certificate`
        returns None, so the gateway writes its "blocked" row with `PIN_MISMATCH` (amendment
        A1). `request` opens the destination it is for if that is another one."""
        left = self._time_left()
        client = self.transport.require_client()
        if not client.acquire(left):
            raise TimeoutError("the gateway child stayed busy past the deadline")
        self._client = client
        try:
            wanted = self.transport.wanted()
            candidates = _candidates(wanted, (self.kind,), self.host, self.port)
            if not candidates:
                raise NativeGatewayError("no configured destination has this host")
            tried_pins: set[str | None] = set()
            for d in sorted(candidates, key=lambda d: -d["timeout_ms"]):
                pin = d.get("worker", {}).get("pin_sha256")
                if pin in tried_pins:
                    continue
                tried_pins.add(pin)
                self._open(wanted, d["name"], self._time_left())
                if self._held is not None:
                    return
        except BaseException:
            self._release()
            raise

    def _open(self, wanted: list[dict], dest: str, left: float) -> None:
        self._held = self._der = None
        reply = self._client.open(wanted, dest, self.address, _milliseconds(left))
        if reply.type == "opened":
            self._held, self._der = self._client.held(), reply.body
            return
        code, stage = reply.fields["code"], reply.fields["stage"]
        if self.kind == "worker" and (code, stage) == ("pin_mismatch", "handshake"):
            return
        raise seam_exception(code, stage)

    def peer_certificate(self) -> bytes | None:
        """The peer's certificate (DER) from `opened`; None after a pin mismatch."""
        return self._der if self._held is not None else None

    def request(self, method: str, target: str, body=None, headers: Mapping | None = None) -> None:
        """Check the request as http.client would and keep it for `getresponse`.

        The destination is the one `_choose` picks among those at this host and port; its own
        headers are left out, because the child adds them itself, and the request is refused if
        a header of any of those destinations would still be sent. If that is not the
        destination opened, it is opened instead."""
        headers = {name: str(value) if isinstance(value, int) else value
                   for name, value in (headers or {}).items()}
        check_request(target, headers)
        if isinstance(body, str):
            body = body.encode("iso-8859-1")
        if self._held is None:
            raise NativeGatewayError("the connection is not open")
        wanted = self.transport.wanted()
        candidates = _candidates(wanted, (self.kind,), self.host, self.port)
        dest = _choose(candidates, target, headers)
        own = {name.lower() for name, _ in dest["secret_headers"]}
        sent = [(name, value) for name, value in headers.items() if name.lower() not in own]
        if any(header in _secrets(d) for d in candidates for header in sent):
            raise NativeGatewayError("a destination's own header would travel outside configure")
        if dest["name"] != self._held.dest:
            self._open(wanted, dest["name"], self._time_left())
            if self._held is None:
                raise NativeGatewayError("the gateway child refused the destination's pin")
        self._pending = (method, target, sent, b"" if body is None else bytes(body))

    def getresponse(self) -> NativeResponse:
        """Send the kept request as an `exchange` on the held connection and return the reply."""
        if self._pending is None or self._held is None:
            raise NativeGatewayError("no request to send")
        method, target, headers, body = self._pending
        deadline_ms = _milliseconds(self._time_left())
        held, self._held = self._held, None
        reply = self._client.held_exchange(held, method, target, headers, body, deadline_ms)
        if reply.type == "failure":
            raise seam_exception(reply.fields["code"], reply.fields["stage"])
        return NativeResponse(reply.fields["status"], reply.fields["headers"], reply.body)

    def close(self) -> None:
        """`close` a connection opened and never used. Idempotent; never raises."""
        try:
            if self._held is not None and self._client is not None:
                held, self._held = self._held, None
                self._client.close_held(held)
        except Exception:
            pass
        finally:
            self._release()

    def _release(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            try:
                client.release()
            except RuntimeError:        # released on another thread than `connect` ran on
                pass


def _choose(candidates: list[dict], target: str, headers: Mapping) -> dict:
    """The destination among `candidates` (one kind, one host and port) a request is for.

    A match has the target's path and all its own headers among `headers`. Of the matches only
    those with the most own headers are kept: a tool destination may not name a header the
    gateway sets itself (GW:129), so for tools that is the sending destination's own set, and
    none of its headers is left in the exchange. A worker may name `User-Agent` or `Content-Type`
    (GW:171 does not list them), so a second worker at the same URL whose own headers add exactly
    the pair `_post_worker` sends would be taken instead; this needs a contrived configuration and
    is one of the seam guesses listed under "Not reproducible exactly". Matches still tied may
    differ in cap and timeout only. The one with the largest of both is taken: the gateway reads
    its own cap plus one byte (GW:1091, GW:1236) and passes its own time left as `deadline_ms`, so
    the most permissive one gives Python's result. Ties that differ in anything else, or where no
    one is the most permissive in both, raise `NativeGatewayError`."""
    path = target.split("?", 1)[0]
    given = set(headers.items())
    matches = [d for d in candidates if d["path_prefix"] == path and _secrets(d) <= given]
    if not matches:
        raise NativeGatewayError("no configured destination matches this request")
    most = max(len(_secrets(d)) for d in matches)
    return _most_permissive([d for d in matches if len(_secrets(d)) == most])


def _secrets(d: dict) -> frozenset[tuple[str, str]]:
    """A child destination's own headers, as (name, value) pairs."""
    return frozenset(tuple(h) for h in d["secret_headers"])


def _most_permissive(tied: list[dict]) -> dict:
    """The tied destination with the largest cap and the largest timeout (see `_choose`)."""
    def identity(d: dict) -> dict:
        rest = {k: v for k, v in d.items()
                if k not in ("name", "max_response_bytes", "timeout_ms", "secret_headers")}
        return {**rest, "secret_headers": _secrets(d)}
    if any(identity(d) != identity(tied[0]) for d in tied):
        raise NativeGatewayError("destinations on one host and path differ in more than limits")
    best = max(tied, key=lambda d: (d["max_response_bytes"], d["timeout_ms"]))
    if any(d["timeout_ms"] > best["timeout_ms"] for d in tied):
        raise NativeGatewayError("no destination on this host and path has the widest limits")
    return best


# ---- binary, mode, selection ------------------------------------------------------------------
def gateway_binary_path() -> str:
    """Where `hera-gateway` is looked for: `$HERA_GATEWAY_BIN` when set, otherwise
    `<hera package>/_native/hera-gateway` (`.exe` on Windows). PATH is never searched (section
    3.3). Mirrors `capability.gpu_probe_path`. The file may not exist; the caller checks."""
    configured = os.environ.get(BINARY_ENV)
    if configured:
        return os.path.abspath(configured)
    name = "hera-gateway.exe" if os.name == "nt" else "hera-gateway"
    package = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(package, "_native", name)


def configured_mode() -> str:
    """`HERA_GATEWAY` as set; `auto` when unset or empty. The caller refuses unknown values."""
    return os.environ.get(MODE_ENV) or "auto"


_SHARED_LOCK = threading.Lock()
_SHARED: dict[str, Client] = {}
_REFUSED: dict[str, str] = {}           # binary path -> why it is refused for what it is (kept)


def shared_client(path: str) -> Client:
    """The one client of the binary at `path`, started on first use.

    A binary refused for what it is (`NativeGatewayRefused`: another protocol version, a test
    build) is not started again by this process. Any other failure, a binary that would not
    start or a child that crashed, hung or broke the protocol in `hello`, is tried again next
    time (NATIVE-3), as a missing binary is looked for again. Under `rust` a failure is still a
    refused send, never the Python transport (`select`)."""
    with _SHARED_LOCK:
        if path in _SHARED:
            return _SHARED[path]
        if path in _REFUSED:
            raise NativeGatewayRefused(_REFUSED[path])
        if not os.path.isfile(path):
            raise NativeGatewayUnavailable(f"hera-gateway not found at {path}")
        client = Client([path])
        try:
            client.start()
        except NativeGatewayRefused as e:
            _REFUSED[path] = str(e)
            raise
        _SHARED[path] = client
        return client


def shutdown() -> None:
    """Stop every shared child and forget refused binaries. Registered with atexit."""
    with _SHARED_LOCK:
        clients = list(_SHARED.values())
        _SHARED.clear()
        _REFUSED.clear()
    for client in clients:
        client.close()


atexit.register(shutdown)


def select(gateway) -> None:
    """Choose the transport of a `Gateway` built with the default seams (section 4.5).

    `python`: the gateway is left as it is. `auto`: the child is attached if its binary is found
    and answers `hello` with protocol 1 and no `test-seams`; otherwise the gateway is left as it is.
    `rust`: the child is attached, or, if it cannot be used, a transport that refuses every send.
    An unknown `HERA_GATEWAY` value is refused like an unusable child. `HERA_HTTPS_PROXY` does not
    change the choice; `NativeTransport.carries` decides per send (D-PROXY)."""
    mode = configured_mode()
    if mode == "python":
        return
    if mode not in MODES:
        NativeTransport(None, why=f"{MODE_ENV} must be auto, rust or python").attach(gateway)
        return
    try:
        client = shared_client(gateway_binary_path())
    except NativeGatewayUnavailable as e:
        if mode == "rust":
            NativeTransport(None, why=str(e)).attach(gateway)
        return
    NativeTransport(client, mode=mode).attach(gateway)


def describe() -> dict:
    """What `select` would choose now, for `hera doctor`: `mode`, `transport` (`rust`, `python`
    or `unavailable`), `binary`, and `version` and `features` of a running child or `reason` when
    it cannot be used. `proxy` says what happens to sends `HERA_HTTPS_PROXY` applies to. Starts the
    shared child if needed. Holds no secret."""
    mode, path = configured_mode(), gateway_binary_path()
    info: dict = {"mode": mode, "binary": path}
    if mode == "python":
        return {**info, "transport": "python"}
    if mode not in MODES:
        return {**info, "transport": "unavailable",
                "reason": f"{MODE_ENV} must be auto, rust or python"}
    try:
        client = shared_client(path)
    except NativeGatewayUnavailable as e:
        return {**info, "transport": "python" if mode == "auto" else "unavailable",
                "reason": str(e)}
    info.update(transport="rust", version=client.version, features=list(client.features))
    if os.environ.get(PROXY_ENV, "").strip():
        info["proxy"] = ("remote https model sends use the Python transport" if mode == "auto"
                         else "remote https model sends are refused; set HERA_GATEWAY=auto or "
                              "HERA_GATEWAY=python")
    return info
