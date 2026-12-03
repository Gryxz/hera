"""R7: the parity suite of DR-RUST-2 section 4.6 item 3.

Every scenario runs twice against the same kind of local server (tests/fixtures/native_servers.py):
once through the Python transport of `gateway.py` and once through the `hera-gateway` child of
`privacy/native.py`. The two `SendResult`s must be equal, the transmission rows equal field by
field (the `transport` key of `scanner_json` aside), and the servers must have received the same
request.

How each side reaches the local server while still judging a remote address:

- Python transport: the gateway's own seams. The resolver answers `PUBLIC`, and the connectors
  build `_PinnedHTTPSConnection` / `_WorkerConnection` to 127.0.0.1 and the server's port.
- Rust transport: a `test-seams` build of the child, with `test_resolve` (the host answers
  `PUBLIC`) and `test_connect` (a connection to `PUBLIC` goes to the server), attached with
  `NativeTransport.attach` to a gateway built under `HERA_GATEWAY=python`.

The model path needs no seam: its URL is loopback http on both sides.

The end of the file checks the transport's visibility (section 4.5): the `transport` key of each
row, the proxy rule D-PROXY, and the `gateway` line of `hera doctor`.

The test build comes from `$HERA_GATEWAY_SEAMS_BIN` (default
`rust/target/seams/debug/hera-gateway`, built with `cargo build -p hera-gateway --features
test-seams --target-dir target/seams`), the plain build from `$HERA_GATEWAY_BIN`. Certificates are
made with `openssl`. Without any of them the tests skip; with `HERA_REQUIRE_NATIVE=1` they fail
instead. Keys, hosts and certificates are invented.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from fixtures.native_servers import (OK, REDIRECT, STALL, TRUNCATED, Certificates, Received,
                                     Server, closed_port, make_certificates)
from hera import doctor
from hera.privacy import gateway as G
from hera.privacy import native
from hera.privacy.gateway import (NOT_DELIVERED, OVERSIZE_RESPONSE, PIN_MISMATCH, TOOL_TIMEOUT,
                                  Destination, Gateway, Segment, SendResult, ToolEndpoint,
                                  WorkerEndpoint)
from hera.privacy.grants import GrantStore
from hera.privacy.labels import LabelStore, label_bytes
from hera.privacy.policy import Policy
from hera.store import db
from hera.types import RepoClass

ROOT = Path(__file__).resolve().parents[1]
REQUIRE_NATIVE = os.environ.get("HERA_REQUIRE_NATIVE") == "1"
SEAMS_BINARY = Path(os.environ.get("HERA_GATEWAY_SEAMS_BIN")
                    or ROOT / "rust" / "target" / "seams" / "debug" / "hera-gateway")
PLAIN_BINARY = os.environ.get("HERA_GATEWAY_BIN")   # read before the autouse fixture clears it

# A global address, because the tool check refuses every non-global one, documentation ranges
# included (amendment A1, section 12.1 item 6). It is a real third-party address, so nothing may
# connect to it: the child's `test_connect` sends it to the local server, and the Python
# connectors (`python_gateway`) fail the test on any address they were not told to redirect.
# Were a seam to fail anyway, the secret header still could not leave: both sides send it only
# after the TLS handshake has verified the server against the invented CA.
PUBLIC = "93.184.216.34"
TOOL_HOST = "pkgindex.parity.test"
WORKER_HOST = "worker-1.parity.test"
SECRET = "Bearer invented-parity-key-5f1a"
POLICY = Policy(repos={"pub": (None, RepoClass.PUBLIC)})

MODEL, TOOL_GET, TOOL_POST, WORKER = "model", "tool GET", "tool POST", "worker"
ROW_FIELDS = ("at", "destination", "purpose", "task_id", "artefacts_json", "bytes",
              "grant_ids_json", "decision", "reason", "payload_hash")
UNCOMPARED_HEADERS = {"user-agent", "accept-encoding", "connection"}
STALL_TIMEOUT_S = 1.5        # also covers a debug build's TLS handshake on a busy machine


def native_unavailable(why: str):
    if REQUIRE_NATIVE:
        pytest.fail(f"{why} (HERA_REQUIRE_NATIVE=1)")
    pytest.skip(why)


@pytest.fixture(scope="module")
def seams_binary() -> str:
    if not SEAMS_BINARY.is_file():
        native_unavailable(f"no test-seams build of hera-gateway at {SEAMS_BINARY}; "
                           "set HERA_GATEWAY_SEAMS_BIN")
    return str(SEAMS_BINARY)


def plain_binary() -> str:
    if not (PLAIN_BINARY and os.path.isfile(PLAIN_BINARY)):
        native_unavailable("no plain build of hera-gateway; set HERA_GATEWAY_BIN")
    return PLAIN_BINARY


@pytest.fixture(scope="module")
def certificates(tmp_path_factory) -> Certificates:
    openssl = shutil.which("openssl")
    if openssl is None:
        native_unavailable("openssl is needed to make the invented test certificates")
    return make_certificates(openssl, tmp_path_factory.mktemp("parity-certificates"), TOOL_HOST)


@pytest.fixture(autouse=True)
def python_selected(monkeypatch):
    """Gateways are built under HERA_GATEWAY=python with no proxy, so construction attaches no
    transport; the Rust side attaches its own. No shared child outlives a test."""
    for name in ("HERA_GATEWAY_BIN", "HERA_HTTPS_PROXY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HERA_GATEWAY", "python")
    yield
    native.shutdown()


# ---- the scenario table -------------------------------------------------------------------------
@dataclass(frozen=True)
class Expect:
    """What both transports must give: a subset of the `SendResult` fields, the `(decision,
    reason)` of every row, and the number of requests the server received."""
    result: dict
    rows: tuple[tuple[str, str], ...]
    requests: int


@dataclass(frozen=True)
class Scenario:
    name: str
    path: str
    expect: Expect
    behaviour: str = OK
    body: bytes = b"ok"
    cap: int = 64 * 1024
    timeout_s: float = 10.0
    resolves_to: str = PUBLIC
    tls12: bool = False
    wrong_pin: bool = False
    refused: bool = False

    @property
    def id(self) -> str:
        return f"{self.name} ({self.path})"


def sent_row(path: str, reason: str = "") -> tuple[str, str]:
    """The "sent" row of a send that passed the decision: a loopback model send says so."""
    return ("sent", "loopback" if path == MODEL and not reason else reason)


def delivered(path: str, body: bytes, status: int = 200, **result) -> Expect:
    return Expect({"sent": True, "status": status, "body": body, "transport_error": False,
                   **result}, (sent_row(path),), 1)


def failed(path: str, reason: str, *, may_have_arrived: bool, row: str = "",
           requests: int = 1) -> Expect:
    return Expect({"sent": False, "reason": reason, "transport_error": True,
                   "may_have_arrived": may_have_arrived}, (sent_row(path, row),), requests)


def blocked(reason: str) -> Expect:
    return Expect({"sent": False, "reason": reason, "transport_error": False},
                  (("blocked", reason),), 0)


def not_delivered(path: str, name: str) -> Expect:
    """A tool or worker connection that failed before any request byte left (GW:1073-1079)."""
    reason = f"transport error: {name}"
    return failed(path, reason, may_have_arrived=False, row=f"{reason}; {NOT_DELIVERED}",
                  requests=0)


BIG_MODEL_REPLY = b"m" * (2 * 1024 * 1024)       # within the 16 MiB frame limit
SCENARIOS = (
    *(Scenario("success", path, delivered(path, b"ok"))
      for path in (MODEL, TOOL_GET, TOOL_POST, WORKER)),
    *(Scenario("redirect", path, delivered(path, b"moved", status=302), behaviour=REDIRECT,
               body=b"moved") for path in (MODEL, TOOL_GET, WORKER)),
    # A complete stall only: a reply dripped in slower than the deadline is not built, because on
    # the model path urllib's timeout is per operation (native.py, "Not reproducible exactly").
    *(Scenario("slow server", path, failed(path, TOOL_TIMEOUT, may_have_arrived=True),
               behaviour=STALL, timeout_s=STALL_TIMEOUT_S)
      for path in (MODEL, TOOL_GET, WORKER)),
    Scenario("oversized body", TOOL_GET, delivered(TOOL_GET, b"x" * 10, truncated=True),
             body=b"x" * 25, cap=10),
    Scenario("oversized body", WORKER, delivered(WORKER, b"", reason=OVERSIZE_RESPONSE),
             body=b"x" * 25, cap=10),
    Scenario("oversized body", MODEL, delivered(MODEL, BIG_MODEL_REPLY), body=BIG_MODEL_REPLY),
    Scenario("wrong pin", WORKER, blocked(PIN_MISMATCH), wrong_pin=True),
    Scenario("non-global address", TOOL_GET,
             blocked("tool host resolves to a non-global address"), resolves_to="10.0.0.5"),
    Scenario("non-global address", WORKER,
             blocked("worker host resolves to a local address"), resolves_to="127.0.0.1"),
    Scenario("TLS 1.2 worker", WORKER, not_delivered(WORKER, "SSLError"), tls12=True),
    Scenario("truncated response", MODEL,
             failed(MODEL, "transport error: IncompleteRead", may_have_arrived=True),
             behaviour=TRUNCATED),
    # http.client's read(n) returns what came before the close without IncompleteRead (GW:1084,
    # GW:1227), so the tool and worker paths deliver the 3 bytes.
    *(Scenario("truncated response", path, delivered(path, b"abc"), behaviour=TRUNCATED)
      for path in (TOOL_GET, WORKER)),
    Scenario("connect refused", MODEL,
             failed(MODEL, "transport error: URLError", may_have_arrived=False, requests=0),
             refused=True),
    *(Scenario("connect refused", path, not_delivered(path, "ConnectionRefusedError"),
               refused=True) for path in (TOOL_GET, WORKER)),
)


# ---- running one scenario through both transports -----------------------------------------------
@dataclass
class Outcome:
    """One transport's send: its result, its rows, what the server received, the child's stderr,
    and the requests the gateway made of the child (both empty for the Python transport)."""
    result: SendResult
    rows: list[dict]
    received: list[Received] = field(default_factory=list)
    connections: int = 0
    stderr: list[str] = field(default_factory=list)
    asked: list[str] = field(default_factory=list)


def server_for(scenario: Scenario, certificates: Certificates, location: str) -> Server:
    if scenario.path == MODEL:
        tls = None
    elif scenario.path == WORKER:
        tls = certificates.worker_server(tls12=scenario.tls12)
    else:
        tls = certificates.tool_server()
    return Server(scenario.behaviour, body=scenario.body, tls=tls, location=location)


def destination(scenario: Scenario, port: int, certificates: Certificates) -> Destination:
    """The scenario's destination, registered under its own name, with the secret header."""
    headers = {"Authorization": SECRET}
    if scenario.path == MODEL:
        return Destination("prov", f"http://127.0.0.1:{port}/v1/chat", headers, local=True,
                           timeout_s=scenario.timeout_s)
    if scenario.path == WORKER:
        pin = (hashlib.sha256(b"another worker").hexdigest() if scenario.wrong_pin
               else certificates.worker_pin)
        return Destination("w", f"https://{WORKER_HOST}:{port}/v1/dhca", headers,
                           worker=WorkerEndpoint(pin, str(certificates.client),
                                                 str(certificates.client_key),
                                                 timeout_s=scenario.timeout_s,
                                                 max_response_bytes=scenario.cap))
    method = "GET" if scenario.path == TOOL_GET else "POST"
    return Destination("tool:pkgdocs", f"https://{TOOL_HOST}:{port}/api/v1/lookup", headers,
                       tool=ToolEndpoint(method, scenario.timeout_s, scenario.cap, ("package",)))


def build_gateway(conn, dest: Destination, **seams) -> Gateway:
    return Gateway(conn, LabelStore(conn), GrantStore(conn), {dest.name: dest},
                   scanners=[lambda data: []], clock=lambda: 1000.0, timeout=5, **seams)


def python_gateway(conn, dest: Destination, scenario: Scenario, port: int,
                   certificates: Certificates) -> Gateway:
    """The Python transport, reaching the local server through the gateway's seams. A connection
    to `PUBLIC` goes to the server, as `test_connect` makes the child do."""
    def where(address: str, wanted_port: int) -> tuple[str, int]:
        if address != PUBLIC:     # pytest's Failed is not an Exception: the gateway cannot catch it
            pytest.fail(f"the Python transport tried to connect to {address}:{wanted_port}")
        return "127.0.0.1", port

    def connector(address, wanted_port, host, timeout):
        return G._PinnedHTTPSConnection(*where(address, wanted_port), host, timeout,
                                        context=certificates.tool_client())

    def worker_connector(address, wanted_port, host, timeout, context):
        return G._WorkerConnection(*where(address, wanted_port), host, timeout, context)

    return build_gateway(conn, dest, resolver=lambda host, p: [scenario.resolves_to],
                         connector=connector, worker_connector=worker_connector)


class AskedClient(native.Client):
    """A `native.Client` that records each request the gateway makes of the child (`resolve`,
    `open`, `exchange`, `held_exchange`), so a run can show that the child carried the send and
    not the Python transport behind it."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.asked: list[str] = []

    def resolve(self, *args, **kwargs):
        self.asked.append("resolve")
        return super().resolve(*args, **kwargs)

    def open(self, *args, **kwargs):
        self.asked.append("open")
        return super().open(*args, **kwargs)

    def exchange(self, *args, **kwargs):
        self.asked.append("exchange")
        return super().exchange(*args, **kwargs)

    def held_exchange(self, *args, **kwargs):
        self.asked.append("held_exchange")
        return super().held_exchange(*args, **kwargs)


def seams_client(binary: str, port: int, certificates: Certificates,
                 resolves_to: str = PUBLIC) -> AskedClient:
    return AskedClient([binary], allow_test_binary=True,
                       test_resolve=[(TOOL_HOST, resolves_to), (WORKER_HOST, resolves_to)],
                       test_connect=[(PUBLIC, f"127.0.0.1:{port}")],
                       extra_env={"SSL_CERT_FILE": str(certificates.ca)})


def rust_gateway(conn, dest: Destination, client: native.Client) -> Gateway:
    gw = build_gateway(conn, dest)
    assert gw.native is None, "HERA_GATEWAY=python must leave the transport to the test"
    native.NativeTransport(client).attach(gw)
    return gw


def send(gw: Gateway, scenario: Scenario) -> SendResult:
    if scenario.path == MODEL:
        return gw.send("prov", [Segment("m", b"model payload")], purpose="p", task_id="t1")
    if scenario.path == WORKER:
        label_bytes(gw.labels, POLICY, artefact_id="a", repo_id="pub", data=b"hello worker")
        return gw.send("w", [Segment("a", b"hello worker")], purpose="dhca:probe", task_id="t1")
    payload = b"package=demo" if scenario.path == TOOL_GET else b'{"package":"demo"}'
    label_bytes(gw.labels, POLICY, artefact_id="req", repo_id="pub", data=payload)
    return gw.send_tool("tool:pkgdocs", [Segment("req", payload)], params={"package": "demo"},
                        purpose="tool:lookup", task_id="t1")


def rows(conn) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT * FROM transmissions ORDER BY seq")]


def through_python(scenario: Scenario, dest: Destination, port: int,
                   certificates: Certificates) -> Outcome:
    conn = db.connect(":memory:")
    gw = python_gateway(conn, dest, scenario, port, certificates)
    assert gw.native is None, "HERA_GATEWAY=python must leave the Python transport in place"
    return Outcome(send(gw, scenario), rows(conn))


def through_rust(scenario: Scenario, dest: Destination, port: int, certificates: Certificates,
                 binary: str) -> Outcome:
    conn = db.connect(":memory:")
    client = seams_client(binary, port, certificates, scenario.resolves_to)
    try:
        result = send(rust_gateway(conn, dest, client), scenario)
        return Outcome(result, rows(conn), stderr=client.stderr_tail(), asked=client.asked)
    finally:
        client.close()


def run_both(scenario: Scenario, certificates: Certificates,
             binary: str) -> tuple[Outcome, Outcome, int]:
    """`scenario` through the Python transport, then through the child, against one server, so
    both send to the same URL. Also returns the connections the redirect target received."""
    elsewhere = Server(OK)
    server = server_for(scenario, certificates, location=elsewhere.url("/elsewhere"))
    port = closed_port() if scenario.refused else server.port
    dest = destination(scenario, port, certificates)
    try:
        py = through_python(scenario, dest, port, certificates)
        py.received, py.connections = server.take()
        rust = through_rust(scenario, dest, port, certificates, binary)
        rust.received, rust.connections = server.take()
    finally:
        server.close()
        elsewhere.close()
    return py, rust, elsewhere.connections


# ---- comparing the two outcomes -----------------------------------------------------------------
def scanner_without_transport(row: dict) -> dict:
    scanner = json.loads(row["scanner_json"])
    scanner.pop("transport", None)
    return scanner


def comparable(request: Received) -> tuple:
    """What both transports must send alike: method, target, body, and the headers apart from
    those the two HTTP stacks add of their own accord, with names compared ignoring case."""
    headers = sorted((name.lower(), value) for name, value in request.headers
                     if name.lower() not in UNCOMPARED_HEADERS)
    return request.method, request.target, request.body, headers


def assert_same_rows(py_rows: list[dict], rust_rows: list[dict]) -> None:
    for py_row, rust_row in zip(py_rows, rust_rows, strict=True):
        for name in ROW_FIELDS:
            assert rust_row[name] == py_row[name], name
        assert scanner_without_transport(rust_row) == scanner_without_transport(py_row)


def assert_expected(outcome: Outcome, expect: Expect) -> None:
    result = {name: getattr(outcome.result, name) for name in expect.result}
    assert result == expect.result
    assert tuple((r["decision"], r["reason"]) for r in outcome.rows) == expect.rows
    assert len(outcome.received) == expect.requests
    for request in outcome.received:
        assert ("authorization", SECRET) in comparable(request)[3]


def user_agent(request: Received) -> str:
    return next(value for name, value in request.headers if name.lower() == "user-agent")


def assert_each_transport_ran(scenario: Scenario, py: Outcome, rust: Outcome) -> None:
    """The child carried the Rust run and did not carry the Python one. Until the row names its
    transport (OPEN BUG R7-A) this is the proof, and the model path needs it most: its URL is
    loopback http, which urllib would post just as well if the child were skipped."""
    assert py.asked == []
    if scenario.path == MODEL:
        assert rust.asked == ["exchange"]
        # native.py, "Not reproducible exactly": the User-Agent tells the two apart on the wire.
        assert [user_agent(r) for r in rust.received] == ["hera-gateway/1"] * len(rust.received)
        assert all(user_agent(r).startswith("Python-urllib/") for r in py.received)
    else:
        # The Rust gateway has no resolver seam of the test's, so the child resolves, and every
        # request the server received came through a connection the child held.
        assert rust.asked[:1] == ["resolve"]
        assert rust.asked.count("held_exchange") == len(rust.received)


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s.id)
def test_both_transports_give_the_same_outcome(scenario, certificates, seams_binary):
    py, rust, redirected = run_both(scenario, certificates, seams_binary)

    assert_each_transport_ran(scenario, py, rust)
    assert rust.result == py.result
    assert_same_rows(py.rows, rust.rows)
    assert [comparable(r) for r in rust.received] == [comparable(r) for r in py.received]
    assert_expected(py, scenario.expect)
    assert_expected(rust, scenario.expect)
    if scenario.expect.rows[0][0] == "blocked" and scenario.name != "wrong pin":
        assert py.connections == rust.connections == 0       # refused before any connection
    assert redirected == 0                                   # D-REDIRECT: never followed
    assert not any(SECRET in line for line in rust.stderr)


# Waits for an owner decision: R4's tests/test_native_client.py compares whole rows of the two
# transports (scanner_json included), so adding the field there breaks 21 of its tests.
TRANSPORT_FIELD_PENDING = pytest.mark.xfail(
    strict=True, reason="OPEN BUG R7-A: the transport field is not in the row yet (owner decision "
                        "pending: tests/test_native_client.py compares whole rows)")


def transport_of(row: dict) -> str | None:
    return json.loads(row["scanner_json"]).get("transport")


@TRANSPORT_FIELD_PENDING
@pytest.mark.parametrize("scenario", [s for s in SCENARIOS if s.name in (
    "success", "wrong pin", "non-global address", "TLS 1.2 worker")], ids=lambda s: s.id)
def test_every_row_names_the_transport_that_carried_it(scenario, certificates, seams_binary):
    """Section 4.5: sent and blocked rows alike say `transport: rust` or `transport: python`."""
    py, rust, _ = run_both(scenario, certificates, seams_binary)
    assert [transport_of(r) for r in py.rows] == ["python"] * len(py.rows)
    assert [transport_of(r) for r in rust.rows] == ["rust"] * len(rust.rows)


# ---- cleartext, test builds, and the proxy rule -------------------------------------------------
def test_cleartext_to_a_non_local_host_is_refused_by_both(conn, certificates, seams_binary):
    """`add_destination` refuses it before any transport is asked (GW:623), and the child refuses
    it on its own when asked directly (`cleartext_refused` at stage `check`)."""
    remote = Destination("prov", f"http://{TOOL_HOST}/v1/chat", {"Authorization": SECRET})
    server = Server(OK)
    client = seams_client(seams_binary, server.port, certificates)
    try:
        for gw in (build_gateway(conn, Destination("x", "http://127.0.0.1:9/", local=True)),
                   rust_gateway(conn, Destination("x", "http://127.0.0.1:9/", local=True),
                                client)):
            with pytest.raises(ValueError, match="is remote and must use https"):
                gw.add_destination(remote)
            assert "prov" not in gw.destinations
        wanted = [native.child_destination("prov", remote, 5.0)]
        reply = client.exchange(wanted, "prov", "POST", "/v1/chat", [], b"payload", 5000)
    finally:
        client.close()
        server.close()
    assert reply.type == "failure"
    assert (reply.fields["code"], reply.fields["stage"]) == ("cleartext_refused", "check")
    assert reply.fields["may_have_arrived"] is False
    assert server.connections == 0


def test_a_test_build_is_refused_unless_the_test_allows_it(seams_binary):
    client = native.Client([seams_binary])
    try:
        with pytest.raises(native.NativeGatewayUnavailable, match="test build"):
            client.start()
    finally:
        client.close()


def test_a_plain_build_refuses_the_test_fields(certificates):
    plain = native.Client([plain_binary()])
    try:
        plain.start()
        assert native.TEST_SEAMS not in plain.features
    finally:
        plain.close()
    dest = destination(Scenario("success", TOOL_GET, delivered(TOOL_GET, b"ok")), 443,
                       certificates)
    wanted = [native.child_destination("tool:pkgdocs", dest, 5.0)]
    seamed = native.Client([plain_binary()], test_resolve=[(TOOL_HOST, PUBLIC)])
    try:
        # The plain child answers a `configure` that carries test fields with a failure.
        with pytest.raises(native.NativeGatewayError, match="answered a configure out of turn"):
            seamed.resolve(wanted, "tool:pkgdocs")
    finally:
        seamed.close()


def proxied_send(conn, client: native.Client, mode: str, proxy: Server, monkeypatch):
    """A remote https model send with HERA_HTTPS_PROXY pointing at `proxy`, under `mode`."""
    monkeypatch.setenv("HERA_HTTPS_PROXY", proxy.url())
    dest = Destination("prov", "https://api.parity.test/v1/chat", {"Authorization": SECRET})
    gw = build_gateway(conn, dest)
    native.NativeTransport(client, mode=mode).attach(gw)
    label_bytes(gw.labels, POLICY, artefact_id="m", repo_id="pub", data=b"model payload")
    return gw.send("prov", [Segment("m", b"model payload")], purpose="p", task_id="t1")


def test_under_auto_a_proxied_send_uses_the_python_transport(conn, certificates, seams_binary,
                                                             monkeypatch):
    """D-PROXY: the Python transport carries it, so the proxy sees urllib's CONNECT."""
    proxy = Server(OK)
    client = seams_client(seams_binary, proxy.port, certificates)
    try:
        result = proxied_send(conn, client, "auto", proxy, monkeypatch)
    finally:
        client.close()
        proxy.close()
    assert [(r.method, r.target) for r in proxy.requests] == [("CONNECT", "api.parity.test:443")]
    assert not any(SECRET in value for r in proxy.requests for _, value in r.headers)
    assert result.transport_error and not result.sent


def test_under_rust_a_proxied_send_is_refused_before_any_byte(conn, certificates, seams_binary,
                                                              monkeypatch):
    proxy = Server(OK)
    client = seams_client(seams_binary, proxy.port, certificates)
    try:
        result = proxied_send(conn, client, "rust", proxy, monkeypatch)
    finally:
        client.close()
        proxy.close()
    assert (result.sent, result.reason, result.may_have_arrived) == (
        False, native.PROXY_NEEDS_PYTHON, False)
    assert proxy.connections == 0


@TRANSPORT_FIELD_PENDING
@pytest.mark.parametrize("mode, transport", [("auto", "python"), ("rust", "rust")])
def test_a_proxied_send_names_its_transport_in_the_row(conn, certificates, seams_binary,
                                                       monkeypatch, mode, transport):
    """D-PROXY: under auto the row of a send the proxy applies to says python, the transport that
    carried it; under rust it says rust, whose refusal is the result."""
    proxy = Server(OK)
    client = seams_client(seams_binary, proxy.port, certificates)
    try:
        proxied_send(conn, client, mode, proxy, monkeypatch)
    finally:
        client.close()
        proxy.close()
    assert [transport_of(r) for r in rows(conn)] == [transport]


# ---- hera doctor --------------------------------------------------------------------------------
def doctor_line(monkeypatch, mode: str, binary: str | os.PathLike, proxy: str = "") -> doctor.Check:
    """`check_gateway` under `mode` with `binary` as HERA_GATEWAY_BIN, with no child running."""
    native.shutdown()
    monkeypatch.setenv("HERA_GATEWAY", mode)
    monkeypatch.setenv("HERA_GATEWAY_BIN", str(binary))
    if proxy:
        monkeypatch.setenv("HERA_HTTPS_PROXY", proxy)
    return doctor.check_gateway()


def test_doctor_says_python_when_no_binary_is_built(tmp_path, monkeypatch):
    missing = tmp_path / "hera-gateway"
    for mode in ("auto", "python"):
        line = doctor_line(monkeypatch, mode, missing)
        assert (line.id, line.status) == ("gateway", "OK") and "transport: python" in line.summary
    assert "optional" in doctor_line(monkeypatch, "auto", missing).summary


def test_doctor_fails_when_rust_is_required_and_unusable(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    line = doctor_line(monkeypatch, "rust", tmp_path / "bin" / "hera-gateway")
    assert line.status == "FAIL" and "transport: rust" in line.summary
    assert "~/bin/hera-gateway" in line.summary and str(tmp_path) not in line.summary
    assert "HERA_GATEWAY=auto" in line.fix
    unknown = doctor_line(monkeypatch, "fast", tmp_path / "hera-gateway")
    assert unknown.status == "FAIL" and "transport: rust" in unknown.summary


def test_doctor_warns_about_a_test_build_under_auto(monkeypatch, seams_binary):
    line = doctor_line(monkeypatch, "auto", seams_binary)
    assert line.status == "WARN" and "transport: python" in line.summary
    assert "test-seams" in line.summary and "test-seams" in line.fix


def test_doctor_fails_on_a_test_build_under_rust(monkeypatch, seams_binary):
    line = doctor_line(monkeypatch, "rust", seams_binary)
    assert line.status == "FAIL" and "transport: rust" in line.summary
    assert "test-seams" in line.fix and "HERA_GATEWAY=auto" in line.fix


@pytest.mark.parametrize("mode", ["auto", "rust"])
def test_doctor_shows_a_working_child_and_its_version(monkeypatch, mode):
    line = doctor_line(monkeypatch, mode, plain_binary())
    version = native.shared_client(native.gateway_binary_path()).version
    assert line.status == "OK" and "transport: rust" in line.summary and version in line.summary


@pytest.mark.parametrize("mode, status", [("auto", "OK"), ("rust", "WARN")])
def test_doctor_says_where_proxied_sends_go(monkeypatch, mode, status):
    """D-PROXY: under auto they use the Python transport; under rust they are refused."""
    line = doctor_line(monkeypatch, mode, plain_binary(), proxy="http://127.0.0.1:3128")
    assert line.status == status and "transport: rust" in line.summary
    assert ("Python transport" if mode == "auto" else "refused") in line.summary
