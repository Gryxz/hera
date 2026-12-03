"""Local servers and invented certificates for the parity suite (tests/test_gateway_native.py).

DR-RUST-2 section 4.6 item 3 runs each scenario through the Python transport and through the
`hera-gateway` child against the same kind of server. The servers here listen on 127.0.0.1 only,
each on its own thread, and record what reached them: one `Received` per request (method, target,
headers, body) and the number of TCP connections accepted.

Kinds of server, by their TLS context:

- plain HTTP (`tls=None`): the model path;
- TLS with a leaf for an invented DNS name signed by an invented CA (`Certificates.tool_server`):
  the tool path;
- mutual TLS, TLS 1.3, with a self-signed P-256 certificate (`Certificates.worker_server`): the
  worker path; the same restricted to TLS 1.2 (`Certificates.worker_server_tls12`).

Behaviours (`Server.behaviour`): `OK` answers 200 with `body`; `REDIRECT` answers 302 with a
`Location` (which no client may follow); `STALL` reads the request and never answers; `TRUNCATED`
announces 100 bytes, sends 3 and closes. An oversized body is `OK` with a long `body`. A refused
connection is `closed_port()`.

Certificates and keys are made at test time with the `openssl` command, in a directory the test
owns. Nothing key-like is committed. This module uses `socket` and `ssl` on the server side only;
tests are outside the network isolation rule.
"""
from __future__ import annotations

import hashlib
import secrets
import socket
import ssl
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path

OK, REDIRECT, STALL, TRUNCATED = "ok", "redirect", "stall", "truncated"
BEHAVIOURS = (OK, REDIRECT, STALL, TRUNCATED)

_IO_TIMEOUT_S = 10.0           # no server thread waits longer than this on one socket operation
_ACCEPT_POLL_S = 0.05
_MAX_HEAD_LINES = 100
_MAX_LINE = 65_536

# Extensions for `openssl req -x509` and `openssl x509 -req`. `-config` replaces the system file,
# so no default extension is added twice. Python 3.13's default context checks strictly
# (VERIFY_X509_STRICT): the leaf needs an authority key identifier and the CA key usage.
_OPENSSL_CONFIG = """\
[req]
distinguished_name = dn
[dn]
[ca]
basicConstraints = critical, CA:TRUE
keyUsage = critical, keyCertSign, cRLSign
subjectKeyIdentifier = hash
[leaf]
basicConstraints = critical, CA:FALSE
keyUsage = critical, digitalSignature
extendedKeyUsage = serverAuth
subjectAltName = DNS:{host}
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid
[self]
basicConstraints = critical, CA:TRUE
keyUsage = critical, digitalSignature, keyCertSign
subjectKeyIdentifier = hash
"""


# ---- certificates ------------------------------------------------------------------------------
@dataclass(frozen=True)
class Certificates:
    """Invented certificates and keys, as PEM files in one directory.

    `ca`: the CA that signed `tool` (the leaf for `tool_host`). `worker` and `client` are
    self-signed P-256 pairs: the worker's server certificate and the coordinator's client
    certificate. `worker_pin` is the SHA-256 of the worker certificate's DER, as
    `WorkerEndpoint.fingerprint` holds it."""
    directory: Path
    tool_host: str
    ca: Path
    tool: Path
    tool_key: Path
    worker: Path
    worker_key: Path
    client: Path
    client_key: Path

    @property
    def worker_pin(self) -> str:
        return certificate_sha256(self.worker)

    def tool_server(self) -> ssl.SSLContext:
        """The tool server's context: the leaf for `tool_host`, TLS 1.2 and 1.3."""
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(self.tool, self.tool_key)
        return ctx

    def tool_client(self) -> ssl.SSLContext:
        """A default client context that trusts the invented CA and nothing else."""
        return ssl.create_default_context(cafile=str(self.ca))

    def worker_server(self, *, tls12: bool = False) -> ssl.SSLContext:
        """A worker's mutual-TLS context: TLS 1.3 only (or TLS 1.2 only with `tls12`), and a
        client certificate required and checked against the coordinator's."""
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        if tls12:
            ctx.minimum_version = ctx.maximum_version = ssl.TLSVersion.TLSv1_2
        else:
            ctx.minimum_version = ssl.TLSVersion.TLSv1_3
        ctx.load_cert_chain(self.worker, self.worker_key)
        ctx.verify_mode = ssl.CERT_REQUIRED
        ctx.load_verify_locations(cafile=str(self.client))
        return ctx

    def worker_server_tls12(self) -> ssl.SSLContext:
        return self.worker_server(tls12=True)


def certificate_sha256(pem_file: Path) -> str:
    """The SHA-256 of the DER form of the first certificate in `pem_file`, in lower-case hex."""
    der = ssl.PEM_cert_to_DER_cert(Path(pem_file).read_text())
    return hashlib.sha256(der).hexdigest()


def make_certificates(openssl: str, directory: Path, tool_host: str) -> Certificates:
    """Make every certificate and key the suite needs in `directory` with `openssl` (EC P-256,
    valid for two days). Raises `subprocess.CalledProcessError` if openssl refuses a step."""
    directory.mkdir(parents=True, exist_ok=True)
    config = directory / "openssl.cnf"
    config.write_text(_OPENSSL_CONFIG.format(host=tool_host))
    files = {name: directory / name for name in (
        "ca.crt", "ca.key", "tool.csr", "tool.crt", "tool.key", "worker.crt", "worker.key",
        "client.crt", "client.key")}

    def run(*args: str) -> None:
        subprocess.run([openssl, *args], check=True, capture_output=True, timeout=60)

    def self_signed(crt: str, key: str, cn: str, extensions: str) -> None:
        run("req", "-x509", "-config", str(config), "-extensions", extensions, "-newkey", "ec",
            "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", "2",
            "-subj", f"/CN={cn}", "-keyout", str(files[key]), "-out", str(files[crt]))

    self_signed("ca.crt", "ca.key", "invented parity CA", "ca")
    run("req", "-new", "-config", str(config), "-newkey", "ec",
        "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-subj", f"/CN={tool_host}",
        "-keyout", str(files["tool.key"]), "-out", str(files["tool.csr"]))
    run("x509", "-req", "-in", str(files["tool.csr"]), "-CA", str(files["ca.crt"]),
        "-CAkey", str(files["ca.key"]), "-set_serial", str(secrets.randbits(63)), "-days", "2",
        "-extfile", str(config), "-extensions", "leaf", "-out", str(files["tool.crt"]))
    self_signed("worker.crt", "worker.key", "invented parity worker", "self")
    self_signed("client.crt", "client.key", "invented parity coordinator", "self")
    return Certificates(directory=directory, tool_host=tool_host, ca=files["ca.crt"],
                        tool=files["tool.crt"], tool_key=files["tool.key"],
                        worker=files["worker.crt"], worker_key=files["worker.key"],
                        client=files["client.crt"], client_key=files["client.key"])


# ---- servers -----------------------------------------------------------------------------------
@dataclass(frozen=True)
class Received:
    """One request as it reached a server. `headers` keeps names as sent, in order."""
    method: str
    target: str
    headers: tuple[tuple[str, str], ...]
    body: bytes


class Server:
    """One listening socket on 127.0.0.1 and the thread that serves it.

    `behaviour` is one of `BEHAVIOURS`; `body` is what `OK` and `REDIRECT` answer with;
    `location` is the `Location` of `REDIRECT`. `tls` wraps every accepted connection (a failed
    handshake is counted as a connection and ends it). `close` stops the server, releases stalled
    connections and waits for the threads."""

    def __init__(self, behaviour: str = OK, *, body: bytes = b"ok",
                 tls: ssl.SSLContext | None = None,
                 location: str = "http://127.0.0.1:9/elsewhere") -> None:
        if behaviour not in BEHAVIOURS:
            raise ValueError(f"unknown behaviour {behaviour!r}")
        self.behaviour, self.body, self.tls, self.location = behaviour, body, tls, location
        self.connections = 0
        self.requests: list[Received] = []
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._threads: list[threading.Thread] = []
        self._listener = socket.create_server(("127.0.0.1", 0))
        self._listener.settimeout(_ACCEPT_POLL_S)
        self.port: int = self._listener.getsockname()[1]
        self._spawn(self._accept_loop)

    def url(self, path: str = "/") -> str:
        scheme = "http" if self.tls is None else "https"
        return f"{scheme}://127.0.0.1:{self.port}{path}"

    def take(self) -> tuple[list[Received], int]:
        """The requests and connection count recorded so far, which are then reset, so that a
        second client can be measured against the same server."""
        with self._lock:
            taken = (self.requests, self.connections)
            self.requests, self.connections = [], 0
        return taken

    def close(self) -> None:
        self._stop.set()
        for thread in list(self._threads):
            thread.join(timeout=_IO_TIMEOUT_S)
        self._listener.close()

    # -- serving
    def _spawn(self, target, *args) -> None:
        thread = threading.Thread(target=target, args=args, daemon=True)
        self._threads.append(thread)
        thread.start()

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                sock, _ = self._listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            with self._lock:
                self.connections += 1
            self._spawn(self._serve, sock)

    def _serve(self, sock: socket.socket) -> None:
        sock.settimeout(_IO_TIMEOUT_S)
        try:
            if self.tls is not None:
                sock = self.tls.wrap_socket(sock, server_side=True)
            with sock.makefile("rb") as reader:
                request = read_request(reader)
            if request is None:
                return
            with self._lock:
                self.requests.append(request)
            self._answer(sock)
        except (OSError, ValueError):
            pass                    # a refused handshake or a client that went away
        finally:
            sock.close()

    def _answer(self, sock: socket.socket) -> None:
        if self.behaviour == STALL:
            self._stop.wait()
            return
        if self.behaviour == TRUNCATED:
            sock.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\nabc")
            return
        status = "302 Found" if self.behaviour == REDIRECT else "200 OK"
        head = [f"HTTP/1.1 {status}", f"Content-Length: {len(self.body)}",
                "Content-Type: application/octet-stream", "Connection: close"]
        if self.behaviour == REDIRECT:
            head.append(f"Location: {self.location}")
        sock.sendall(("\r\n".join(head) + "\r\n\r\n").encode("ascii") + self.body)


def read_request(reader) -> Received | None:
    """One HTTP/1.1 request from `reader`, or None if the client sent nothing at all. The body
    is read by `Content-Length`; a request with none has an empty body."""
    line = reader.readline(_MAX_LINE)
    if not line:
        return None
    method, target, _version = line.decode("latin-1").rstrip("\r\n").split(" ", 2)
    headers: list[tuple[str, str]] = []
    for _ in range(_MAX_HEAD_LINES):
        line = reader.readline(_MAX_LINE).decode("latin-1").rstrip("\r\n")
        if not line:
            break
        name, _, value = line.partition(":")
        headers.append((name, value.strip()))
    length = next((int(v) for n, v in headers if n.lower() == "content-length"), 0)
    return Received(method, target, tuple(headers), reader.read(length) if length else b"")


def closed_port() -> int:
    """A port on 127.0.0.1 that nothing listens on (bound, then released)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
