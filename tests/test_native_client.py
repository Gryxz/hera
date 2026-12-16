"""R4: the Python client of the `hera-gateway` child (DR-RUST-2 sections 3.3 to 3.5, 4.4, 4.5, 12).

Most tests drive `tests/fixtures/fake_gateway_child.py`, a Python stand-in that speaks protocol 1
and never touches a network. The tests at the end start the real binary: they skip when it is not
built and fail instead when HERA_REQUIRE_NATIVE=1. Point HERA_GATEWAY_BIN at
`rust/target/<profile>/hera-gateway` to run them. Keys, certificates and hosts are invented.
"""
import hashlib
import http.client
import io
import json
import os
import re
import socket
import ssl
import stat
import struct
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from hera.privacy import native, translog
from hera.privacy.gateway import (NOT_DELIVERED, OVERSIZE_RESPONSE, PIN_MISMATCH, TOOL_TIMEOUT,
                                  Destination, Gateway, Segment, ToolEndpoint, WorkerEndpoint)
from hera.privacy.grants import GrantStore
from hera.privacy.labels import LabelStore, label_bytes
from hera.privacy.policy import Policy
from hera.store import db
from hera.types import RepoClass

FAKE = Path(__file__).resolve().parent / "fixtures" / "fake_gateway_child.py"
CODES_RS = Path(__file__).resolve().parents[1] / "rust" / "crates" / "hera-ipc" / "src" / "codes.rs"
# Read before the autouse fixture clears the environment: the tests of the real binary use them.
REAL_BINARY = os.environ.get("HERA_GATEWAY_BIN")
REQUIRE_NATIVE = os.environ.get("HERA_REQUIRE_NATIVE") == "1"

MODEL_KEY = "Bearer invented-model-key-41c7"
TOOL_KEY = "Bearer invented-tool-key-9d02"
WORKER_KEY = "Bearer invented-worker-key-3e88"
SECRETS = (MODEL_KEY, TOOL_KEY, WORKER_KEY)
PUBLIC_IP = "93.184.216.34"
LAN = "192.168.50.20"
TOOL_URL = "https://pkgindex.example/api/v1/lookup"
WORKER_URL = "https://pc-1.lan.invented:8443/v1/dhca"
WORKER_DER = b"invented-worker-certificate-der"
OTHER_DER = b"invented-other-certificate-der"
WORKER_PIN = hashlib.sha256(WORKER_DER).hexdigest()

# An invented, self-signed EC P-256 certificate and key (the coordinator pair of
# tests/test_gateway_worker.py): `worker_tls_context` must be able to load the client files.
_CLIENT_CRT = ("MIIBlTCCATugAwIBAgIUfST0WoC/W28T4YpNjJ41F6b9icYwCgYIKoZIzj0E"
    "AwIwHzEdMBsGA1UEAwwUaW52ZW50ZWQtY29vcmRpbmF0b3IwIBcNMjYxMTIz"
    "MTExMTQxWhgPMjEyNjEwMzAxMTExNDFaMB8xHTAbBgNVBAMMFGludmVudGVk"
    "LWNvb3JkaW5hdG9yMFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEY7EWxrNY"
    "Gc9pA/skkZ017nwWBGMoV+oow1xP6/v0vVikf6eCMvsPBGCfnjkQ5y/IMZBE"
    "Y9ZN+7M+7M9yCNqPu6NTMFEwHQYDVR0OBBYEFCdJ5ij5EVUgHGcTzriUSXqy"
    "VF+DMB8GA1UdIwQYMBaAFCdJ5ij5EVUgHGcTzriUSXqyVF+DMA8GA1UdEwEB"
    "/wQFMAMBAf8wCgYIKoZIzj0EAwIDSAAwRQIgPYYO+jcTwdAp/n35pP/ux5ky"
    "8MYd443lpJsHmJDtEy8CIQCf9hjbMr66bU+k+UMtXvtpkJ3NsrD3eM7z32JU"
    "3jKEog==")
_CLIENT_KEY = ("MIGHAgEAMBMGByqGSM49AgEGCCqGSM49AwEHBG0wawIBAQQgdLMcUfPXjO+j"
    "CJY3DsTqVSwHLT1TnxMHlWxBVaIanXmhRANCAARjsRbGs1gZz2kD+ySRnTXu"
    "fBYEYyhX6ijDXE/r+/S9WKR/p4Iy+w8EYJ+eORDnL8gxkERj1k37sz7sz3II"
    "2o+7")

posix_only = pytest.mark.skipif(os.name == "nt", reason="the fake binary is a shell script")


def _pem(kind: str, b64: str) -> str:
    lines = [b64[i:i + 64] for i in range(0, len(b64), 64)]
    return "\n".join([f"-----BEGIN {kind}-----", *lines, f"-----END {kind}-----", ""])


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    """Every test starts from HERA_GATEWAY=python with no binary or proxy set, and ends with no
    shared child left running."""
    for name in ("HERA_GATEWAY_BIN", "HERA_HTTPS_PROXY", "FAKE_GATEWAY_SCRIPT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HERA_GATEWAY", "python")
    yield
    native.shutdown()


# ---- the fake child ---------------------------------------------------------------------------
def write_script(tmp_path, **script) -> tuple[str, Path]:
    log = tmp_path / "fake-log.jsonl"
    path = tmp_path / "fake-script.json"
    path.write_text(json.dumps({"log": str(log), **script}))
    return str(path), log


@pytest.fixture
def clients():
    made = []

    def make(tmp_path, *, allow_test_binary=False, **script):
        path, log = write_script(tmp_path, **script)
        client = native.Client([sys.executable, str(FAKE)], allow_test_binary=allow_test_binary,
                               extra_env={"FAKE_GATEWAY_SCRIPT": path})
        made.append(client)
        return client, log
    yield make
    for client in made:
        client.close()


def fake_binary(tmp_path, monkeypatch, *, exit_status=None, **script) -> tuple[str, Path]:
    """An executable that runs the fake child (or just exits), set as HERA_GATEWAY_BIN."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    path, log = write_script(tmp_path, **script)
    monkeypatch.setenv("FAKE_GATEWAY_SCRIPT", path)
    run = f"exit {exit_status}" if exit_status is not None else f'exec "{sys.executable}" "{FAKE}"'
    binary = tmp_path / "hera-gateway"
    binary.write_text(f"#!/bin/sh\n{run}\n")
    binary.chmod(binary.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("HERA_GATEWAY_BIN", str(binary))
    return str(binary), log


def entries(log: Path) -> list[dict]:
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text().splitlines()]


def frames_of(log: Path, kind: str) -> list[dict]:
    return [e for e in entries(log) if e["header"]["type"] == kind]


# ---- gateways ---------------------------------------------------------------------------------
def certs(tmp_path) -> tuple[str, str]:
    crt, key = tmp_path / "client.crt", tmp_path / "client.key"
    crt.write_text(_pem("CERTIFICATE", _CLIENT_CRT))
    key.write_text(_pem("PRIVATE KEY", _CLIENT_KEY))
    return str(crt), str(key)


def model_dest(url="http://127.0.0.1:9/v1/chat", **kw) -> Destination:
    return Destination("prov", url, {"Authorization": MODEL_KEY}, local=True, **kw)


def tool_dest(cap=64 * 1024) -> Destination:
    return Destination("tool:pkgdocs", TOOL_URL, {"Authorization": TOOL_KEY},
                       tool=ToolEndpoint("GET", 20, cap, ("package",)))


def worker_dest(tmp_path, cap=2_000_000) -> Destination:
    crt, key = certs(tmp_path)
    return Destination("w", WORKER_URL, {"Authorization": WORKER_KEY},
                       worker=WorkerEndpoint(WORKER_PIN, crt, key, timeout_s=30, max_response_bytes=cap))


def gateway(conn, dests: dict, **seams) -> Gateway:
    return Gateway(conn, LabelStore(conn), GrantStore(conn), dests, scanners=[lambda d: []],
                   clock=lambda: 1000.0, monotonic=lambda: 100.0, timeout=5, **seams)


def native_gateway(conn, client, dests: dict) -> Gateway:
    gw = gateway(conn, dests)
    native.NativeTransport(client).attach(gw)
    return gw


POLICY = Policy(repos={"pub": (None, RepoClass.PUBLIC)})


def send_model(gw):
    return gw.send("prov", [Segment("m", b"model payload")], purpose="p", task_id="t1")


def send_tool(gw):
    label_bytes(gw.labels, POLICY, artefact_id="req", repo_id="pub", data=b"package=demo")
    return gw.send_tool("tool:pkgdocs", [Segment("req", b"package=demo")],
                        params={"package": "demo"}, purpose="tool:x", task_id="t1")


def send_worker(gw):
    label_bytes(gw.labels, POLICY, artefact_id="a", repo_id="pub", data=b"hello worker")
    return gw.send("w", [Segment("a", b"hello worker")], purpose="dhca:probe", task_id="t1")


def rows(conn) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT * FROM transmissions ORDER BY seq")]


def without_transport(written: list[dict], transport: str) -> list[dict]:
    """`written` as the log would hold it without the `transport` key of `scanner_json` (R7-A,
    decision 9). Every row must name `transport` and the chain must verify as written; the hashes
    are then recomputed without the key, so comparing two results still covers every other field,
    `prev_hash` and `this_hash` included."""
    bare_rows, prev, bare_prev = [], translog.GENESIS, translog.GENESIS
    for row in written:
        assert (row["prev_hash"], row["this_hash"]) == (prev, translog._digest(prev, row))
        prev = row["this_hash"]
        scanner = json.loads(row["scanner_json"])
        assert scanner.pop("transport", None) == transport
        bare = {**row, "scanner_json": json.dumps(scanner, sort_keys=True), "prev_hash": bare_prev}
        bare["this_hash"] = bare_prev = translog._digest(bare_prev, bare)
        bare_rows.append(bare)
    return bare_rows


# ---- Python-transport seams for the parity tests ----------------------------------------------
class PyResponse:
    def __init__(self, status, body, error=None):
        self.status, self._body, self._error = status, body, error

    def read(self, n=None):
        if self._error:
            raise self._error
        return self._body if n is None else self._body[:n]


class PyConnection:
    """What `_PinnedHTTPSConnection` would do, scripted: an error on connect or on the response."""

    def __init__(self, *, connect_error=None, status=200, body=b"ok", read_error=None, der=WORKER_DER):
        self.connect_error, self.status, self.body = connect_error, status, body
        self.read_error, self.der = read_error, der

    def connect(self):
        if self.connect_error:
            raise self.connect_error

    def peer_certificate(self):
        return self.der

    def request(self, method, target, body=None, headers=None):
        pass

    def getresponse(self):
        return PyResponse(self.status, self.body, self.read_error)

    def close(self):
        pass


def python_seams(answers, **behaviour) -> dict:
    return {"resolver": lambda host, port: list(answers),
            "connector": lambda a, p, h, t: PyConnection(**behaviour),
            "worker_connector": lambda a, p, h, t, c: PyConnection(**behaviour)}


# ==== framing ==================================================================================
def test_frames_round_trip_and_keep_the_limits():
    frame = native.encode_frame({"type": "closed", "id": 7}, b"")
    header, body = native.read_frame(io.BytesIO(frame))
    assert json.loads(header) == {"type": "closed", "id": 7} and body == b""
    assert native.read_frame(io.BytesIO(b"")) is None                      # clean end of stream
    with pytest.raises(native.NativeGatewayError):
        native.encode_frame({"type": "exchange", "pad": "x" * native.MAX_HEADER_LEN})
    with pytest.raises(native.NativeGatewayError):
        native.encode_frame({"type": "exchange"}, b"x" * (native.MAX_BODY_LEN + 1))
    for raw in (struct.pack(">I", 0), struct.pack(">I", native.MAX_HEADER_LEN + 1),
                struct.pack(">I", 2) + b"{}" + struct.pack(">I", native.MAX_BODY_LEN + 1),
                struct.pack(">I", 10) + b"{}", b"\x00\x00"):
        with pytest.raises(native.ProtocolError):
            native.read_frame(io.BytesIO(raw))


@pytest.mark.parametrize("header, body", [
    (b"\xff", b""), (b"[]", b""), (b'{"type": "hello"}', b""), (b'{"type": "closed"}', b""),
    (b'{"type": "closed", "id": 1, "extra": 0}', b""), (b'{"type": "closed", "id": true}', b""),
    (b'{"type": "closed", "id": -1}', b""), (b'{"type": "closed", "id": 1}', b"body"),
    (b'{"type": "failure", "id": 1, "code": "timeout", "stage": "read", "may_have_arrived": true}', b""),
    (b'{"type": "failure", "id": 1, "code": "deadline", "stage": "send", "may_have_arrived": true}', b""),
    (b'{"type": "response", "id": 1, "status": 70000, "headers": [], "address": "a", '
     b'"peer_cert_sha256": null}', b""),
])
def test_replies_outside_protocol_1_are_refused(header, body):
    with pytest.raises(native.ProtocolError):
        native.decode_reply(header, body)


def test_a_reply_with_a_body_where_protocol_1_allows_one():
    reply = native.decode_reply(b'{"type": "opened", "id": 3, "address": "192.0.2.1", '
                                b'"peer_cert_sha256": null}', b"der")
    assert reply == native.Reply("opened", {"id": 3, "address": "192.0.2.1",
                                            "peer_cert_sha256": None}, b"der")


def test_the_fake_child_ends_with_fatal_and_status_2_on_a_bad_frame(tmp_path):
    import subprocess
    path, _ = write_script(tmp_path)
    env = {**os.environ, "FAKE_GATEWAY_SCRIPT": path}
    done = subprocess.run([sys.executable, str(FAKE)], input=struct.pack(">I", 0), env=env,
                          capture_output=True, timeout=30)
    assert done.returncode == 2
    header, _ = native.read_frame(io.BytesIO(done.stdout))
    assert json.loads(header) == {"type": "fatal", "code": "frame_length"}


# ==== hello ====================================================================================
def test_hello_reads_version_and_features(tmp_path, clients):
    client, log = clients(tmp_path, version="fake-9", features=["fast"])
    client.start()
    assert client.version == "fake-9" and client.features == ("fast",)
    assert frames_of(log, "hello")[0]["header"] == {"type": "hello", "proto": 1}


@pytest.mark.parametrize("script, why", [
    ({"proto": 2}, "protocol 2"),
    ({"features": ["test-seams"]}, "test build"),
    ({"oversized": ["hello_ok"]}, "hello"),
    ({"crash": [{"spawn": 1, "on": "hello", "when": "before_reply"}]}, "hello"),
    ({"silent": ["hello"]}, "hello"),
])
def test_a_child_that_fails_hello_is_unavailable(tmp_path, clients, monkeypatch, script, why):
    monkeypatch.setattr(native, "HELLO_TIMEOUT_S", 0.5)
    client, _ = clients(tmp_path, **script)
    with pytest.raises(native.NativeGatewayUnavailable, match=why):
        client.start()


def test_a_test_build_is_used_only_when_a_test_allows_it(tmp_path, clients):
    client, log = clients(tmp_path, allow_test_binary=True, features=["test-seams"])
    client.start()
    assert client.features == ("test-seams",)


def test_test_seam_fields_are_sent_only_when_given(tmp_path):
    path, log = write_script(tmp_path, features=["test-seams"])
    plain = native.Client([sys.executable, str(FAKE)], allow_test_binary=True,
                          extra_env={"FAKE_GATEWAY_SCRIPT": path})
    seams = native.Client([sys.executable, str(FAKE)], allow_test_binary=True,
                          extra_env={"FAKE_GATEWAY_SCRIPT": path},
                          test_resolve=[("pkgindex.example", PUBLIC_IP)],
                          test_connect=[(PUBLIC_IP, "127.0.0.1:4443")], test_allow_loopback=True)
    try:
        for client in (plain, seams):
            client.resolve([], "nothing")
    finally:
        plain.close()
        seams.close()
    first, second = (e["header"] for e in frames_of(log, "configure"))
    assert first == {"type": "configure", "destinations": []}
    assert second == {"type": "configure", "destinations": [],
                      "test_resolve": [["pkgindex.example", PUBLIC_IP]],
                      "test_connect": [[PUBLIC_IP, "127.0.0.1:4443"]], "test_allow_loopback": True}


def test_the_child_environment_has_no_proxy_setting(monkeypatch):
    names = [f(n) for n in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")
             for f in (str.upper, str.lower)] + ["HERA_HTTPS_PROXY"]
    for name in names:
        monkeypatch.setenv(name, "http://127.0.0.1:3128")
    monkeypatch.setenv("HERA_KEEP_ME", "1")
    env = native.child_environment({"EXTRA": "2"})
    assert not set(names) & set(env)
    assert env["HERA_KEEP_ME"] == "1" and env["EXTRA"] == "2"


# ==== configure ================================================================================
def test_configure_maps_model_tool_and_worker_destinations(conn, tmp_path, clients):
    client, log = clients(tmp_path)
    w = worker_dest(tmp_path, cap=500)
    dests = {"prov": model_dest(timeout_s=7.5), "remote": Destination(
        "remote", "https://api.provider.example/v1/chat?beta=1", {"x-api-key": MODEL_KEY}),
             "tool:pkgdocs": tool_dest(cap=10), "w": w,
             "ftp": Destination("ftp", "ftp://files.example/x")}
    gw = native_gateway(conn, client, dests)
    assert native.child_destinations(gw) == [
        {"name": "prov", "kind": "model", "scheme": "http", "host": "127.0.0.1", "port": 9,
         "path_prefix": "/v1/chat", "secret_headers": [["Authorization", MODEL_KEY]], "local": True,
         "timeout_ms": 7500, "max_response_bytes": native.MAX_BODY_LEN},
        {"name": "remote", "kind": "model", "scheme": "https", "host": "api.provider.example",
         "port": 443, "path_prefix": "/v1/chat", "secret_headers": [["x-api-key", MODEL_KEY]],
         "local": False, "timeout_ms": 5000, "max_response_bytes": native.MAX_BODY_LEN},
        {"name": "tool:pkgdocs", "kind": "tool", "scheme": "https", "host": "pkgindex.example",
         "port": 443, "path_prefix": "/api/v1/lookup",
         "secret_headers": [["Authorization", TOOL_KEY]], "local": False, "timeout_ms": 20000,
         "max_response_bytes": 11},
        {"name": "w", "kind": "worker", "scheme": "https", "host": "pc-1.lan.invented", "port": 8443,
         "path_prefix": "/v1/dhca", "secret_headers": [["Authorization", WORKER_KEY]],
         "local": False, "timeout_ms": 30000, "max_response_bytes": 501,
         "worker": {"client_cert_path": w.worker.client_cert, "client_key_path": w.worker.client_key,
                    "pin_sha256": WORKER_PIN}},
    ]
    send_model(gw)
    configure, = frames_of(log, "configure")
    assert configure["header"]["destinations"] == native.child_destinations(gw)


def test_configure_is_sent_again_only_when_the_destinations_change(conn, tmp_path, clients):
    client, log = clients(tmp_path, replies={"exchange": [{"status": 200, "body": "ok"}]})
    gw = native_gateway(conn, client, {"prov": model_dest()})
    send_model(gw)
    send_model(gw)
    assert len(frames_of(log, "configure")) == 1
    gw.add_destination(tool_dest())
    send_model(gw)
    other = native_gateway(db.connect(":memory:"), client, {"prov": model_dest(timeout_s=3)})
    send_model(other)                                    # a second gateway sharing the child
    send_model(gw)
    names = [[d["name"] for d in e["header"]["destinations"]] for e in frames_of(log, "configure")]
    assert names == [["prov"], ["prov", "tool:pkgdocs"], ["prov"], ["prov", "tool:pkgdocs"]]


# ==== where secrets travel =====================================================================
def test_secrets_travel_only_in_configure(conn, tmp_path, clients, monkeypatch):
    client, log = clients(tmp_path, replies={
        "resolve": [{"addresses": [PUBLIC_IP]}, {"addresses": [LAN]}],
        "open": [{"der_hex": WORKER_DER.hex()}],
        "exchange": [{"status": 200, "body": "ok"}, {"status": 200, "body": "ok"},
                     {"failure": {"code": "tls_failed", "stage": "read"}}]})
    gw = native_gateway(conn, client, {"prov": model_dest(), "tool:pkgdocs": tool_dest(),
                                       "w": worker_dest(tmp_path)})
    assert send_model(gw).sent and send_tool(gw).sent
    failed = send_worker(gw)
    assert failed.reason == "transport error: SSLError"
    for e in entries(log):
        text = json.dumps(e)
        carried = [s for s in SECRETS if s in text]
        assert carried == ([] if e["header"]["type"] != "configure" else list(SECRETS)), e["header"]["type"]
    tool_exchange, = [e for e in frames_of(log, "exchange") if e["header"]["dest"] == "tool:pkgdocs"]
    names = [name.lower() for name, _ in tool_exchange["header"]["headers"]]
    assert "authorization" not in names and "host" in names
    assert "invented" not in json.dumps(rows(conn))
    monkeypatch.setenv("HERA_GATEWAY", "auto")
    assert not any(s in json.dumps(native.describe()) for s in SECRETS)


def test_exception_texts_never_carry_a_secret(tmp_path, conn, clients):
    client, _ = clients(tmp_path, replies={"open": [{"failure": {"code": "address_not_global",
                                                                  "stage": "resolve"}}]})
    gw = native_gateway(conn, client, {"tool:pkgdocs": tool_dest()})
    conn_ = gw.connector(PUBLIC_IP, 443, "pkgindex.example", 20.0)
    with pytest.raises(native.NativeGatewayError) as raised:
        conn_.connect()
    conn_.close()
    texts = [str(raised.value), repr(raised.value)]
    for bad in ({"Authorization": TOOL_KEY + "\n"}, {"Authorization": TOOL_KEY + "é€"}):
        with pytest.raises(ValueError) as raised:
            native.check_request("/api", bad)
        texts += [str(raised.value), repr(raised.value)]
    assert not any(s in t for s in SECRETS for t in texts)


# ==== selection ================================================================================
def selected(conn, **seams):
    return Gateway(conn, LabelStore(conn), GrantStore(conn), {"prov": model_dest()}, **seams)


@posix_only
@pytest.mark.parametrize("mode", ["python", "auto", "rust"])
@pytest.mark.parametrize("binary", ["present", "missing", "broken", "test-build", "old-proto"])
def test_the_selection_matrix(conn, tmp_path, monkeypatch, mode, binary):
    monkeypatch.setenv("HERA_GATEWAY", mode)
    if binary == "missing":
        monkeypatch.setenv("HERA_GATEWAY_BIN", str(tmp_path / "absent" / "hera-gateway"))
    else:
        script = {"present": {}, "broken": {}, "test-build": {"features": ["test-seams"]},
                  "old-proto": {"proto": 2}}[binary]
        fake_binary(tmp_path, monkeypatch, exit_status=1 if binary == "broken" else None, **script)
    gw = selected(conn)
    if mode == "python" or (mode == "auto" and binary != "present"):
        assert gw.native is None
        assert gw.connector.__name__ == "_pinned_connect"            # today's transport
    elif binary == "present":
        assert gw.native.client is not None and gw.native.mode == mode
        assert gw.resolver == gw.native.resolve and gw.connector == gw.native.connect_tool
        assert gw.worker_connector == gw.native.connect_worker
    else:                                                             # rust: refuse, never fall back
        assert gw.native.client is None
        r = send_model(gw)
        assert (r.sent, r.reason, r.transport_error, r.may_have_arrived) == (
            False, "transport error: NativeGatewayUnavailable", True, False)


@posix_only
@pytest.mark.parametrize("seam", ["resolver", "connector", "worker_connector"])
def test_an_injected_seam_keeps_the_python_transport(conn, tmp_path, monkeypatch, seam):
    fake_binary(tmp_path, monkeypatch)
    monkeypatch.setenv("HERA_GATEWAY", "rust")
    custom = lambda *a: None                                          # noqa: E731
    gw = selected(conn, **{seam: custom})
    assert gw.native is None and getattr(gw, seam) is custom


@pytest.mark.parametrize("value", ["RUST", "on", " auto", "native"])
def test_an_unknown_mode_fails_closed(conn, monkeypatch, value):
    monkeypatch.setenv("HERA_GATEWAY", value)
    gw = selected(conn)
    assert gw.native is not None and gw.native.client is None
    assert send_model(gw).reason == "transport error: NativeGatewayUnavailable"
    assert native.describe()["transport"] == "unavailable"


def test_the_binary_is_looked_for_in_the_package_and_never_on_path(monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path))
    (tmp_path / "hera-gateway").write_text("#!/bin/sh\n")
    expected = Path(native.__file__).resolve().parents[1] / "_native" / (
        "hera-gateway.exe" if os.name == "nt" else "hera-gateway")
    assert native.gateway_binary_path() == str(expected)
    monkeypatch.setenv("HERA_GATEWAY_BIN", "relative/gw")
    assert native.gateway_binary_path() == os.path.abspath("relative/gw")


@posix_only
def test_one_child_is_shared_and_a_refused_binary_is_not_started_again(conn, tmp_path, monkeypatch):
    _, log = fake_binary(tmp_path, monkeypatch)
    monkeypatch.setenv("HERA_GATEWAY", "auto")
    first, second = selected(conn), selected(conn)
    assert first.native.client is second.native.client and len(frames_of(log, "hello")) == 1
    native.shutdown()
    _, log = fake_binary(tmp_path / "old", monkeypatch, proto=2)
    selected(conn), selected(conn)
    assert len(frames_of(log, "hello")) == 1


@posix_only
def test_describe_reports_mode_transport_and_why(tmp_path, monkeypatch):
    assert native.describe()["transport"] == "python"
    monkeypatch.setenv("HERA_GATEWAY", "auto")
    monkeypatch.setenv("HERA_GATEWAY_BIN", str(tmp_path / "absent"))
    info = native.describe()
    assert info["transport"] == "python" and "not found" in info["reason"]
    monkeypatch.setenv("HERA_GATEWAY", "rust")
    assert native.describe()["transport"] == "unavailable"
    binary, _ = fake_binary(tmp_path, monkeypatch, version="fake-3")
    info = native.describe()
    assert info == {"mode": "rust", "binary": binary, "transport": "rust", "version": "fake-3",
                    "features": []}
    monkeypatch.setenv("HERA_HTTPS_PROXY", "http://127.0.0.1:3128")
    assert "HERA_GATEWAY=auto" in native.describe()["proxy"]
    monkeypatch.setenv("HERA_GATEWAY", "auto")
    assert native.describe()["proxy"] == "remote https model sends use the Python transport"


# ==== D-PROXY ==================================================================================
def closed_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@posix_only
@pytest.mark.parametrize("mode", ["auto", "rust"])
def test_a_send_the_proxy_applies_to(conn, tmp_path, monkeypatch, mode):
    """auto: that one send uses the Python transport; rust: it is refused before any byte, with
    the fix in the reason. Tools, workers and local models still go through the child."""
    _, log = fake_binary(tmp_path, monkeypatch)
    monkeypatch.setenv("HERA_GATEWAY", mode)
    monkeypatch.setenv("HERA_HTTPS_PROXY", f"http://127.0.0.1:{closed_port()}")
    remote = Destination("remote", "https://api.provider.invalid/v1", {"x-api-key": MODEL_KEY})
    gw = Gateway(conn, LabelStore(conn), GrantStore(conn), {"remote": remote, "prov": model_dest(),
                                                            "tool:pkgdocs": tool_dest()},
                 clock=lambda: 1000.0, timeout=5)
    label_bytes(gw.labels, POLICY, artefact_id="a", repo_id="pub", data=b"x")
    r = gw.send("remote", [Segment("a", b"x")], purpose="p")
    assert frames_of(log, "exchange") == []
    if mode == "auto":                    # urllib could not reach the (closed) proxy port
        assert gw.native.transport_for(remote) == "python"
        assert (r.reason, r.may_have_arrived) == ("transport error: URLError", False)
    else:
        assert gw.native.transport_for(remote) == "rust"
        assert r.reason == native.PROXY_NEEDS_PYTHON and not r.may_have_arrived
        assert "HERA_GATEWAY=auto or HERA_GATEWAY=python" in r.reason
    assert gw.native.transport_for(gw.destinations["prov"]) == "rust"
    assert gw.native.transport_for(gw.destinations["tool:pkgdocs"]) == "rust"
    send_model(gw)
    assert [e["header"]["dest"] for e in frames_of(log, "exchange")] == ["prov"]


@pytest.mark.parametrize("mode", ["auto", "rust"])
def test_a_malformed_url_under_a_proxy_still_writes_its_row(conn, monkeypatch, mode):
    """R7-A review: `transport_for` must not raise when the row is written. A remote URL that
    `urlsplit` rejects, with HERA_HTTPS_PROXY set, made it raise ValueError, and the blocked row
    was lost. The send is refused and its one row names the child's transport, as for any send
    no proxy applies to."""
    monkeypatch.setenv("HERA_HTTPS_PROXY", "http://127.0.0.1:9")
    bad = Destination("bad", "https://[::1/v1", {"x-api-key": MODEL_KEY})
    gw = gateway(conn, {"bad": bad})
    native.NativeTransport(None, mode=mode).attach(gw)
    assert gw.native.transport_for(bad) == "rust"
    r = gw.send("bad", [Segment("unlabelled", b"x")], purpose="p", task_id="t1")
    assert not r.sent
    row, = rows(conn)
    assert row["decision"] == "blocked" and row["reason"] == r.reason
    assert json.loads(row["scanner_json"])["transport"] == "rust"


def test_an_unusable_child_is_named_even_when_a_proxy_applies(conn):
    gw = gateway(conn, {"prov": model_dest()})
    native.NativeTransport(None).attach(gw)
    r = gw.native.post(gw, gw.destinations["prov"], b"x", {"https": "http://127.0.0.1:1"})
    assert (r.reason, r.may_have_arrived) == ("transport error: NativeGatewayUnavailable", False)


# Python's results checked by hand with urllib: http.client takes `user:pw@127.0.0.1` as the host
# and refuses the non-numeric port `pw@127.0.0.1`; `user:pw@127.0.0.1` with port 9 does not resolve.
@pytest.mark.parametrize("netloc, reason, arrived", [
    ("user:URLPASS123@127.0.0.1", "transport error: InvalidURL", True),
    ("user:URLPASS123@127.0.0.1:9", "transport error: URLError", False),
    ("URLPASS123@127.0.0.1:9", "transport error: URLError", False),
])
def test_a_model_url_with_user_information_never_reaches_a_frame(
        tmp_path, conn, clients, netloc, reason, arrived):
    client, log = clients(tmp_path)
    gw = native_gateway(conn, client, {"prov": model_dest(url=f"http://{netloc}/v1/chat")})
    r = send_model(gw)
    assert (r.reason, r.may_have_arrived) == (reason, arrived)
    assert frames_of(log, "exchange") == []
    assert "URLPASS123" not in json.dumps(entries(log))


# ==== restart and resend =======================================================================
def test_a_lost_resolve_is_restarted_once(tmp_path, conn, clients):
    client, log = clients(tmp_path, crash=[{"spawn": 1, "on": "resolve", "when": "before_reply"}])
    gw = native_gateway(conn, client, {"tool:pkgdocs": tool_dest()})
    assert gw.resolver("pkgindex.example", 443) == [PUBLIC_IP]
    assert [e["spawn"] for e in frames_of(log, "resolve")] == [1, 2]


def test_a_second_loss_in_one_call_is_an_error(tmp_path, conn, clients):
    crash = [{"spawn": n, "on": "resolve", "when": "before_reply"} for n in (1, 2)]
    client, log = clients(tmp_path, crash=crash)
    gw = native_gateway(conn, client, {"tool:pkgdocs": tool_dest()})
    with pytest.raises(native.NativeGatewayError):
        gw.resolver("pkgindex.example", 443)
    assert gw.resolver("pkgindex.example", 443) == [PUBLIC_IP]    # the next call starts afresh


def test_a_written_exchange_is_never_sent_again(tmp_path, conn, clients):
    client, log = clients(tmp_path, crash=[{"spawn": 1, "on": "exchange", "when": "before_reply"}],
                          replies={"exchange": [{"status": 200, "body": "ok"}]})
    gw = native_gateway(conn, client, {"prov": model_dest()})
    r = send_model(gw)
    assert (r.sent, r.reason, r.transport_error, r.may_have_arrived) == (
        False, "transport error: NativeGatewayError", True, True)
    assert [e["spawn"] for e in frames_of(log, "exchange")] == [1]
    assert send_model(gw).body == b"ok"                                  # the next send restarts
    assert [e["spawn"] for e in frames_of(log, "exchange")] == [1, 2]


def test_a_child_dead_before_the_write_is_restarted_and_the_exchange_sent(tmp_path, conn, clients):
    client, log = clients(tmp_path, crash=[{"spawn": 1, "on": "resolve", "when": "after_reply"}],
                          replies={"exchange": [{"status": 200, "body": "ok"}]})
    gw = native_gateway(conn, client, {"prov": model_dest()})
    client.resolve(native.child_destinations(gw), "prov")
    client._child.process.wait(timeout=10)
    assert send_model(gw).body == b"ok"
    assert [e["spawn"] for e in frames_of(log, "exchange")] == [2]


def test_a_silent_child_is_killed_and_the_exchange_may_have_arrived(tmp_path, conn, clients,
                                                                    monkeypatch):
    monkeypatch.setattr(native, "REPLY_GRACE_S", 0.2)
    client, log = clients(tmp_path, silent=["exchange"])
    gw = native_gateway(conn, client, {"prov": model_dest(timeout_s=0.1)})
    r = send_model(gw)
    assert (r.reason, r.may_have_arrived) == ("transport error: NativeGatewayError", True)
    assert len(frames_of(log, "exchange")) == 1


def test_a_reply_out_of_protocol_kills_the_child(tmp_path, conn, clients):
    client, log = clients(tmp_path, raw_reply={"exchange": {"type": "closed", "id": 999}})
    gw = native_gateway(conn, client, {"prov": model_dest()})
    client.start()
    first = client._child
    r = send_model(gw)
    assert (r.reason, r.may_have_arrived) == ("transport error: NativeGatewayError", True)
    assert first.process.poll() is not None


# ==== the (code, stage) table ==================================================================
def rust_names(enum: str) -> list[str]:
    """The wire names of one enum's `as_str` in hera-ipc's codes.rs, in declaration order."""
    text = CODES_RS.read_text(encoding="utf-8")
    block = text[text.index(f"impl {enum} {{"):]
    block = block[block.index("fn as_str"):block.index("\n    }\n")]
    return re.findall(r'Self::\w+ => "(\w+)"', block)


def test_the_code_and_stage_lists_are_those_of_hera_ipc():
    assert native.FAILURE_CODES == tuple(rust_names("FailureCode"))
    assert native.STAGES == tuple(rust_names("Stage"))


# Written out by hand from DR-RUST-2 section 12, codes.rs and hera-gateway's failure.rs (which
# classifies an I/O error at whatever stage it happened), not computed from native.py.
TRANSPORT = ("connect", "handshake", "write", "read")
EXPECTED_NAMES = {
    ("resolve_failed", "resolve"): "gaierror",
    **{("deadline", s): "TimeoutError" for s in ("resolve", *TRANSPORT)},
    **{("connect_refused", s): "ConnectionRefusedError" for s in TRANSPORT},
    ("connect_failed", "connect"): "OSError",
    ("connect_failed", "handshake"): "OSError",
    **{("connection_reset", s): "ConnectionResetError" for s in TRANSPORT},
    **{("broken_pipe", s): "BrokenPipeError" for s in TRANSPORT},
    **{("tls_failed", s): "SSLError" for s in ("handshake", "write", "read")},
    **{("certificate_invalid", s): "SSLCertVerificationError" for s in ("handshake", "write", "read")},
    ("connection_closed", "handshake"): "SSLEOFError",
    ("connection_closed", "read"): "RemoteDisconnected",
    ("write_failed", "write"): "OSError",
    ("read_failed", "read"): "OSError",
    ("malformed_response", "read"): "BadStatusLine",
    ("unknown_protocol", "read"): "UnknownProtocol",
    ("line_too_long", "read"): "LineTooLong",
    ("too_many_headers", "read"): "HTTPException",
    ("incomplete_body", "read"): "IncompleteRead",
    ("invalid_chunk_size", "read"): "ValueError",
}
# The real classes behind every name: a stand-in must carry exactly the name of its original.
REAL_CLASSES = {c.__name__: c for c in (
    socket.gaierror, TimeoutError, ConnectionRefusedError, OSError, ConnectionResetError, ssl.SSLError,
    ssl.SSLCertVerificationError, ssl.SSLEOFError, http.client.RemoteDisconnected, BrokenPipeError,
    http.client.BadStatusLine, http.client.UnknownProtocol, http.client.LineTooLong,
    http.client.HTTPException, http.client.IncompleteRead, ValueError)}


@pytest.mark.parametrize("code", native.FAILURE_CODES)
@pytest.mark.parametrize("stage", native.STAGES)
def test_every_failure_maps_to_a_python_exception_or_to_native_gateway_error(code, stage):
    expected = EXPECTED_NAMES.get((code, stage), "NativeGatewayError")
    assert native.exception_name(code, stage) == expected
    exc = native.seam_exception(code, stage)
    assert type(exc).__name__ == expected
    if expected != "NativeGatewayError":
        assert expected in REAL_CLASSES and isinstance(exc, Exception)
    arrived = stage == "read" or code == "deadline"
    model = native._model_failure(code, stage, arrived)
    if code == "deadline":
        assert model.reason == TOOL_TIMEOUT
    elif (code, stage) == ("response_too_large", "read"):
        assert (model.reason, model.may_have_arrived) == (OVERSIZE_RESPONSE, True)
    elif expected == "NativeGatewayError" and (code, stage) != ("address_not_global", "resolve"):
        assert model.reason == "transport error: NativeGatewayError"
    elif stage == "read":
        assert model.reason == f"transport error: {expected}"
    else:
        assert model.reason == "transport error: URLError"          # urllib wraps it (GW:1139)
    assert model.transport_error and not model.sent and model.may_have_arrived is arrived


def test_timeouts_are_timeout_errors_on_the_seam_path():
    assert isinstance(native.seam_exception("deadline", "read"), TimeoutError)


# ==== seams ====================================================================================
def test_requests_are_checked_as_http_client_checks_them():
    with pytest.raises(native.InvalidURL):
        native.check_request("/a b", {})
    with pytest.raises(UnicodeEncodeError):
        native.check_request("/café", {})
    with pytest.raises(ValueError, match="name"):
        native.check_request("/", {"Bad:Name": "x"})
    with pytest.raises(ValueError, match="value"):
        native.check_request("/", {"X": "a\r\nInjected: 1"})
    native.check_request("/a?b=c", {"Host": "h", "X-Num": 3, "Folded": "a\r\n b"})


def test_a_tool_call_opens_then_exchanges_on_the_held_connection(tmp_path, conn, clients):
    client, log = clients(tmp_path, replies={"exchange": [{"status": 302, "body": "moved",
                                                            "headers": [["Location", "https://x/"]]}]})
    gw = native_gateway(conn, client, {"tool:pkgdocs": tool_dest()})
    r = send_tool(gw)
    assert r.sent and r.status == 302 and r.body == b"moved"                # D-REDIRECT
    kinds = [e["header"]["type"] for e in entries(log)]
    assert kinds == ["hello", "configure", "resolve", "open", "exchange"]
    opened, = frames_of(log, "open")
    exchange, = frames_of(log, "exchange")
    assert opened["header"]["address"] == PUBLIC_IP and opened["header"]["dest"] == "tool:pkgdocs"
    assert exchange["held"] is True and exchange["header"]["id"] == opened["header"]["id"]
    assert exchange["header"]["target"] == "/api/v1/lookup?package=demo"
    assert exchange["header"]["deadline_ms"] == 20000 and opened["header"]["deadline_ms"] == 20000


def test_an_unused_connection_is_closed_and_close_never_raises(tmp_path, conn, clients):
    client, log = clients(tmp_path)
    gw = native_gateway(conn, client, {"tool:pkgdocs": tool_dest()})
    c = gw.connector(PUBLIC_IP, 443, "pkgindex.example", 20.0)
    c.connect()
    c.close()
    c.close()
    assert [e["header"]["type"] for e in entries(log)][-2:] == ["open", "close"]
    client.close()
    c.close()


def test_a_connection_that_passed_its_deadline_sends_nothing(tmp_path, conn, clients):
    client, log = clients(tmp_path)
    gw = native_gateway(conn, client, {"tool:pkgdocs": tool_dest()})
    c = gw.connector(PUBLIC_IP, 443, "pkgindex.example", 20.0)
    c.set_deadline(5.0, lambda: 9.0)
    with pytest.raises(TimeoutError):
        c.connect()
    assert frames_of(log, "open") == []


def test_the_right_destination_is_chosen_among_several_on_one_host(tmp_path, conn, clients):
    client, log = clients(tmp_path, replies={"exchange": [{"status": 200, "body": "ok"}]})
    other = Destination("tool:aaa", "https://pkgindex.example/other", {"Authorization": "Bearer o"},
                        tool=ToolEndpoint("GET", 20, 100, ("package",)))
    gw = native_gateway(conn, client, {"tool:aaa": other, "tool:pkgdocs": tool_dest()})
    assert send_tool(gw).sent
    assert [e["header"]["dest"] for e in frames_of(log, "open")] == ["tool:aaa", "tool:pkgdocs"]
    exchange, = frames_of(log, "exchange")
    assert exchange["header"]["dest"] == "tool:pkgdocs" and exchange["held"] is True


def tool_at(key: str, headers: dict, cap: int, timeout_s: float = 20) -> Destination:
    """A tool at TOOL_URL, beside `tool_dest()` (timeout 20 s)."""
    return Destination(key, TOOL_URL, headers, tool=ToolEndpoint("GET", timeout_s, cap, ("package",)))


def send_tool_both(tmp_path, clients, dests, body_size):
    """`send_tool` through the Python seams and through the fake child, with a body of
    `body_size` bytes; returns both results, both rows and the child's log."""
    py_conn = db.connect(":memory:")
    py = send_tool(gateway(py_conn, dests, **python_seams([PUBLIC_IP], body=b"x" * body_size)))
    client, log = clients(tmp_path, replies={"resolve": [{"addresses": [PUBLIC_IP]}],
                                             "exchange": [{"status": 200, "body_size": body_size}]})
    rust_conn = db.connect(":memory:")
    rust = send_tool(native_gateway(rust_conn, client, dests))
    return py, rows(py_conn), rust, rows(rust_conn), log


@pytest.mark.parametrize("other_headers", [{}, {"Authorization": TOOL_KEY}],
                         ids=["other without headers", "other with the same headers"])
@pytest.mark.parametrize("other_cap", [5, 1000])
def test_tools_sharing_a_url_give_the_python_result(tmp_path, clients, other_headers, other_cap):
    dests = {"tool:aaa": tool_at("tool:aaa", other_headers, other_cap),
             "tool:pkgdocs": tool_dest(cap=40)}
    py, py_rows, rust, rust_rows, log = send_tool_both(tmp_path, clients, dests, 50)
    assert rust == py and without_transport(rust_rows, "rust") == without_transport(py_rows, "python")
    assert rust.truncated and rust.body == b"x" * 40
    for e in entries(log):
        if e["header"]["type"] != "configure":
            assert TOOL_KEY not in json.dumps(e), e["header"]["type"]


def test_tools_sharing_a_url_with_crossed_limits_are_refused(tmp_path, clients):
    dests = {"tool:aaa": tool_at("tool:aaa", {"Authorization": TOOL_KEY}, 1000, timeout_s=5),
             "tool:pkgdocs": tool_dest(cap=40)}
    _, _, rust, rust_rows, log = send_tool_both(tmp_path, clients, dests, 50)
    assert (rust.sent, rust.reason) == (False, "transport error: NativeGatewayError")
    assert rust.may_have_arrived and rust_rows[-1]["decision"] == "sent"
    assert frames_of(log, "exchange") == []


def test_workers_sharing_a_url_with_other_pins_are_refused(tmp_path):
    crt, key = certs(tmp_path)
    other = Destination("other", WORKER_URL, {"Authorization": WORKER_KEY},
                        worker=WorkerEndpoint(hashlib.sha256(OTHER_DER).hexdigest(), crt, key,
                                              timeout_s=30, max_response_bytes=2_000_000))
    candidates = [native.child_destination("other", other, 5.0),
                  native.child_destination("w", worker_dest(tmp_path), 5.0)]
    headers = {"Host": "pc-1.lan.invented:8443", "Authorization": WORKER_KEY}
    with pytest.raises(native.NativeGatewayError) as raised:
        native._choose(candidates, "/v1/dhca", headers)
    assert WORKER_KEY not in str(raised.value)


def test_a_worker_beside_one_with_another_pin_sends_as_python_does(tmp_path, clients):
    crt, key = certs(tmp_path)
    other = Destination("a-other", "https://pc-1.lan.invented:8443/v1/other", {},
                        worker=WorkerEndpoint(hashlib.sha256(OTHER_DER).hexdigest(), crt, key,
                                              timeout_s=30, max_response_bytes=2_000_000))
    dests = {"a-other": other, "w": worker_dest(tmp_path)}
    py_conn = db.connect(":memory:")
    py = send_worker(gateway(py_conn, dests, **python_seams([LAN])))
    client, log = clients(tmp_path, replies={
        "resolve": [{"addresses": [LAN]}],
        "open": [{"failure": {"code": "pin_mismatch", "stage": "handshake"}},
                 {"der_hex": WORKER_DER.hex()}],
        "exchange": [{"status": 200, "body": "ok"}]})
    rust_conn = db.connect(":memory:")
    rust = send_worker(native_gateway(rust_conn, client, dests))
    assert rust == py and rust.sent
    assert without_transport(rows(rust_conn), "rust") == without_transport(rows(py_conn), "python")
    assert [e["header"]["dest"] for e in frames_of(log, "open")] == ["a-other", "w"]
    exchange, = frames_of(log, "exchange")
    assert exchange["header"]["dest"] == "w" and exchange["held"] is True


# ==== parity with the Python transport through a real Gateway ==================================
SCENARIOS = {
    # name: (Python seam behaviour, fake child script)
    "success": ({}, {"replies": {"exchange": [{"status": 200, "body": "ok"}]}}),
    "connect refused": ({"connect_error": ConnectionRefusedError()},
                        {"replies": {"open": [{"failure": {"code": "connect_refused", "stage": "connect"}}]}}),
    "timeout": ({"read_error": TimeoutError()},
                {"replies": {"exchange": [{"failure": {"code": "deadline", "stage": "read"}}]}}),
    "wrong pin": ({"der": OTHER_DER},
                  {"replies": {"open": [{"failure": {"code": "pin_mismatch", "stage": "handshake"}}]}}),
    "oversized body": ({"body": b"x" * 25}, {"replies": {"exchange": [{"status": 200, "body_size": 25}]}}),
}


def run_both(tmp_path, clients, dests, send, scenario, answers):
    behaviour, script = SCENARIOS[scenario]
    py_conn = db.connect(":memory:")
    py = send(gateway(py_conn, dests, **python_seams(answers, **behaviour)))
    client, log = clients(tmp_path, replies={**script.get("replies", {}),
                                             "resolve": [{"addresses": list(answers)}],
                                             "open": script.get("replies", {}).get(
                                                 "open", [{"der_hex": WORKER_DER.hex()}])})
    rust_conn = db.connect(":memory:")
    rust = send(native_gateway(rust_conn, client, dests))
    return py, rows(py_conn), rust, rows(rust_conn), log


@pytest.mark.parametrize("scenario", ["success", "connect refused", "timeout", "oversized body"])
def test_send_tool_matches_the_python_transport(tmp_path, clients, scenario):
    py, py_rows, rust, rust_rows, _ = run_both(tmp_path, clients, {"tool:pkgdocs": tool_dest(cap=10)},
                                               send_tool, scenario, [PUBLIC_IP])
    assert rust == py and without_transport(rust_rows, "rust") == without_transport(py_rows, "python")
    expected = {"success": ("sent", ""),
                "connect refused": ("sent", f"transport error: ConnectionRefusedError; {NOT_DELIVERED}"),
                "timeout": ("sent", ""), "oversized body": ("sent", "")}[scenario]
    assert (rust_rows[-1]["decision"], rust_rows[-1]["reason"]) == expected
    if scenario == "timeout":
        assert (rust.reason, rust.may_have_arrived) == (TOOL_TIMEOUT, True)
    if scenario == "oversized body":
        assert rust.truncated and rust.body == b"x" * 10


@pytest.mark.parametrize("scenario", ["success", "connect refused", "wrong pin", "timeout",
                                      "oversized body"])
def test_a_worker_send_matches_the_python_transport(tmp_path, clients, scenario):
    py, py_rows, rust, rust_rows, _ = run_both(tmp_path, clients, {"w": worker_dest(tmp_path, cap=10)},
                                               send_worker, scenario, [LAN])
    assert rust == py and without_transport(rust_rows, "rust") == without_transport(py_rows, "python")
    expected = {"success": ("sent", ""),
                "connect refused": ("sent", f"transport error: ConnectionRefusedError; {NOT_DELIVERED}"),
                "wrong pin": ("blocked", PIN_MISMATCH), "timeout": ("sent", ""),
                "oversized body": ("sent", "")}[scenario]
    assert (rust_rows[-1]["decision"], rust_rows[-1]["reason"]) == expected
    if scenario == "oversized body":
        assert (rust.sent, rust.reason, rust.body) == (True, OVERSIZE_RESPONSE, b"")


class _Answer(BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        if self.server.silent:
            threading.Event().wait(2)
            return
        self.send_response(self.server.status)
        if 300 <= self.server.status < 400:
            self.send_header("Location", "http://127.0.0.1:9/elsewhere")
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *a):
        pass


@pytest.fixture
def model_server():
    srv = HTTPServer(("127.0.0.1", 0), _Answer)
    srv.silent, srv.status = False, 200
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


@pytest.mark.parametrize("scenario", ["success", "connect refused", "timeout"])
def test_a_model_send_matches_the_python_transport(tmp_path, clients, model_server, scenario):
    port = closed_port() if scenario == "connect refused" else model_server.server_address[1]
    model_server.silent = scenario == "timeout"
    dests = {"prov": model_dest(f"http://127.0.0.1:{port}/v1/chat", timeout_s=0.3)}
    script = {"success": {"status": 200, "body": "ok"},
              "connect refused": {"failure": {"code": "connect_refused", "stage": "connect"}},
              "timeout": {"failure": {"code": "deadline", "stage": "read"}}}[scenario]
    py_conn, rust_conn = db.connect(":memory:"), db.connect(":memory:")
    py = send_model(gateway(py_conn, dests))
    client, _ = clients(tmp_path, replies={"exchange": [script]})
    rust = send_model(native_gateway(rust_conn, client, dests))
    assert rust == py
    assert without_transport(rows(rust_conn), "rust") == without_transport(rows(py_conn), "python")
    assert {"success": "", "connect refused": "transport error: URLError",
            "timeout": TOOL_TIMEOUT}[scenario] == rust.reason


def test_a_model_reply_over_the_frame_limit_is_oversize(tmp_path, conn, clients):
    client, _ = clients(tmp_path, replies={"exchange": [{"failure": {"code": "response_too_large",
                                                                     "stage": "read"}}]})
    r = send_model(native_gateway(conn, client, {"prov": model_dest()}))
    assert (r.sent, r.reason, r.may_have_arrived) == (False, OVERSIZE_RESPONSE, True)


def test_a_model_3xx_is_an_ordinary_response(tmp_path, conn, clients):
    client, log = clients(tmp_path, replies={"exchange": [{"status": 307, "body": "elsewhere",
                                                            "headers": [["Location", "https://x/"]]}]})
    r = send_model(native_gateway(conn, client, {"prov": model_dest()}))
    assert (r.sent, r.status, r.body) == (True, 307, b"elsewhere")          # D-REDIRECT
    exchange, = frames_of(log, "exchange")
    assert exchange["header"]["method"] == "POST" and exchange["body"] == "model payload"
    assert exchange["header"]["headers"] == [
        ["Host", "127.0.0.1:9"], ["User-Agent", "hera-gateway/1"],
        ["Content-Type", "application/x-www-form-urlencoded"]]


# ==== the real binary ==========================================================================
def real_binary() -> str:
    if REAL_BINARY and os.path.isfile(REAL_BINARY):
        return REAL_BINARY
    default = native.gateway_binary_path()
    if os.path.isfile(default):
        return default
    if REQUIRE_NATIVE:
        pytest.fail("hera-gateway is not built (HERA_REQUIRE_NATIVE=1)")
    pytest.skip("hera-gateway is not built; set HERA_GATEWAY_BIN")


def test_the_real_binary_says_hello(tmp_path):
    client = native.Client([real_binary()], allow_test_binary=True)
    try:
        client.start()
        assert client.version and isinstance(client.features, tuple)
    finally:
        client.close()


@pytest.mark.parametrize("scenario", ["success", "redirect", "connect refused", "timeout"])
def test_the_real_binary_matches_the_python_transport_on_a_model_send(model_server, scenario):
    """A loopback model send through the real child gives Python's SendResult and row (section
    4.6); a 3xx is an ordinary response whose Location nobody follows (D-REDIRECT)."""
    client = native.Client([real_binary()], allow_test_binary=True)
    port = closed_port() if scenario == "connect refused" else model_server.server_address[1]
    model_server.silent = scenario == "timeout"
    model_server.status = 302 if scenario == "redirect" else 200
    dests = {"prov": model_dest(f"http://127.0.0.1:{port}/v1/chat", timeout_s=0.3)}
    py_conn, rust_conn = db.connect(":memory:"), db.connect(":memory:")
    try:
        py = send_model(gateway(py_conn, dests))
        rust = send_model(native_gateway(rust_conn, client, dests))
        assert rust == py
        assert without_transport(rows(rust_conn), "rust") == without_transport(rows(py_conn), "python")
        assert not any(s in line for s in SECRETS for line in client.stderr_tail())
    finally:
        client.close()
    if scenario == "redirect":
        assert (rust.sent, rust.status, rust.body) == (True, 302, b"ok")
