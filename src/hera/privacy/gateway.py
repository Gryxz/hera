"""The single network client. The only module in hera allowed to import a network library.

Fail closed: any exception in the decision path ends in a "blocked" record, never a send.
Blocked results carry fixed notices that never include segment content or matched terms.

Worker destinations (`Destination.worker`, docs/DHCA-v2.md D1/D2) are remote for the gate, never
local or loopback, reached over mutual TLS with a pinned certificate, a per-destination total
deadline and a response cap. Hidden checks and oracle receipts never go to any non-local
destination, whatever the grants (`_refuse_never_leaving`).
"""
from __future__ import annotations
import base64
import binascii
import http.client
import io
import ipaddress
import json
import math
import os
import re
import select
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field, replace
from typing import Callable, Iterable, Mapping, Protocol, Sequence
from ..types import Label, RepoClass
from . import translog
from .gate import LOCAL, permitted_destinations
from .grants import GrantStore
from .labels import LabelStore, content_hash
from . import control_scan as _control


@dataclass(frozen=True)
class Segment:
    artefact_id: str
    data: bytes


@dataclass(frozen=True)
class ToolEndpoint:
    """How an http tool pack is called (docs/TOOLS.md section 7). Holds no key."""
    method: str                       # GET (parameters in the query) or POST (flat JSON body)
    timeout_s: float
    max_response_bytes: int
    params: tuple[str, ...] = ()      # the pack's parameter names, in the pack's order


@dataclass(frozen=True)
class WorkerEndpoint:
    """How a DHCA worker (or a tier 2 model server behind one) is reached (docs/DHCA-v2.md D1, D2).

    Mutual TLS: the gateway presents `client_cert`/`client_key` (paths to PEM files) and accepts the
    worker only if the SHA-256 of its certificate (DER) equals `fingerprint` (64 lower-case hex).
    No CA and no hostname check: the pin is the worker's identity. `timeout_s` is one total deadline
    over connect, handshake, request and reply; a reply longer than `max_response_bytes` is dropped."""
    fingerprint: str
    client_cert: str
    client_key: str
    timeout_s: float = 60
    max_response_bytes: int = 2_000_000


@dataclass(frozen=True)
class Destination:
    name: str
    url: str
    headers: dict = field(default_factory=dict, repr=False)   # holds the API key; never log
    local: bool = False       # loopback endpoint on this machine; see is_loopback_url
    tool: ToolEndpoint | None = None   # an http tool pack's endpoint; reached only by send_tool
    worker: WorkerEndpoint | None = None   # a worker-kind destination: never local, mTLS, pinned
    # own read deadline in seconds for the plain HTTP transport (None: the Gateway's `timeout`);
    # lets a slow local model take longer than a remote provider. 0 < timeout_s <= MAX_TIMEOUT_S
    timeout_s: float | None = None


PROXY_ENV = "HERA_HTTPS_PROXY"


class ProxyUnsupported(ValueError):
    """HERA_HTTPS_PROXY names a proxy this gateway cannot speak to safely."""


def remote_proxy_for(dest: "Destination") -> dict:
    """The proxy map for one plain-HTTP send. Empty (no proxy) unless HERA_HTTPS_PROXY is set to an
    an http URL (an https proxy is refused) and the destination is remote https. Local and loopback destinations never use a
    proxy, and ambient HTTPS_PROXY/system settings are ignored on purpose."""
    proxy = os.environ.get(PROXY_ENV, "").strip()
    if not proxy or dest.local or is_loopback_url(dest.url):
        return {}
    if urllib.parse.urlsplit(dest.url).scheme.lower() != "https":
        return {}
    try:
        proxy_scheme = urllib.parse.urlsplit(proxy).scheme.lower()
    except ValueError:                      # e.g. an unbalanced IPv6 bracket: ignored, as doctor warns
        return {}
    if proxy_scheme == "https":             # urllib would speak cleartext to it: refuse, never downgrade
        raise ProxyUnsupported("an https:// proxy is not supported; use an http:// proxy URL")
    if proxy_scheme != "http":
        return {}
    return {"https": proxy}


def is_loopback_url(url: str) -> bool:
    """True only if the URL is http(s) and its host is literally 127.0.0.0/8, ::1 or localhost."""
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname
        parts.port                                   # raises ValueError on a malformed port
    except ValueError:
        return False
    if parts.scheme.lower() not in ("http", "https") or not host:
        return False
    if host == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_loopback and (ip.version == 6 or ip in ipaddress.ip_network("127.0.0.0/8"))


_DNS_CHARS = set("abcdefghijklmnopqrstuvwxyz0123456789-")
# headers the gateway sets itself on a tool call; a destination's own headers may not name them
_FIXED_TOOL_HEADERS = {"host", "user-agent", "content-type", "content-length", "transfer-encoding",
                       "connection", "cookie", "accept-encoding", "te", "upgrade"}
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def tool_url_problem(url: str) -> str | None:
    """Why `url` is not acceptable as a tool endpoint, or None. https, a lower-case DNS name (not an
    IP literal), no userinfo, query or fragment, a non-empty path, a valid port."""
    if not isinstance(url, str) or "?" in url or "#" in url or "@" in url:
        return "query, fragment or userinfo"
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        return "malformed url"
    if parts.scheme != "https":
        return "scheme must be https"
    host = parts.hostname or ""
    if parts.username is not None or parts.password is not None:
        return "query, fragment or userinfo"
    raw_host = parts.netloc.rsplit(":", 1)[0] if port is not None else parts.netloc
    if not host or host != raw_host:
        return "host must be a lower-case DNS name"
    try:
        ipaddress.ip_address(host)
        return "host must be a DNS name, not an address"
    except ValueError:
        pass
    labels = host.split(".")
    if (len(labels) < 2 or any(not 1 <= len(l) <= 63 or not set(l) <= _DNS_CHARS
                               or l[0] == "-" or l[-1] == "-" for l in labels)
            or not any(c.isalpha() for c in labels[-1])):
        return "host must be a lower-case DNS name"
    if port is not None and not 1 <= port <= 65535:
        return "bad port"
    if not parts.path:
        return "path must not be empty"
    return None


_HEX64 = set("0123456789abcdef")
# headers the gateway sets itself on a worker request; a worker destination's headers may not name them
_FIXED_WORKER_HEADERS = {"host", "content-length", "transfer-encoding", "connection", "upgrade", "te",
                         "cookie", "accept-encoding"}
_THIS_NETWORK = ipaddress.ip_network("0.0.0.0/8")


def _is_hex64(s) -> bool:
    return isinstance(s, str) and len(s) == 64 and set(s) <= _HEX64


def is_local_address(address: str) -> bool:
    """True if `address` would reach this machine or no single peer: loopback, unspecified
    (0.0.0.0/8, ::), multicast, or an IPv6 form carrying such an IPv4 address. A worker must never
    be reached at one (a loopback tunnel would make it look like part of this machine). Anything that
    does not parse, or a scoped address, counts as local (refused)."""
    if not isinstance(address, str) or "%" in address:
        return True
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return True
    for a in {ip, _ipv4_form(ip)}:
        if a.is_loopback or a.is_unspecified or a.is_multicast or (a.version == 4 and a in _THIS_NETWORK):
            return True
    return False


def worker_url_problem(url: str) -> str | None:
    """Why `url` is not acceptable for a worker destination, or None: https, a host that is not
    loopback by name or address, no userinfo, query or fragment, a valid port."""
    if not isinstance(url, str) or "?" in url or "#" in url or "@" in url:
        return "query, fragment or userinfo"
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        return "malformed url"
    if parts.scheme.lower() != "https":
        return "scheme must be https"
    host = (parts.hostname or "").rstrip(".")
    if not host:
        return "no host"
    if is_loopback_url(url) or host == "localhost" or host.endswith(".localhost"):
        return "loopback host"
    try:
        ipaddress.ip_address(host)
        literal = True
    except ValueError:
        literal = False
    if literal and is_local_address(host):
        return "loopback host"
    if port is not None and not 1 <= port <= 65535:
        return "bad port"
    return None


def worker_tls_context(w: WorkerEndpoint) -> ssl.SSLContext:
    """The client side of D2's mutual TLS: TLS 1.3, our client certificate, no CA and no hostname
    check, because the gateway compares the worker's certificate with its pin after the handshake
    and before any request byte (`Gateway._post_worker`)."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE      # identity = the pinned fingerprint, checked by the gateway
    ctx.load_cert_chain(w.client_cert, w.client_key)
    return ctx


# Artefact-id prefixes of content that never leaves this machine (docs/DHCA-v2.md section 7,
# docs/INFERENCE.md): hidden checks and oracle receipts. Content labelled under such an id, or
# derived from one at any depth, is refused for every non-local destination whatever the grants.
HIDDEN_CHECK_PREFIX = "hidden-check:"
RECEIPT_PREFIX = "receipt:"
NEVER_LEAVES_PREFIXES = (HIDDEN_CHECK_PREFIX, RECEIPT_PREFIX)
NEVER_LEAVES = "hidden checks and receipts never leave"
_LINEAGE_LIMIT = 4096                     # label rows walked per send; more is refused (fail closed)


# Pairing (unit R9.3): the one pair message `hera pair` sends a worker in pairing mode carries a
# one-time code and the coordinator's PUBLIC certificate. A PEM certificate is base64 and always trips
# the high-entropy secret rule, so it has a typed scan view (`pair_scan_copy`), given only when the
# certificate is byte for byte the client certificate this destination already presents in its TLS
# handshake: then the message sends nothing that the connection does not send anyway. Any other
# certificate, a second segment, or anything that is not exactly the pair form is scanned in full.
# These rules are the gateway's own; `dhca/pairing.py` builds the message, and tests pin the two together.
PAIR_ID_PREFIX = "dhca-pair:"            # label id of a pair message: prefix + sha256 of its bytes
PAIR_ORIGIN = "hera-dhca-pair"           # the only `derived_from` entry of a pair message's label
_PAIR_CODE = re.compile(r"[0-9A-HJKMNP-TV-Z]{4}(?:-[0-9A-HJKMNP-TV-Z]{4}){3}", re.ASCII)
_PAIR_PEM = re.compile(r"-----BEGIN CERTIFICATE-----\n((?:[A-Za-z0-9+/]{64}\n)*[A-Za-z0-9+/=]{1,64}\n)"
                       r"-----END CERTIFICATE-----\n", re.ASCII)
_PAIR_MAX_DER = 4096


def _pem_der(text: str) -> bytes | None:
    """DER of `text` if it is exactly one canonical PEM certificate (at most 4 KiB of DER), else None."""
    m = _PAIR_PEM.fullmatch(text) if type(text) is str else None
    if m is None:
        return None
    body = m.group(1).replace("\n", "")
    try:
        der = base64.b64decode(body, validate=True)
    except (binascii.Error, ValueError):
        return None
    if base64.b64encode(der).decode("ascii") != body or not 0 < len(der) <= _PAIR_MAX_DER:
        return None
    return der


def presented_certificate_der(client_cert: str) -> bytes | None:
    """DER of the one certificate in a destination's `client_cert` file (what TLS presents), else None."""
    try:
        with open(client_cert, encoding="ascii") as f:
            text = f.read()
    except (OSError, UnicodeDecodeError, TypeError, ValueError):
        return None
    if text.count("-----BEGIN CERTIFICATE-----") != 1:
        return None
    try:
        return ssl.PEM_cert_to_DER_cert(text.strip())
    except (ValueError, ssl.SSLError):
        return None


def pair_scan_copy(data: bytes, presented_der: bytes | None) -> bytes:
    """The bytes the scanners read in place of a pair message `data`, or `data` unchanged.

    Only when `data` is canonical JSON of exactly `{"cert", "code", "kind": "pair", "v": 1}`, the
    code is the printed one-time code form, and the certificate is exactly one canonical PEM
    certificate whose DER equals `presented_der` (the destination's own client certificate). Then
    the code and the certificate become fixed placeholders. Anything else is returned unchanged and
    scanned as it is (a PEM then blocks): fail closed."""
    if type(data) is not bytes:
        raise TypeError("expected bytes")
    if type(presented_der) is not bytes or not presented_der:
        return data
    try:
        obj = json.loads(data.decode("ascii"))
        if (type(obj) is not dict or set(obj) != {"cert", "code", "kind", "v"} or obj["kind"] != "pair"
                or type(obj["v"]) is not int or obj["v"] != 1
                or json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode() != data
                or type(obj["code"]) is not str or _PAIR_CODE.fullmatch(obj["code"]) is None):
            return data
        der = _pem_der(obj["cert"])
    except (UnicodeDecodeError, ValueError, RecursionError):
        return data
    if der is None or len(der) != len(presented_der) or der != presented_der:
        return data
    return json.dumps({"cert": "typed-x509-certificate", "code": "typed-pair-code", "kind": "pair", "v": 1},
                      sort_keys=True, separators=(",", ":")).encode("ascii")


def _ipv4_form(ip: ipaddress.IPv4Address | ipaddress.IPv6Address):
    """An IPv6 address that carries an IPv4 one (mapped, 6to4, Teredo, NAT64) is judged as that IPv4."""
    if ip.version == 6:
        if ip.ipv4_mapped is not None:
            return ip.ipv4_mapped
        if ip.sixtofour is not None:
            return ip.sixtofour
        if ip.teredo is not None:
            return ip.teredo[1]
        if ip in _NAT64:
            return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return ip


def is_global_address(address: str) -> bool:
    """True only for a global unicast address. Private, loopback, link-local, multicast, reserved,
    unspecified and shared addresses are not, in IPv4 and IPv6, and an IPv6 address carrying an IPv4
    one is judged as that IPv4 form (both must pass). Anything that does not parse is not global."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if "%" in address:
        return False                     # a scoped address is never global
    judged = [ip.ipv4_mapped] if ip.version == 6 and ip.ipv4_mapped is not None else [ip, _ipv4_form(ip)]
    for a in judged:
        if (not a.is_global or a.is_private or a.is_loopback or a.is_link_local or a.is_multicast
                or a.is_reserved or a.is_unspecified):
            return False
    return True


def _system_resolve(host: str, port: int) -> list[str]:
    """One name resolution through the system resolver: every address it returns."""
    return [info[4][0] for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]


class _DeadlineSocket:
    """A connected socket whose every send and receive may wait only for what is left of one total
    deadline. A plain socket timeout applies to each operation alone, so a reply dripped one byte at
    a time could outlast it; here the time left is re-armed before each operation and an operation
    that starts after the deadline raises TimeoutError. Counts `makefile` users like a socket does,
    so http.client can close the connection while its response is still being read."""

    def __init__(self, sock, deadline: float, monotonic: Callable[[], float]) -> None:
        self._sock, self._deadline, self._monotonic = sock, deadline, monotonic
        self._io_refs, self._closed = 0, False

    def _arm(self) -> None:
        left = self._deadline - self._monotonic()
        if left <= 0:
            raise TimeoutError("tool call deadline passed")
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


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS to an address that was already checked: the TCP connection goes to `address` (an IP
    literal, so no second resolution), while the TLS server name, the certificate's hostname check
    and the Host header all stay the pack's host. Never uses a proxy.

    With `set_deadline` (send_tool always calls it) one total deadline covers the TCP connect, the
    TLS handshake, the request and every read of the reply (see `_DeadlineSocket`)."""

    def __init__(self, address: str, port: int, server_hostname: str, timeout: float,
                 context: ssl.SSLContext | None = None) -> None:
        context = context or ssl.create_default_context()
        super().__init__(server_hostname, port, timeout=timeout, context=context)
        self._address = address
        self._deadline: float | None = None
        self._monotonic: Callable[[], float] = time.monotonic

    def set_deadline(self, deadline: float, monotonic: Callable[[], float]) -> None:
        self._deadline, self._monotonic = deadline, monotonic

    def _left(self) -> float:
        left = self._deadline - self._monotonic()
        if left <= 0:
            raise TimeoutError("tool call deadline passed")
        return left

    def connect(self) -> None:
        if self._deadline is None:
            sock = socket.create_connection((self._address, self.port), self.timeout)
            try:
                self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
            except BaseException:
                sock.close()
                raise
            return
        sock = socket.create_connection((self._address, self.port), self._left())
        tls = None
        try:
            sock.setblocking(False)
            tls = self._context.wrap_socket(sock, server_hostname=self.host,
                                            do_handshake_on_connect=False)
            self._handshake(tls)
        except BaseException:
            for s in (tls, sock):          # wrapping detaches `sock`; close whichever holds it
                try:
                    if s is not None:
                        s.close()
                except Exception:
                    pass
            raise
        self.sock = _DeadlineSocket(tls, self._deadline, self._monotonic)

    def _handshake(self, tls) -> None:
        """The TLS handshake without blocking, waiting only for what is left of the deadline."""
        while True:
            left = self._left()
            try:
                tls.do_handshake()
                return
            except ssl.SSLWantReadError:
                ready = select.select([tls], [], [], left)
            except ssl.SSLWantWriteError:
                ready = select.select([], [tls], [], left)
            if not (ready[0] or ready[1]):
                raise TimeoutError("tool call deadline passed")


class ToolConnection(Protocol):
    def connect(self) -> None: ...
    def request(self, method: str, url: str, body=None, headers: Mapping[str, str] = ...) -> None: ...
    def getresponse(self): ...
    def close(self) -> None: ...


Resolver = Callable[[str, int], Sequence[str]]                 # (host, port) -> addresses
Connector = Callable[[str, int, str, float], ToolConnection]   # (address, port, host, timeout)


def _pinned_connect(address: str, port: int, server_hostname: str, timeout: float) -> ToolConnection:
    return _PinnedHTTPSConnection(address, port, server_hostname, timeout)


class _WorkerConnection(_PinnedHTTPSConnection):
    """mTLS to a worker's checked address with `worker_tls_context`; `peer_certificate` gives the
    DER the gateway compares with the pin before it sends anything."""

    def peer_certificate(self) -> bytes | None:
        return self.sock.getpeercert(binary_form=True) if self.sock is not None else None


class WorkerConnection(ToolConnection, Protocol):
    def peer_certificate(self) -> bytes | None: ...


# (address, port, host, timeout, context) -> connection; the worker path's network seam
WorkerConnector = Callable[[str, int, str, float, ssl.SSLContext], WorkerConnection]


def _worker_connect(address: str, port: int, server_hostname: str, timeout: float,
                    context: ssl.SSLContext) -> WorkerConnection:
    return _WorkerConnection(address, port, server_hostname, timeout, context)


@dataclass(frozen=True)
class SendResult:
    sent: bool
    reason: str = ""
    status: int | None = None
    body: bytes = b""
    # the gateway allowed the send but no response came back (connection refused, timeout, reset):
    # not a privacy decision, and the request may have reached the destination
    transport_error: bool = False
    # with transport_error: False only when the failure certainly happened before any request bytes
    # left (refused connection, name resolution, TLS handshake or certificate failure); see
    # `_may_have_arrived`. True means the request may have been received, and billed, anyway.
    may_have_arrived: bool = False
    # send_tool only: the reply was longer than the endpoint's cap and `body` was cut to the cap
    truncated: bool = False
    # send_tool only: the `transmissions.seq` of the row this send or block wrote (None if unwritten)
    transmission_seq: int | None = None


# send_tool: the fixed reason of a call that passed its endpoint's total deadline (`timeout_s`)
TOOL_TIMEOUT = "transport error: timed out"
# send_tool: ends the "sent" row's reason when the connection failed before any request byte left
NOT_DELIVERED = "may not have been delivered"
# worker destinations: total deadline passed; certificate not the pinned one; reply over the cap
WORKER_TIMEOUT = TOOL_TIMEOUT
PIN_MISMATCH = "worker certificate does not match its pin"
# the longest `Destination.timeout_s` accepted (the same cap as a worker's serve deadline)
MAX_TIMEOUT_S = 600
OVERSIZE_RESPONSE = "oversize response"


def _may_have_arrived(exc: BaseException) -> bool:
    """Could the request body have reached the destination before `exc` ended the call?

    False only for failures that certainly came before the request was complete: a refused
    connection, a name-resolution failure, a TLS handshake or certificate failure. Everything else
    is True, including every timeout (a connect timeout and a read timeout look alike), resets,
    disconnects, short reads, broken pipes and unknown exceptions: unrecorded spend is the unsafe side.

    urllib wraps in URLError only what is raised while connecting and sending the request
    (`h.request`); errors while waiting for or reading the reply are raised as they are. So a TLS
    error counts as "not arrived" only when it came wrapped: a bare one (for example SSLEOFError
    while reading the reply) happened after the whole request had been sent."""
    wrapped = isinstance(exc, urllib.error.URLError) and not isinstance(exc, urllib.error.HTTPError)
    if wrapped:
        exc = exc.reason
    if isinstance(exc, (ConnectionRefusedError, socket.gaierror)):
        return False
    if isinstance(exc, ssl.SSLError):
        return not wrapped
    return True


class _Blocked(Exception):
    def __init__(self, reason: str, scanner: dict | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.scanner = scanner or {}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):      # a redirect would leave the approved host
        return None


Scanner = Callable[[bytes], list]
Blocking = Callable[[list], list]      # all findings of one payload -> the ones that block
Envelope = Callable[[Sequence[Segment]], bytes]


class Gateway:
    def __init__(self, conn, label_store: LabelStore, grant_store: GrantStore,
                 destinations: dict[str, Destination], *, max_payload_bytes: int = 2_000_000,
                 scanners: Iterable[Scanner] = (), blocking: Blocking = list,
                 clock: Callable[[], float] = time.time,
                 timeout: float = 60, resolver: Resolver = _system_resolve,
                 connector: Connector = _pinned_connect,
                 monotonic: Callable[[], float] = time.monotonic,
                 worker_connector: WorkerConnector = _worker_connect) -> None:
        self.conn = conn
        self.labels = label_store
        self.grants = grant_store
        self.destinations = {}
        for key, d in destinations.items():
            self.add_destination(d, key=key)
        self.max_payload_bytes = max_payload_bytes
        self.scanners = tuple(scanners)
        self.blocking = blocking          # default: every finding blocks
        self.clock = clock
        self.timeout = timeout
        # send_tool's network seam: one resolution per call, then a connection to the checked address
        self.resolver = resolver
        self.connector = connector
        self.monotonic = monotonic        # send_tool's total deadline is measured on this clock
        self.worker_connector = worker_connector   # the worker path's seam (resolver is shared)
        # DR-RUST-2 section 4.5: with none of the three seams injected, HERA_GATEWAY chooses the
        # transport; native.select may replace them with the Rust child's (privacy/native.py)
        self.native = None
        if (resolver is _system_resolve and connector is _pinned_connect
                and worker_connector is _worker_connect):
            from . import native
            native.select(self)

    def add_destination(self, d: Destination, *, key: str | None = None) -> None:
        """Register a destination after the same checks the constructor applies."""
        name = key if key is not None else d.name
        if d.worker is not None:
            self._check_worker_destination(name, d)
        if d.tool is not None:
            self._check_tool_destination(name, d)
        elif name.startswith("tool:"):
            raise ValueError(f"destination {name!r}: the tool: prefix is for tool destinations")
        if d.local and not is_loopback_url(d.url):
            raise ValueError(f"destination {d.name!r} is marked local but its URL is not loopback")
        if (not d.local and d.url.lower().startswith("http://")
                and not is_loopback_url(d.url)):
            # a key or payload must never travel in cleartext to another machine
            raise ValueError(f"destination {d.name!r} is remote and must use https")
        t = d.timeout_s
        if t is not None and (isinstance(t, bool) or not isinstance(t, (int, float))
                              or not math.isfinite(t) or not 0 < t <= MAX_TIMEOUT_S):
            raise ValueError(f"destination {d.name!r}: timeout_s must be a number of seconds "
                             f"above 0 and at most {MAX_TIMEOUT_S}")
        self.destinations[name] = d

    @staticmethod
    def _check_worker_destination(name: str, d: Destination) -> None:
        """A worker is never local (`_decide_local` skips every privacy check), never at a loopback
        URL (a tunnel there would look local), always https with a pinned certificate."""
        w = d.worker
        if not isinstance(w, WorkerEndpoint):
            raise ValueError(f"worker destination {name!r}: worker must be a WorkerEndpoint")
        if d.local:
            raise ValueError(f"worker destination {name!r} cannot be local")
        if d.tool is not None or name.startswith("tool:"):
            raise ValueError(f"worker destination {name!r} cannot be a tool destination")
        problem = worker_url_problem(d.url)
        if problem:
            raise ValueError(f"worker destination {name!r}: url: {problem}")
        if not _is_hex64(w.fingerprint):
            raise ValueError(f"worker destination {name!r}: fingerprint must be 64 lower-case hex")
        if not (isinstance(w.client_cert, str) and w.client_cert
                and isinstance(w.client_key, str) and w.client_key):
            raise ValueError(f"worker destination {name!r}: client certificate and key are required")
        if not (isinstance(w.timeout_s, (int, float)) and not isinstance(w.timeout_s, bool)
                and 0 < w.timeout_s < float("inf")):
            raise ValueError(f"worker destination {name!r}: timeout_s must be positive")
        if not (isinstance(w.max_response_bytes, int) and not isinstance(w.max_response_bytes, bool)
                and w.max_response_bytes > 0):
            raise ValueError(f"worker destination {name!r}: max_response_bytes must be positive")
        for h in d.headers:
            if (not isinstance(h, str) or h.lower() in _FIXED_WORKER_HEADERS
                    or h.lower().startswith("proxy-")):
                raise ValueError(f"worker destination {name!r}: a header name is not allowed")

    @staticmethod
    def _check_tool_destination(name: str, d: Destination) -> None:
        """A tool destination is never local, is named tool:<pack>, and its URL is re-checked here
        whatever the pack parser accepted."""
        t = d.tool
        if not name.startswith("tool:") or len(name) == len("tool:"):
            raise ValueError(f"tool destination {name!r} must be named tool:<pack name>")
        if d.local:
            raise ValueError(f"tool destination {name!r} cannot be local")
        problem = tool_url_problem(d.url)
        if problem:
            raise ValueError(f"tool destination {name!r}: url: {problem}")
        if t.method not in ("GET", "POST"):
            raise ValueError(f"tool destination {name!r}: method must be GET or POST")
        if not (isinstance(t.timeout_s, (int, float)) and not isinstance(t.timeout_s, bool)
                and t.timeout_s > 0):
            raise ValueError(f"tool destination {name!r}: timeout_s must be positive")
        if not (isinstance(t.max_response_bytes, int) and not isinstance(t.max_response_bytes, bool)
                and t.max_response_bytes > 0):
            raise ValueError(f"tool destination {name!r}: max_response_bytes must be positive")
        if (not isinstance(t.params, tuple) or len(set(t.params)) != len(t.params)
                or not all(isinstance(p, str) and p for p in t.params)):
            raise ValueError(f"tool destination {name!r}: params must be unique names")
        for h in d.headers:
            if not isinstance(h, str) or h.lower() in _FIXED_TOOL_HEADERS or h.lower().startswith("proxy-"):
                raise ValueError(f"tool destination {name!r}: a header name is not allowed")

    def send(self, destination_name: str, segments: Sequence[Segment], *, purpose: str,
             task_id: str | None = None, envelope: Envelope | None = None,
             worker_timeout_cap_s: float | None = None) -> SendResult:
        artefacts: list[dict] = []
        grant_ids: list[str] = []
        joined = b""
        scanner_record: dict = {}
        try:
            segments = list(segments)
            joined = b"\n".join(s.data for s in segments)
            target = self.destinations.get(destination_name)
            if target is not None and target.tool is not None:
                raise _Blocked("a tool destination is reached only by send_tool")
            payload = self._decide(destination_name, segments, envelope, artefacts, grant_ids,
                                   scanner_record)
            dest = self.destinations[destination_name]
            if worker_timeout_cap_s is not None:
                if dest.worker is None or not 0 < worker_timeout_cap_s < math.inf:
                    raise _Blocked("invalid worker timeout cap")
                worker = replace(dest.worker, timeout_s=min(dest.worker.timeout_s, worker_timeout_cap_s))
                dest = replace(dest, worker=worker)
            if dest.worker is not None:
                # the worker path writes its own row: "blocked" if the address or the pin is
                # refused, "sent" once the pinned connection is up and before any request byte
                def record(reason: str) -> None:
                    self._log("sent", destination_name, purpose, task_id, artefacts, grant_ids,
                              scanner_record, reason, payload)

                def refuse(reason: str) -> SendResult:
                    return self._block(reason, destination_name, purpose, task_id, artefacts,
                                       grant_ids, {}, payload)
                return self._post(dest, payload, record=record, refuse=refuse)
            local = dest.local
            self._log("sent", destination_name, purpose, task_id, artefacts, grant_ids,
                      scanner_record, "loopback" if local else "", payload)
        except _Blocked as b:
            return self._block(b.reason, destination_name, purpose, task_id, artefacts,
                               grant_ids, b.scanner, joined)
        except Exception:
            return self._block("internal error", destination_name, purpose, task_id, artefacts,
                               grant_ids, {}, joined)
        return self._post(self.destinations[destination_name], payload)

    def send_tool(self, name: str, segments: Sequence[Segment], *, params: Mapping[str, str],
                  purpose: str, task_id: str | None = None) -> SendResult:
        """Call an http tool pack's endpoint (docs/TOOLS.md section 7).

        `name` is the tool destination's key (`tool:<pack name>`); `segments` are the labelled
        request artefacts; `params` maps the pack's parameter names to string values and is sent in
        the pack's parameter order: the query string for GET, flat JSON for POST. On top of `send`'s
        decision path: every label must be public whatever grants exist, at least one scanner must be
        configured, and the parameter values are scanned too. The host is resolved once; any
        non-global answer refuses the call, and the connection goes to the checked address with the
        pack's host as TLS server name and Host. Every send or block is one `transmissions` row.

        Every segment's bytes must equal the payload (blocked
        otherwise), so the label checked is the label of what is actually sent. `timeout_s` is one
        total deadline over connect, request and reply (`TOOL_TIMEOUT`). The "sent" row is written
        once the connection is up and before any request byte leaves; a failed connection writes
        it with a reason ending in `NOT_DELIVERED`."""
        artefacts: list[dict] = []
        grant_ids: list[str] = []
        scanner_record: dict = {}
        attempted = b""
        try:
            segments = list(segments)
            attempted = b"\n".join(s.data for s in segments)
            dest = self.destinations.get(name)
            if dest is None:
                raise _Blocked("unknown destination")
            if dest.tool is None:
                raise _Blocked("not a tool destination")
            ordered = self._tool_params(dest.tool, params)
            payload = self._tool_payload(dest.tool, ordered)
            attempted = payload
            values = Segment("(parameters)", b"\n".join(v.encode("utf-8") for _, v in ordered))
            self._decide(name, segments, lambda _s: payload, artefacts, grant_ids, scanner_record,
                         tool_scan=[values])
            if any(s.data != payload for s in segments):
                raise _Blocked("request segment is not the payload")
            parts = urllib.parse.urlsplit(dest.url)
            host, port = parts.hostname, parts.port or 443
            address = self._checked_address(host, port)
        except _Blocked as b:
            return self._tool_block(b.reason, name, purpose, task_id, artefacts, grant_ids,
                                    b.scanner, attempted)
        except Exception:
            return self._tool_block("internal error", name, purpose, task_id, artefacts, grant_ids,
                                    {}, attempted)

        def record(reason: str) -> int:
            return self._log_seq("sent", name, purpose, task_id, artefacts, grant_ids,
                                 scanner_record, reason, payload)

        def internal_error() -> SendResult:
            return self._tool_block("internal error", name, purpose, task_id, artefacts, grant_ids,
                                    {}, payload)
        return self._call_tool(dest, parts, address, port, payload, record, internal_error)

    @staticmethod
    def _tool_params(t: ToolEndpoint, params: Mapping[str, str]) -> list[tuple[str, str]]:
        if not isinstance(params, Mapping):
            raise _Blocked("bad tool parameters")
        if any(not isinstance(k, str) or k not in t.params or not isinstance(v, str)
               for k, v in params.items()):
            raise _Blocked("bad tool parameters")
        return [(p, params[p]) for p in t.params if p in params]

    @staticmethod
    def _tool_payload(t: ToolEndpoint, ordered: list[tuple[str, str]]) -> bytes:
        if t.method == "GET":
            return urllib.parse.urlencode(ordered).encode("ascii")
        return json.dumps(dict(ordered), ensure_ascii=True, separators=(",", ":")).encode("ascii")

    def _checked_address(self, host: str, port: int) -> str:
        """Resolve once and judge every answer: one non-global address refuses the whole name."""
        try:
            answers = list(self.resolver(host, port))
        except Exception:
            raise _Blocked("tool host did not resolve") from None
        if not answers:
            raise _Blocked("tool host did not resolve")
        if not all(isinstance(a, str) and is_global_address(a) for a in answers):
            raise _Blocked("tool host resolves to a non-global address")
        return answers[0]

    # -- decision path ---------------------------------------------------------------
    def _decide(self, name: str, segments: list[Segment], envelope: Envelope | None,
                artefacts: list[dict], grant_ids: list[str], scanner_record: dict, *,
                tool_scan: Sequence[Segment] | None = None) -> bytes:
        """`tool_scan` is given only by send_tool: the tool rules apply and those bytes are
        scanned with the segments."""
        if name == LOCAL:
            raise _Blocked("local is not a network destination")
        dest = self.destinations.get(name)
        if dest is None:
            raise _Blocked("unknown destination")
        if not segments:
            raise _Blocked("no labelled segments")
        tool = tool_scan is not None
        if tool and (dest.local or dest.tool is None):
            raise _Blocked("not a tool destination")       # a tool call is never treated as local
        if dest.worker is not None and (dest.local or dest.tool is not None
                                        or worker_url_problem(dest.url) is not None):
            # only reachable if a destination was put in self.destinations past add_destination
            raise _Blocked("worker destination marked local")
        if dest.local:
            return self._decide_local(dest, segments, envelope, artefacts)
        labels: list[Label] = []
        missing = changed = False
        for seg in segments:
            label = self.labels.get(seg.artefact_id)
            cls = label.repo_class.value if label and label.repo_class else None
            artefacts.append({"id": seg.artefact_id, "repo_class": cls})
            if label is None:
                missing = True
            else:
                labels.append(label)
                if content_hash(seg.data) != label.content_hash:
                    changed = True
        if missing:
            raise _Blocked("unlabelled segment")
        if changed:
            raise _Blocked("content changed since labelling")
        self._refuse_never_leaving(labels, [s.data for s in segments])
        if tool:
            if any(l.repo_class is not RepoClass.PUBLIC for l in labels):
                raise _Blocked("tool destinations take public data only")
            if not self.scanners:
                raise _Blocked("no scanners configured")
        if len(segments) != 1 and any(isinstance(seg.artefact_id, str) and seg.artefact_id.startswith(PAIR_ID_PREFIX)
                                      for seg in segments):
            raise _Blocked("a pair message is sent alone")
        found: dict[str, list[str]] = {}
        views = [self._scan_view(dest, envelope, i, seg, labels[i], tool) for i, seg in enumerate(segments)]
        typed_view = views[0] is not segments[0].data
        views += [seg.data for seg in tool_scan or ()]
        for scanner in self.scanners:
            for seg, view in zip(list(segments) + list(tool_scan or ()), views):
                try:
                    names = [str(n) for n in scanner(view)]
                except Exception:
                    raise _Blocked("scanner error") from None
                if names:
                    found.setdefault(seg.artefact_id, []).extend(names)
        if found:
            everything = [n for names in found.values() for n in names]
            blocking = [str(n) for n in self.blocking(everything)]
            if blocking:
                reason = ("held for user review" if all(n.startswith("term:review") for n in blocking)
                          else "restricted data finding")
                raise _Blocked(reason, {"findings": found, "blocking": sorted(set(blocking))})
            scanner_record["findings"] = found       # recorded, did not block on their own
        if sum(len(s.data) for s in segments) > self.max_payload_bytes:
            raise _Blocked("oversize payload")
        now = self.clock()
        grants = self.grants.all()
        allowed = permitted_destinations(labels, grants, set(self.destinations), now)
        hashes = {l.content_hash for l in labels}
        grant_ids.extend(g.grant_id for g in grants
                         if g.expires_at > now and name in g.destinations and g.content_hashes & hashes)
        if name not in allowed:
            raise _Blocked("destination not permitted for these labels")
        if not dest.url.lower().startswith(("http://", "https://")):
            raise _Blocked("unsupported destination url")
        try:
            payload = envelope(segments) if envelope else b"\n".join(s.data for s in segments)
        except Exception:
            raise _Blocked("envelope error") from None
        if not isinstance(payload, bytes):
            raise _Blocked("envelope error")
        if typed_view and (len(segments) > 2 or payload != segments[0].data + b"\n"
                           + (segments[1].data if len(segments) == 2 else b"")):
            # the typed view was scanned, so what leaves must be exactly that header framed
            # (header, LF, optional slice), as the DHCA envelope frames it
            raise _Blocked("envelope error")
        if len(payload) > self.max_payload_bytes:
            raise _Blocked("oversize payload")
        self._refuse_never_leaving([], [payload])
        return payload

    @staticmethod
    def _scan_view(dest: Destination, envelope: Envelope | None, index: int, seg: Segment,
                   label: Label, tool: bool) -> bytes:
        """The bytes the scanners read for one segment (units W4.G, W4.G2). Always `seg.data`,
        except for a DHCA control header on the worker path: a worker destination, an envelope
        given, segment 1, labelled public under `control_scan.CONTROL_ID_PREFIX + sha256 of these
        bytes` and derived from `control_scan.CONTROL_ORIGIN` only. Then the scanners read
        `control_scan.scan_copy`, the header with every field typed as a hash, UUID or nonce
        replaced by a fixed placeholder; the real header is what is sent, and `_decide` then requires
        the payload to be exactly that header framed. The copy logic is this package's own: no
        caller supplies it. Slices and every other send are scanned in full.

        The same gates, with `PAIR_ID_PREFIX` and `PAIR_ORIGIN` in place of the control ones, give a
        pair message (unit R9.3) the scan view `pair_scan_copy`, and only when its certificate is the
        destination's own client certificate (`_decide` also requires it to be the only segment)."""
        if (not tool and dest.worker is not None and envelope is not None and index == 0
                and seg.artefact_id == PAIR_ID_PREFIX + content_hash(seg.data)
                and label.artefact_id == seg.artefact_id and label.repo_class is RepoClass.PUBLIC
                and tuple(label.derived_from) == (PAIR_ORIGIN,)):
            try:
                return pair_scan_copy(seg.data, presented_certificate_der(dest.worker.client_cert))
            except Exception:
                raise _Blocked("scanner error") from None
        if (tool or dest.worker is None or envelope is None or index != 0
                or seg.artefact_id != _control.CONTROL_ID_PREFIX + content_hash(seg.data)
                or label.artefact_id != seg.artefact_id or label.repo_class is not RepoClass.PUBLIC
                or tuple(label.derived_from) != (_control.CONTROL_ORIGIN,)):
            return seg.data
        try:
            copy = _control.scan_copy(seg.data)
        except Exception:
            raise _Blocked("scanner error") from None
        return copy

    def _refuse_never_leaving(self, labels: Sequence[Label], blobs: Sequence[bytes]) -> None:
        """Hidden checks and oracle receipts never go to a non-local destination, whatever the
        grants (a declassified one included): this runs before the gate. Recognised two ways:
        a label whose id, or any id in its `derived_from` chain at any depth, starts with one of
        `NEVER_LEAVES_PREFIXES`; and bytes equal to a hidden check file (`checks.sha256` with
        visibility 'hidden') or to a stored receipt (`receipts.receipt_json`). The reason is fixed
        and names nothing; any error here refuses too (the caller turns it into a block)."""
        seen: set[str] = set()
        todo = [l.artefact_id for l in labels]
        while todo:
            aid = todo.pop()
            if not isinstance(aid, str):
                raise _Blocked(NEVER_LEAVES)          # an id that cannot be judged is refused
            if aid in seen:
                continue
            seen.add(aid)
            if aid.startswith(NEVER_LEAVES_PREFIXES):
                raise _Blocked(NEVER_LEAVES)
            if len(seen) > _LINEAGE_LIMIT:
                raise _Blocked("label lineage too long")
            parent = self.labels.get(aid)
            if parent is not None:
                todo.extend(parent.derived_from)
        hashes = sorted({content_hash(b) for b in blobs})
        for i in range(0, len(hashes), 500):
            part = hashes[i:i + 500]
            marks = ",".join("?" * len(part))
            if self.conn.execute(f"SELECT 1 FROM checks WHERE visibility='hidden' AND sha256 IN ({marks}) "
                                 "LIMIT 1", part).fetchone():
                raise _Blocked(NEVER_LEAVES)
        for b in blobs:
            try:
                text = b.decode("ascii")      # receipt_json is canonical ASCII JSON
            except UnicodeDecodeError:
                continue
            if self.conn.execute("SELECT 1 FROM receipts WHERE length(receipt_json)=? AND receipt_json=? "
                                 "LIMIT 1", (len(text), text)).fetchone():
                raise _Blocked(NEVER_LEAVES)

    def _decide_local(self, dest: Destination, segments: list[Segment], envelope: Envelope | None,
                      artefacts: list[dict]) -> bytes:
        """Loopback: data stays on this machine, so no label, grant, scanner or gate check.
        Size limit and the no-redirect rule still apply; the record notes reason "loopback"."""
        artefacts.extend({"id": s.artefact_id} for s in segments)
        if sum(len(s.data) for s in segments) > self.max_payload_bytes:
            raise _Blocked("oversize payload")
        try:
            payload = envelope(segments) if envelope else b"\n".join(s.data for s in segments)
        except Exception:
            raise _Blocked("envelope error") from None
        if not isinstance(payload, bytes):
            raise _Blocked("envelope error")
        if len(payload) > self.max_payload_bytes:
            raise _Blocked("oversize payload")
        return payload

    def _transport(self, name: str) -> str:
        """`rust` or `python`: the transport that carries a send to `name`, for its row (DR-RUST-2
        section 4.5, decision 9). Without the child it is Python; with it, the child's own answer
        (`native.transport_for`), which says python for a proxied send under auto (D-PROXY). An
        unknown destination reaches no transport; its row names the child's, as no proxy applies."""
        if self.native is None:
            return "python"
        dest = self.destinations.get(name)
        if dest is None:
            return "rust" if self.native.carries({}) else "python"
        return self.native.transport_for(dest)

    def _log(self, decision: str, name: str, purpose: str, task_id, artefacts, grant_ids,
             scanner: dict, reason: str, payload: bytes) -> None:
        scanner = {**scanner, "transport": self._transport(name)}
        translog.append(self.conn, destination=name, purpose=purpose, decision=decision,
                        payload=payload, task_id=task_id, artefacts=artefacts,
                        grant_ids=grant_ids, scanner=scanner, reason=reason, at=self.clock())

    def _block(self, reason: str, name: str, purpose: str, task_id, artefacts, grant_ids,
               scanner: dict, payload: bytes) -> SendResult:
        try:
            self._log("blocked", name, purpose, task_id, artefacts, grant_ids, scanner, reason, payload)
        except Exception:
            pass          # still blocked; nothing was sent
        return SendResult(sent=False, reason=reason)

    def _log_seq(self, decision: str, name: str, purpose: str, task_id, artefacts, grant_ids,
                 scanner: dict, reason: str, payload: bytes) -> int:
        scanner = {**scanner, "transport": self._transport(name)}
        this = translog.append(self.conn, destination=name, purpose=purpose, decision=decision,
                               payload=payload, task_id=task_id, artefacts=artefacts,
                               grant_ids=grant_ids, scanner=scanner, reason=reason, at=self.clock())
        return self.conn.execute("SELECT seq FROM transmissions WHERE this_hash=? ORDER BY seq DESC "
                                 "LIMIT 1", (this,)).fetchone()[0]

    def _tool_block(self, reason: str, name: str, purpose: str, task_id, artefacts, grant_ids,
                    scanner: dict, payload: bytes) -> SendResult:
        try:
            seq = self._log_seq("blocked", name, purpose, task_id, artefacts, grant_ids, scanner,
                                reason, payload)
        except Exception:
            seq = None    # still blocked; nothing was sent
        return SendResult(sent=False, reason=reason, transmission_seq=seq)

    # -- the only network calls ------------------------------------------------------
    def _call_tool(self, dest: Destination, parts: urllib.parse.SplitResult, address: str,
                   port: int, payload: bytes, record: Callable[[str], int],
                   internal_error: Callable[[], SendResult]) -> SendResult:
        """One request to the checked address. No proxy, no redirect (a 3xx is returned as its
        status), the reply read up to the cap plus one byte and cut to the cap.

        `timeout_s` is a total deadline from the connect on: a connection that supports
        `set_deadline` bounds each socket operation by what is left, and whatever the connection,
        passing the deadline ends the call with `TOOL_TIMEOUT` and no body. `record(reason)` writes
        the call's one "sent" row: after a failed connect (nothing of the request left) with a
        reason ending in `NOT_DELIVERED`, otherwise before the request with an empty reason; if it
        cannot be written nothing is sent and the call ends as `internal_error()`."""
        t = dest.tool
        deadline = self.monotonic() + float(t.timeout_s)
        target = parts.path
        headers = {"Host": parts.netloc, "User-Agent": "hera-toolpack/1"}
        if t.method == "GET":
            body = None
            if payload:
                target += "?" + payload.decode("ascii")
        else:
            body = payload
            headers["Content-Type"] = "application/json"
        headers.update(dest.headers)

        def failure(e: BaseException) -> str:
            if isinstance(e, TimeoutError) or self.monotonic() >= deadline:
                return TOOL_TIMEOUT
            return f"transport error: {type(e).__name__}"
        c = None
        try:
            c = self.connector(address, port, parts.hostname, float(t.timeout_s))
            set_deadline = getattr(c, "set_deadline", None)
            if callable(set_deadline):
                set_deadline(deadline, self.monotonic)
            c.connect()
            if self.monotonic() >= deadline:
                raise TimeoutError("tool call deadline passed")
        except Exception as e:          # nothing of the request has left yet
            self._close(c)
            reason = failure(e)
            try:
                seq = record(f"{reason}; {NOT_DELIVERED}")
            except Exception:
                return internal_error()
            return SendResult(sent=False, reason=reason, transport_error=True,
                              may_have_arrived=False, transmission_seq=seq)
        try:
            seq = record("")
        except Exception:
            self._close(c)
            return internal_error()
        try:
            c.request(t.method, target, body=body, headers=headers)
            resp = c.getresponse()
            status = resp.status
            data = resp.read(t.max_response_bytes + 1)
            if self.monotonic() > deadline:          # never hand over a reply that came too late
                raise TimeoutError("tool call deadline passed")
        except Exception as e:
            return SendResult(sent=False, reason=failure(e), transport_error=True,
                              may_have_arrived=True, transmission_seq=seq)
        finally:
            self._close(c)
        truncated = len(data) > t.max_response_bytes
        return SendResult(sent=True, status=status, body=data[:t.max_response_bytes],
                          truncated=truncated, transmission_seq=seq)

    @staticmethod
    def _close(c) -> None:
        try:
            if c is not None:
                c.close()
        except Exception:
            pass

    def _post(self, dest: Destination, payload: bytes, *, record: Callable[[str], None] | None = None,
              refuse: Callable[[str], SendResult] | None = None) -> SendResult:
        """The one transport of `send`. A worker destination goes to `_post_worker` and needs the
        `record`/`refuse` callbacks that write its transmission row; without them nothing is sent.
        No proxy (environment or system settings), no redirect. The read deadline is the
        destination's `timeout_s` when it has one, else the Gateway's `timeout`."""
        if dest.worker is not None:
            if record is None or refuse is None:
                return SendResult(sent=False, reason="internal error")
            try:
                return self._post_worker(dest, payload, record, refuse)
            except Exception:
                return SendResult(sent=False, reason="internal error")
        # an explicit ProxyHandler replaces the default one, so ambient proxy settings are never
        # used: a proxy would carry a local send, which skipped every label and scanner check, off
        # this machine. Only an explicit HERA_HTTPS_PROXY is honoured, and only for remote https.
        try:
            req = urllib.request.Request(dest.url, data=payload, method="POST",
                                         headers=dict(dest.headers))
            proxies = remote_proxy_for(dest)
        except ValueError as e:     # a URL urlsplit rejects, or ProxyUnsupported: nothing was sent
            return SendResult(sent=False, reason=f"transport error: {type(e).__name__}",
                              transport_error=True, may_have_arrived=False)
        if self.native is not None and self.native.carries(proxies):   # the Rust child (D-PROXY)
            return self.native.post(self, dest, payload, proxies)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler(proxies), _NoRedirect)
        timeout = dest.timeout_s if dest.timeout_s is not None else self.timeout
        try:
            with opener.open(req, timeout=timeout) as resp:
                return SendResult(sent=True, status=resp.status, body=resp.read())
        except urllib.error.HTTPError as e:
            try:
                err_body = e.read()
            except Exception as e2:                      # the error body was cut short or stalled
                return SendResult(sent=False, reason=f"transport error: {type(e2).__name__}",
                                  transport_error=True, may_have_arrived=True)
            return SendResult(sent=True, status=e.code, body=err_body)
        except Exception as e:
            cause = e.reason if isinstance(e, urllib.error.URLError) else e
            reason = (TOOL_TIMEOUT if isinstance(cause, (TimeoutError, socket.timeout))
                      else f"transport error: {type(e).__name__}")
            return SendResult(sent=False, reason=reason,
                              transport_error=True, may_have_arrived=_may_have_arrived(e))

    def _checked_worker_address(self, host: str, port: int) -> str:
        """An address literal is judged as it is; a name is resolved once and every answer judged.
        Private LAN addresses are fine for a worker; a local one (loopback, unspecified, multicast)
        refuses the whole name, so a tunnel to this machine is never taken for a worker."""
        try:
            ipaddress.ip_address(host)
            answers = [host]
        except ValueError:
            try:
                answers = list(self.resolver(host, port))
            except Exception:
                raise _Blocked("worker host did not resolve") from None
        if not answers:
            raise _Blocked("worker host did not resolve")
        if any(is_local_address(a) for a in answers):
            raise _Blocked("worker host resolves to a local address")
        return answers[0]

    def _post_worker(self, dest: Destination, payload: bytes, record: Callable[[str], None],
                     refuse: Callable[[str], SendResult]) -> SendResult:
        """One POST to a worker over mutual TLS (docs/DHCA-v2.md D1, D2, section 5).

        Order: check the address (refused → "blocked" row); connect and handshake (failure → "sent"
        row ending in `NOT_DELIVERED`, nothing of the request left); compare the worker's
        certificate with the pin (mismatch → "blocked" row, nothing sent); write the "sent" row;
        send; read at most `max_response_bytes` + 1 (more → body dropped, reason `oversize response`).
        `timeout_s` is one total deadline over all of it (`WORKER_TIMEOUT`). No proxy, no redirect."""
        w = dest.worker
        try:
            parts = urllib.parse.urlsplit(dest.url)
            host, port = (parts.hostname or "").rstrip("."), parts.port or 443
            address = self._checked_worker_address(host, port)
            context = worker_tls_context(w)
        except _Blocked as b:
            return refuse(b.reason)
        except Exception:
            return refuse("worker TLS setup failed")
        deadline = self.monotonic() + float(w.timeout_s)
        target = parts.path or "/"
        headers = {"Host": parts.netloc, "User-Agent": "hera-gateway/1",
                   "Content-Type": "application/octet-stream"}
        headers.update(dest.headers)

        def failure(e: BaseException) -> str:
            if isinstance(e, TimeoutError) or self.monotonic() >= deadline:
                return WORKER_TIMEOUT
            return f"transport error: {type(e).__name__}"
        c = None
        try:
            c = self.worker_connector(address, port, host, float(w.timeout_s), context)
            set_deadline = getattr(c, "set_deadline", None)
            if callable(set_deadline):
                set_deadline(deadline, self.monotonic)
            c.connect()
            if self.monotonic() >= deadline:
                raise TimeoutError("worker call deadline passed")
        except Exception as e:          # nothing of the request has left yet
            self._close(c)
            reason = failure(e)
            try:
                record(f"{reason}; {NOT_DELIVERED}")
            except Exception:
                return refuse("internal error")
            return SendResult(sent=False, reason=reason, transport_error=True, may_have_arrived=False)
        try:
            der = c.peer_certificate()
            pinned = isinstance(der, bytes) and bool(der) and content_hash(der) == w.fingerprint
        except Exception:
            pinned = False
        if not pinned:
            self._close(c)
            return refuse(PIN_MISMATCH)
        try:
            record("")
        except Exception:
            self._close(c)
            return refuse("internal error")
        try:
            c.request("POST", target, body=payload, headers=headers)
            resp = c.getresponse()
            status = resp.status
            data = resp.read(w.max_response_bytes + 1)
            if self.monotonic() > deadline:          # never hand over a reply that came too late
                raise TimeoutError("worker call deadline passed")
        except Exception as e:
            return SendResult(sent=False, reason=failure(e), transport_error=True, may_have_arrived=True)
        finally:
            self._close(c)
        if not isinstance(data, bytes) or len(data) > w.max_response_bytes:
            return SendResult(sent=True, status=status, body=b"", reason=OVERSIZE_RESPONSE)
        return SendResult(sent=True, status=status, body=data)
