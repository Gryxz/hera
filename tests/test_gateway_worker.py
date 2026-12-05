"""W4.4a: the gateway as the client for worker destinations (docs/DHCA-v2.md D1, D2, section 5).

Nothing here reaches a real network: the worker path runs through the gateway's seams (`resolver`,
`worker_connector`, `monotonic`); the mTLS tests run a TLS server on 127.0.0.1 inside this process
and connect to it through `worker_connector`, while the destination itself names an invented LAN
host. Certificates and keys are invented for these tests (self-signed, EC P-256) and trust nothing.
"""
import hashlib
import json
import socket
import ssl
import threading

import pytest

from hera.dhca import protocol as P
from hera.privacy import gateway as G
from hera.privacy import translog
from hera.privacy.gateway import (Destination, Gateway, Segment, SendResult, ToolEndpoint,
                                  WorkerEndpoint)
from hera.privacy.grants import GrantStore
from hera.privacy.labels import LabelStore, content_hash, derive, label_builtin, label_bytes
from hera.privacy.policy import Policy
from hera.types import Label, RepoClass

# ---------------------------------------------------------------- invented certificates

_WORKER_CRT = ("MIIBizCCATGgAwIBAgIULAOcftK9vcn16L7eZZdo/s/PGFcwCgYIKoZIzj0E"
    "AwIwGjEYMBYGA1UEAwwPaW52ZW50ZWQtd29ya2VyMCAXDTI2MTEyMzExMTE0"
    "MVoYDzIxMjYxMDMwMTExMTQxWjAaMRgwFgYDVQQDDA9pbnZlbnRlZC13b3Jr"
    "ZXIwWTATBgcqhkjOPQIBBggqhkjOPQMBBwNCAATQFFMbjzMJKPoJmoRBmkkx"
    "agUZ27+XahA00GGVJsKP3LI8JU2y/WJqG1yz8gtRJ6d/BuOfWj3jkIWwzUWN"
    "UStyo1MwUTAdBgNVHQ4EFgQUxDwqaYhOWzwRoU3DLr2rJ+saWJgwHwYDVR0j"
    "BBgwFoAUxDwqaYhOWzwRoU3DLr2rJ+saWJgwDwYDVR0TAQH/BAUwAwEB/zAK"
    "BggqhkjOPQQDAgNIADBFAiEAtBhINlK2tFqhnq3/pTrIhX2aH0wmDJuDw/Ac"
    "QBEQ8SgCICM2PQ2mIcqzy6+ilfg53fPgVhdBdx3cMjfMU+y+t93u")
_WORKER_KEY = ("MIGHAgEAMBMGByqGSM49AgEGCCqGSM49AwEHBG0wawIBAQQgXUW29tzY9SkA"
    "K7R4JmEwlkHxF/cHRPrnFB+wscvEWsKhRANCAATQFFMbjzMJKPoJmoRBmkkx"
    "agUZ27+XahA00GGVJsKP3LI8JU2y/WJqG1yz8gtRJ6d/BuOfWj3jkIWwzUWN"
    "USty")
_OTHER_CRT = ("MIIBiTCCAS+gAwIBAgIUUWqvT6TZbKWcQCbKo4wfIu8VOk8wCgYIKoZIzj0E"
    "AwIwGTEXMBUGA1UEAwwOaW52ZW50ZWQtb3RoZXIwIBcNMjYxMTIzMTExMTQx"
    "WhgPMjEyNjEwMzAxMTExNDFaMBkxFzAVBgNVBAMMDmludmVudGVkLW90aGVy"
    "MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAE7mf3Q/sEgeaLHjDyBhQfIDhU"
    "7SMMu7gazFdYtZ+zFwsiBUfC7aJ8/XE8NLsmFfjJppztuRQU1z89rWyAP0PZ"
    "AKNTMFEwHQYDVR0OBBYEFGIMx0f4f4alqMHGNi/3BXG12/yvMB8GA1UdIwQY"
    "MBaAFGIMx0f4f4alqMHGNi/3BXG12/yvMA8GA1UdEwEB/wQFMAMBAf8wCgYI"
    "KoZIzj0EAwIDSAAwRQIhALXgPafjtCQq6IiGvaELb296o+urd7oxOfNRffZZ"
    "xFJOAiAqF3qeu8XAzipcS3E11SoWpCNSDs5fJ4m78jfmZ4rRcQ==")
_OTHER_KEY = ("MIGHAgEAMBMGByqGSM49AgEGCCqGSM49AwEHBG0wawIBAQQggmlr7qn4y2KQ"
    "Vx+R8F7FMpvQkX4PgERqftLP+uSzrEahRANCAATuZ/dD+wSB5oseMPIGFB8g"
    "OFTtIwy7uBrMV1i1n7MXCyIFR8Ltonz9cTw0uyYV+MmmnO25FBTXPz2tbIA/"
    "Q9kA")
_COORDINATOR_CRT = ("MIIBlTCCATugAwIBAgIUfST0WoC/W28T4YpNjJ41F6b9icYwCgYIKoZIzj0E"
    "AwIwHzEdMBsGA1UEAwwUaW52ZW50ZWQtY29vcmRpbmF0b3IwIBcNMjYxMTIz"
    "MTExMTQxWhgPMjEyNjEwMzAxMTExNDFaMB8xHTAbBgNVBAMMFGludmVudGVk"
    "LWNvb3JkaW5hdG9yMFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEY7EWxrNY"
    "Gc9pA/skkZ017nwWBGMoV+oow1xP6/v0vVikf6eCMvsPBGCfnjkQ5y/IMZBE"
    "Y9ZN+7M+7M9yCNqPu6NTMFEwHQYDVR0OBBYEFCdJ5ij5EVUgHGcTzriUSXqy"
    "VF+DMB8GA1UdIwQYMBaAFCdJ5ij5EVUgHGcTzriUSXqyVF+DMA8GA1UdEwEB"
    "/wQFMAMBAf8wCgYIKoZIzj0EAwIDSAAwRQIgPYYO+jcTwdAp/n35pP/ux5ky"
    "8MYd443lpJsHmJDtEy8CIQCf9hjbMr66bU+k+UMtXvtpkJ3NsrD3eM7z32JU"
    "3jKEog==")
_COORDINATOR_KEY = ("MIGHAgEAMBMGByqGSM49AgEGCCqGSM49AwEHBG0wawIBAQQgdLMcUfPXjO+j"
    "CJY3DsTqVSwHLT1TnxMHlWxBVaIanXmhRANCAARjsRbGs1gZz2kD+ySRnTXu"
    "fBYEYyhX6ijDXE/r+/S9WKR/p4Iy+w8EYJ+eORDnL8gxkERj1k37sz7sz3II"
    "2o+7")


def _pem(kind: str, b64: str) -> str:
    lines = [b64[i:i + 64] for i in range(0, len(b64), 64)]
    return "\n".join(["-----BEGIN " + kind + "-----", *lines, "-----END " + kind + "-----", ""])


def _der(b64_cert: str) -> bytes:
    return ssl.PEM_cert_to_DER_cert(_pem("CERTIFICATE", b64_cert))


WORKER_DER, OTHER_DER = _der(_WORKER_CRT), _der(_OTHER_CRT)
WORKER_PIN, OTHER_PIN = content_hash(WORKER_DER), content_hash(OTHER_DER)
URL = "https://pc-1.lan.invented:8443/v1/dhca"
LAN = "192.168.50.20"
KEY = "Bearer invented-worker-key-0000"


@pytest.fixture
def certs(tmp_path):
    out = {}
    for name, crt, key in (("worker", _WORKER_CRT, _WORKER_KEY), ("other", _OTHER_CRT, _OTHER_KEY),
                           ("coordinator", _COORDINATOR_CRT, _COORDINATOR_KEY)):
        (tmp_path / f"{name}.crt").write_text(_pem("CERTIFICATE", crt))
        (tmp_path / f"{name}.key").write_text(_pem("PRIVATE KEY", key))
        out[name] = (str(tmp_path / f"{name}.crt"), str(tmp_path / f"{name}.key"))
    return out


def endpoint(certs, **kw) -> WorkerEndpoint:
    crt, key = certs["coordinator"]
    return WorkerEndpoint(**{"fingerprint": WORKER_PIN, "client_cert": crt, "client_key": key, **kw})


# ---------------------------------------------------------------- fake connection (the seam)

class FakeResp:
    def __init__(self, status, body, log, on_read=None):
        self.status, self._body, self._log, self._on_read = status, body, log, on_read

    def read(self, n=None):
        self._log.append(("read", n))
        if self._on_read:
            self._on_read()
        return self._body if n is None else self._body[:n]


class FakeConn:
    def __init__(self, log, *, der=WORKER_DER, status=200, body=b"ok", connect_error=None,
                 on_response=None, on_read=None):
        self.log, self.der, self.status, self.body = log, der, status, body
        self.connect_error, self.on_response, self.on_read = connect_error, on_response, on_read

    def set_deadline(self, deadline, monotonic):
        self.log.append(("deadline", deadline))

    def connect(self):
        self.log.append(("connect",))
        if self.connect_error:
            raise self.connect_error

    def peer_certificate(self):
        self.log.append(("peer",))
        if isinstance(self.der, BaseException):
            raise self.der
        return self.der

    def request(self, method, target, body=None, headers=None):
        self.log.append(("request", method, target, body, dict(headers or {})))

    def getresponse(self):
        self.log.append(("response",))
        if self.on_response:
            self.on_response()
        return FakeResp(self.status, self.body, self.log, self.on_read)

    def close(self):
        self.log.append(("close",))


class Env:
    def __init__(self, conn, certs, *, worker=None, url=URL, answers=(LAN,), scanners=(), **conn_kw):
        self.conn, self.certs = conn, certs
        self.labels, self.grants = LabelStore(conn), GrantStore(conn)
        self.policy = Policy(repos={"pub": (None, RepoClass.PUBLIC), "prop": (None, RepoClass.PROPRIETARY),
                                    "sens": (None, RepoClass.SENSITIVE)})
        self.log: list = []
        self.connects: list = []
        self.resolved: list = []
        self.answers = list(answers)
        self.conn_kw = conn_kw
        self.t = [100.0]
        self.now = 1000.0

        def resolver(host, port):
            self.resolved.append((host, port))
            return list(self.answers)

        def connector(address, port, host, timeout, context):
            self.connects.append((address, port, host, timeout, context))
            return FakeConn(self.log, **self.conn_kw)

        self.gw = Gateway(conn, self.labels, self.grants,
                          {"w": Destination("w", url, {"Authorization": KEY},
                                            worker=worker or endpoint(certs))},
                          clock=lambda: self.now, resolver=resolver, worker_connector=connector,
                          monotonic=lambda: self.t[0], scanners=scanners)

    def label(self, aid, repo, data):
        label_bytes(self.labels, self.policy, artefact_id=aid, repo_id=repo, data=data)
        return Segment(aid, data)

    def rows(self):
        return [dict(r) for r in self.conn.execute("SELECT * FROM transmissions ORDER BY seq")]

    def requests(self):
        return [e for e in self.log if e[0] == "request"]


@pytest.fixture
def env(conn, certs):
    return Env(conn, certs)


def test_public_send_to_worker_goes_over_the_pinned_connection(env):
    r = env.gw.send("w", [env.label("a", "pub", b"hello worker")], purpose="dhca:probe", task_id="t1")
    assert r.sent and r.status == 200 and r.body == b"ok" and r.reason == ""
    assert env.resolved == [("pc-1.lan.invented", 8443)]
    address, port, host, timeout, context = env.connects[0]
    assert (address, port, host, timeout) == (LAN, 8443, "pc-1.lan.invented", 60.0)
    assert isinstance(context, ssl.SSLContext)
    kinds = [e[0] for e in env.log]
    assert kinds.index("peer") < kinds.index("request")            # pin checked before the request
    (_, method, target, body, headers), = env.requests()
    assert (method, target, body) == ("POST", "/v1/dhca", b"hello worker")
    assert headers["Host"] == "pc-1.lan.invented:8443" and headers["Authorization"] == KEY
    row = env.rows()[-1]
    assert row["decision"] == "sent" and row["destination"] == "w" and row["reason"] == ""
    assert row["payload_hash"] == content_hash(b"hello worker") and KEY not in json.dumps(row)


def test_worker_is_remote_for_the_gate(env):
    """D1: a worker is one more remote destination. Sensitive and unlabelled never go; proprietary
    needs a hash-bound grant naming the worker."""
    sens = env.label("s", "sens", b"raw secret notes")
    assert env.gw.send("w", [sens], purpose="p").reason == "destination not permitted for these labels"
    assert env.gw.send("w", [Segment("ghost", b"x")], purpose="p").reason == "unlabelled segment"
    prop = env.label("p", "prop", b"proprietary code")
    assert not env.gw.send("w", [prop], purpose="p").sent
    env.grants.create(content_hashes=[content_hash(b"proprietary code")], destinations=["w"],
                      purpose="p", expires_at=2000, grant_id="g1")
    assert env.gw.send("w", [prop], purpose="p").sent
    assert len(env.requests()) == 1 and len(env.connects) == 1


# ---------------------------------------------------------------- DONE 1: never local, never loopback

@pytest.mark.parametrize("url", [
    "https://127.0.0.1:8443/v1", "https://127.9.9.9/v1", "https://localhost:8443/v1",
    "https://LOCALHOST/v1", "https://localhost./v1", "https://pc.localhost/v1", "https://[::1]:8443/v1",
    "https://[::ffff:127.0.0.1]/v1", "https://0.0.0.0:8443/v1", "https://[::]/v1",
    "https://0.1.2.3/v1", "https://224.0.0.1/v1"])
def test_add_destination_refuses_a_loopback_worker_url(conn, certs, url):
    gw = Gateway(conn, LabelStore(conn), GrantStore(conn), {})
    with pytest.raises(ValueError, match="loopback host"):
        gw.add_destination(Destination("w", url, worker=endpoint(certs)))
    assert "w" not in gw.destinations


@pytest.mark.parametrize("url", ["https://127.0.0.1:8443/v1", "http://127.0.0.1:8443/v1",
                                 "https://192.168.50.20:8443/v1"])
def test_add_destination_refuses_a_local_worker(conn, certs, url):
    gw = Gateway(conn, LabelStore(conn), GrantStore(conn), {})
    with pytest.raises(ValueError, match="cannot be local"):
        gw.add_destination(Destination("w", url, local=True, worker=endpoint(certs)))
    with pytest.raises(ValueError, match="cannot be local"):            # the constructor path too
        Gateway(conn, LabelStore(conn), GrantStore(conn),
                {"w": Destination("w", url, local=True, worker=endpoint(certs))})
    assert "w" not in gw.destinations


@pytest.mark.parametrize("url, problem", [
    ("http://192.168.50.20:8443/v1", "scheme must be https"),
    ("https://user@pc-1.lan.invented/v1", "query, fragment or userinfo"),
    ("https://pc-1.lan.invented/v1?x=1", "query, fragment or userinfo"),
    ("https://pc-1.lan.invented:99999/v1", "malformed url"),
    ("https:///v1", "no host")])
def test_add_destination_refuses_other_bad_worker_urls(conn, certs, url, problem):
    gw = Gateway(conn, LabelStore(conn), GrantStore(conn), {})
    with pytest.raises(ValueError, match=problem):
        gw.add_destination(Destination("w", url, worker=endpoint(certs)))


def test_add_destination_checks_the_worker_endpoint(conn, certs):
    gw = Gateway(conn, LabelStore(conn), GrantStore(conn), {})
    bad = [dict(fingerprint="AB" * 32), dict(fingerprint="ab" * 31), dict(fingerprint="ab:" * 32),
           dict(client_cert=""), dict(client_key=""), dict(timeout_s=0), dict(timeout_s=float("inf")),
           dict(timeout_s=True), dict(max_response_bytes=0), dict(max_response_bytes=1.5)]
    for kw in bad:
        with pytest.raises(ValueError):
            gw.add_destination(Destination("w", URL, worker=endpoint(certs, **kw)))
    with pytest.raises(ValueError, match="header name"):
        gw.add_destination(Destination("w", URL, {"Host": "elsewhere"}, worker=endpoint(certs)))
    with pytest.raises(ValueError, match="tool destination"):
        gw.add_destination(Destination("tool:w", URL, worker=endpoint(certs)))
    with pytest.raises(ValueError, match="tool destination"):
        gw.add_destination(Destination("w", URL, worker=endpoint(certs),
                                       tool=ToolEndpoint("POST", 5, 100)))
    assert gw.destinations == {}
    gw.add_destination(Destination("w", URL, worker=endpoint(certs)))
    gw.add_destination(Destination("w2", "https://192.168.50.21:8443/v1", worker=endpoint(certs)))
    assert set(gw.destinations) == {"w", "w2"}


# ---------------------------------------------------------------- DONE 2: forced-in local worker

@pytest.mark.parametrize("forced", [
    dict(url="http://127.0.0.1:8443/v1", local=True),
    dict(url="https://192.168.50.20:8443/v1", local=True),
    dict(url="https://127.0.0.1:8443/v1", local=False)])
def test_forced_in_local_worker_is_blocked_before_decide_local(env, monkeypatch, forced):
    seg = env.label("a", "pub", b"public bytes")
    env.gw.destinations["w"] = Destination("w", forced["url"], local=forced["local"],
                                           worker=endpoint(env.certs))
    calls = []
    monkeypatch.setattr(env.gw, "_decide_local", lambda *a, **k: calls.append(a) or b"leak")
    r = env.gw.send("w", [seg], purpose="dhca:probe")
    assert not r.sent and r.reason == "worker destination marked local"
    assert calls == [] and env.connects == [] and env.resolved == []
    assert env.rows()[-1]["decision"] == "blocked"


def test_send_tool_never_reaches_a_worker(env):
    seg = env.label("a", "pub", b'{"q":"x"}')
    r = env.gw.send_tool("w", [seg], params={"q": "x"}, purpose="tool")
    assert not r.sent and env.connects == []


# ---------------------------------------------------------------- DONE 3: mTLS with a pinned fingerprint

def test_worker_tls_context_is_mutual_tls_with_pinning(certs):
    ctx = G.worker_tls_context(endpoint(certs))
    assert ctx.minimum_version == ssl.TLSVersion.TLSv1_3
    assert ctx.check_hostname is False and ctx.verify_mode == ssl.CERT_NONE   # identity is the pin
    with pytest.raises((OSError, ssl.SSLError)):
        G.worker_tls_context(endpoint(certs, client_cert=certs["worker"][0] + ".missing"))


class TLSWorker:
    """A one-connection TLS server on 127.0.0.1 that requires the coordinator's client certificate.
    `mode`: "reply" answers one request; "silent" reads it and never answers."""

    def __init__(self, certs, *, cert="worker", mode="reply", reply=b"pong"):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_3
        ctx.load_cert_chain(*certs[cert])
        ctx.verify_mode = ssl.CERT_REQUIRED
        ctx.load_verify_locations(certs["coordinator"][0])
        self.ctx, self.mode, self.reply = ctx, mode, reply
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.sock.settimeout(10)
        self.port = self.sock.getsockname()[1]
        self.received = b""
        self.client_der = None
        self.done = threading.Event()
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        try:
            raw, _ = self.sock.accept()
            raw.settimeout(10)
            with self.ctx.wrap_socket(raw, server_side=True) as tls:
                self.client_der = tls.getpeercert(binary_form=True)
                while b"\r\n\r\n" not in self.received:
                    chunk = tls.recv(65536)
                    if not chunk:
                        return
                    self.received += chunk
                head, _, body = self.received.partition(b"\r\n\r\n")
                length = int([l for l in head.split(b"\r\n") if l.lower().startswith(b"content-length:")][0]
                             .split(b":")[1])
                while len(body) < length:
                    chunk = tls.recv(65536)
                    if not chunk:
                        return
                    body += chunk
                    self.received += chunk
                if self.mode == "silent":
                    self.done.wait(10)
                    return
                tls.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\nConnection: close\r\n\r\n"
                            % len(self.reply) + self.reply)
        except Exception:
            pass
        finally:
            self.sock.close()

    def connector(self, seen):
        def connect(address, port, host, timeout, context):
            seen.append((address, port, host))
            return G._WorkerConnection("127.0.0.1", self.port, host, timeout, context)
        return connect

    def finish(self):
        self.done.set()
        self.thread.join(15)


def tls_gateway(conn, certs, server, seen, **worker_kw):
    labels = LabelStore(conn)
    label_builtin(labels, artefact_id="hera:test:ping", data=b"ping")
    gw = Gateway(conn, labels, GrantStore(conn),
                 {"w": Destination("w", URL, worker=endpoint(certs, **worker_kw))},
                 resolver=lambda h, p: [LAN], worker_connector=server.connector(seen))
    return gw, Segment("hera:test:ping", b"ping")


def test_real_mtls_handshake_with_the_right_pin_delivers(conn, certs):
    server, seen = TLSWorker(certs), []
    gw, seg = tls_gateway(conn, certs, server, seen)
    r = gw.send("w", [seg], purpose="dhca:probe")
    server.finish()
    assert r.sent and r.status == 200 and r.body == b"pong"
    assert seen == [(LAN, 8443, "pc-1.lan.invented")]
    assert server.client_der == _der(_COORDINATOR_CRT)          # the worker saw our client certificate
    assert server.received.startswith(b"POST /v1/dhca HTTP/1.1\r\n") and server.received.endswith(b"\r\n\r\nping")


def test_real_mtls_wrong_fingerprint_is_refused_before_any_body(conn, certs):
    server, seen = TLSWorker(certs, cert="other"), []          # a different certificate answers
    gw, seg = tls_gateway(conn, certs, server, seen)
    r = gw.send("w", [seg], purpose="dhca:probe")
    server.finish()
    assert not r.sent and r.reason == G.PIN_MISMATCH and not r.transport_error
    assert seen and server.received == b""                     # handshake only: no request byte arrived
    row = [dict(x) for x in conn.execute("SELECT * FROM transmissions")][-1]
    assert row["decision"] == "blocked" and row["reason"] == G.PIN_MISMATCH


def test_real_socket_deadline_ends_a_silent_worker(conn, certs):
    server, seen = TLSWorker(certs, mode="silent"), []
    gw, seg = tls_gateway(conn, certs, server, seen, timeout_s=0.5)
    r = gw.send("w", [seg], purpose="dhca:poll")
    server.finish()
    assert not r.sent and r.reason == G.WORKER_TIMEOUT and r.transport_error and r.may_have_arrived
    assert server.received.endswith(b"ping")


@pytest.mark.parametrize("der", [OTHER_DER, b"", None, "not bytes", RuntimeError("no certificate")])
def test_wrong_or_missing_peer_certificate_sends_nothing(conn, certs, der):
    e = Env(conn, certs, der=der)
    r = e.gw.send("w", [e.label("a", "pub", b"bytes")], purpose="p")
    assert not r.sent and r.reason == G.PIN_MISMATCH
    assert e.requests() == [] and ("close",) in e.log
    assert [x["decision"] for x in e.rows()] == ["blocked"]


def test_the_pin_is_the_destination_s_own(conn, certs):
    e = Env(conn, certs, worker=endpoint(certs, fingerprint=OTHER_PIN), der=OTHER_DER)
    assert e.gw.send("w", [e.label("a", "pub", b"bytes")], purpose="p").sent


@pytest.mark.parametrize("answers", [["127.0.0.1"], [LAN, "127.0.0.1"], ["::1"], ["::ffff:127.0.0.1"],
                                     ["0.0.0.0"], ["fe80::1%eth0"], ["not an address"]])
def test_a_name_resolving_to_this_machine_is_refused(conn, certs, answers):
    e = Env(conn, certs, answers=answers)
    r = e.gw.send("w", [e.label("a", "pub", b"bytes")], purpose="p")
    assert not r.sent and r.reason == "worker host resolves to a local address" and e.connects == []
    assert e.rows()[-1]["decision"] == "blocked"


def test_an_address_literal_is_not_resolved(conn, certs):
    e = Env(conn, certs, url="https://192.168.50.21:9443/x")
    assert e.gw.send("w", [e.label("a", "pub", b"bytes")], purpose="p").sent
    assert e.resolved == [] and e.connects[0][:3] == ("192.168.50.21", 9443, "192.168.50.21")


def test_unresolvable_name_and_bad_client_files_are_blocked(conn, certs):
    e = Env(conn, certs, answers=[])
    assert e.gw.send("w", [e.label("a", "pub", b"b")], purpose="p").reason == "worker host did not resolve"
    e2 = Env(conn, certs, worker=endpoint(certs, client_key=certs["coordinator"][1] + ".missing"))
    r = e2.gw.send("w", [e2.label("a", "pub", b"b")], purpose="p")
    assert not r.sent and r.reason == "worker TLS setup failed" and e2.connects == []


# ---------------------------------------------------------------- DONE 4: response cap and timeout

def test_response_cap_reads_cap_plus_one_and_drops_an_oversize_body(conn, certs):
    e = Env(conn, certs, worker=endpoint(certs, max_response_bytes=10), body=b"x" * 11)
    r = e.gw.send("w", [e.label("a", "pub", b"b")], purpose="p")
    assert r.sent and r.body == b"" and r.reason == G.OVERSIZE_RESPONSE and r.status == 200
    assert ("read", 11) in e.log
    e2 = Env(conn, certs, worker=endpoint(certs, max_response_bytes=10), body=b"y" * 10)
    r2 = e2.gw.send("w", [e2.label("a", "pub", b"b")], purpose="p")
    assert r2.sent and r2.body == b"y" * 10 and r2.reason == ""


def test_default_response_cap_is_two_million(conn, certs):
    assert WorkerEndpoint("ab" * 32, "c", "k").max_response_bytes == 2_000_000
    e = Env(conn, certs, body=b"z" * 2_000_001)
    r = e.gw.send("w", [e.label("a", "pub", b"b")], purpose="p")
    assert r.reason == G.OVERSIZE_RESPONSE and r.body == b"" and ("read", 2_000_001) in e.log


def test_per_destination_timeout_is_one_total_deadline(conn, certs):
    e = Env(conn, certs, worker=endpoint(certs, timeout_s=7.5))
    e.conn_kw["on_response"] = lambda: e.t.__setitem__(0, e.t[0] + 8)     # the reply comes too late
    r = e.gw.send("w", [e.label("a", "pub", b"b")], purpose="p")
    assert e.connects[0][3] == 7.5 and ("deadline", 107.5) in e.log          # not the gateway's 60 s
    assert not r.sent and r.reason == G.WORKER_TIMEOUT and r.transport_error and r.may_have_arrived
    assert r.body == b""
    assert e.rows()[-1]["decision"] == "sent" and e.rows()[-1]["reason"] == ""


@pytest.mark.parametrize(("cap", "expected"), [(1.0, 1.0), (8.0, 7.5)])
def test_worker_timeout_cap_only_shortens_the_current_call(conn, certs, cap, expected):
    e = Env(conn, certs, worker=endpoint(certs, timeout_s=7.5))
    e.conn_kw["on_response"] = lambda: e.t.__setitem__(0, e.t[0] + expected + 0.1)
    r = e.gw.send("w", [e.label("a", "pub", b"b")], purpose="p", worker_timeout_cap_s=cap)
    assert e.connects[0][3] == expected and ("deadline", 100 + expected) in e.log
    assert r.reason == G.WORKER_TIMEOUT and r.transport_error
    assert e.gw.destinations["w"].worker.timeout_s == 7.5


def test_a_slow_read_past_the_deadline_hands_over_nothing(conn, certs):
    e = Env(conn, certs, worker=endpoint(certs, timeout_s=2), body=b"late reply")
    e.conn_kw["on_read"] = lambda: e.t.__setitem__(0, e.t[0] + 3)
    r = e.gw.send("w", [e.label("a", "pub", b"b")], purpose="p")
    assert not r.sent and r.reason == G.WORKER_TIMEOUT and r.body == b""


def test_connect_failure_is_not_delivered(conn, certs):
    e = Env(conn, certs, connect_error=ConnectionRefusedError())
    r = e.gw.send("w", [e.label("a", "pub", b"b")], purpose="p")
    assert not r.sent and r.transport_error and not r.may_have_arrived
    assert r.reason == "transport error: ConnectionRefusedError" and e.requests() == []
    row = e.rows()[-1]
    assert row["decision"] == "sent" and row["reason"].endswith(G.NOT_DELIVERED)
    e2 = Env(conn, certs, connect_error=TimeoutError())
    assert e2.gw.send("w", [e2.label("a", "pub", b"b")], purpose="p").reason == G.WORKER_TIMEOUT


# ---------------------------------------------------------------- DONE 5: hidden checks and receipts

MARKER = b"HIDDEN-MARKER-5e1f0c9a"
HIDDEN_FILE = b"def test_hidden_edge_case():\n    assert solve(7) == '" + MARKER + b"'\n"
RECEIPT_JSON = '{"evidence":{"notes":["' + MARKER.decode() + '"]},"receipt":{"task_id":"t-invented"}}'


class Leaks:
    """Every place a marker could surface: transmission rows, results, requests, `_post` calls."""

    def __init__(self, e, monkeypatch):
        self.e, self.posts = e, []
        real = Gateway._post

        def spy(gw, dest, payload, **kw):
            self.posts.append((dest.name, payload))
            if dest.worker is not None:
                return real(gw, dest, payload, **kw)
            return SendResult(sent=True, status=200, body=b"ok")     # a provider: never the network
        monkeypatch.setattr(Gateway, "_post", spy)

    def assert_none(self, *results):
        text = json.dumps(self.e.rows()) + repr(results) + repr(self.e.log)
        assert MARKER.decode() not in text and self.e.requests() == [] and self.e.connects == []
        assert [p for p in self.posts if MARKER in p[1]] == []


def hidden_env(conn, certs, monkeypatch):
    e = Env(conn, certs, scanners=[lambda data: []])
    e.gw.add_destination(Destination("prov", "https://api.provider.invented/v1", {"Authorization": KEY}))
    e.gw.add_destination(Destination("tool:pack", "https://tool.provider.invented/api",
                                     tool=ToolEndpoint("POST", 5, 1000, ("q",))))
    e.gw.resolver = lambda h, p: ["8.8.4.4"] if h.startswith("tool.") else [LAN]
    e.gw.connector = lambda *a: (_ for _ in ()).throw(AssertionError("tool connector reached"))
    return e, Leaks(e, monkeypatch)


def declassify(e, data):
    e.grants.create(content_hashes=[content_hash(data)], destinations=["w", "prov", "tool:pack"],
                    purpose="p", expires_at=5000, declassified=True)


def test_a_label_under_a_hidden_check_id_never_leaves_even_declassified(conn, certs, monkeypatch):
    e, leaks = hidden_env(conn, certs, monkeypatch)
    e.labels.put(Label("hidden-check:t1:c7", RepoClass.SENSITIVE, content_hash(HIDDEN_FILE)))
    declassify(e, HIDDEN_FILE)
    seg = Segment("hidden-check:t1:c7", HIDDEN_FILE)
    results = [e.gw.send(d, [seg], purpose="p") for d in ("w", "prov")]
    assert all(not r.sent and r.reason == G.NEVER_LEAVES for r in results)
    leaks.assert_none(*results)
    assert leaks.posts == []


def test_anything_derived_from_a_receipt_never_leaves_at_any_depth(conn, certs, monkeypatch):
    e, leaks = hidden_env(conn, certs, monkeypatch)
    conn.execute("INSERT OR REPLACE INTO labels(artefact_id,repo_class,content_hash,findings_json,derived_from_json) "
                 "VALUES(?,?,?,?,?)", ("receipt:r1", "public", content_hash(RECEIPT_JSON.encode()), "[]", "[]"))
    e.label("task", "pub", b"task text")
    derive(e.labels, artefact_id="summary", inputs=["receipt:r1", "task"], data=b"summary " + MARKER)
    prompt = b"prompt built on the summary " + MARKER
    derive(e.labels, artefact_id="prompt", inputs=["summary"], data=prompt)
    declassify(e, prompt)
    seg = Segment("prompt", prompt)
    results = [e.gw.send(d, [seg], purpose="p") for d in ("w", "prov")]
    assert all(r.reason == G.NEVER_LEAVES for r in results)
    leaks.assert_none(*results)


def test_hidden_check_bytes_are_recognised_whatever_their_label(conn, certs, monkeypatch):
    """A hidden check file copied under an innocent id (public, or sensitive with a declassified
    grant) is still refused: its bytes match a hidden check's recorded hash."""
    e, leaks = hidden_env(conn, certs, monkeypatch)
    conn.execute("INSERT INTO checks(id, checkset_hash, requirement_id, kind, visibility, sha256) "
                 "VALUES ('c7', ?, 'R1', 'unit', 'hidden', ?)", ("cd" * 32, content_hash(HIDDEN_FILE)))
    e.label("innocent", "sens", HIDDEN_FILE)
    declassify(e, HIDDEN_FILE)
    seg = Segment("innocent", HIDDEN_FILE)
    results = [e.gw.send(d, [seg], purpose="p") for d in ("w", "prov")]
    assert all(r.reason == G.NEVER_LEAVES for r in results)
    # as the whole enveloped payload too
    e.label("pub-a", "pub", b"def test_hidden_edge_case():")
    split = HIDDEN_FILE[len(b"def test_hidden_edge_case():"):]
    e.label("pub-b", "pub", split)
    r = e.gw.send("w", [Segment("pub-a", b"def test_hidden_edge_case():"), Segment("pub-b", split)],
                  purpose="p", envelope=lambda segs: b"".join(s.data for s in segs))
    assert r.reason == G.NEVER_LEAVES
    leaks.assert_none(*results, r)


def test_receipt_bytes_are_recognised_whatever_their_label(conn, certs, monkeypatch):
    e, leaks = hidden_env(conn, certs, monkeypatch)
    conn.execute("INSERT INTO receipts(id, task_id, candidate_commit, checkset_hash, env_hash, receipt_json, "
                 "created_at) VALUES ('rid1', 't-invented', 'c0', ?, 'e0', ?, 1.0)", ("cd" * 32, RECEIPT_JSON))
    data = RECEIPT_JSON.encode()
    e.label("copied", "pub", data)
    declassify(e, data)
    results = [e.gw.send(d, [Segment("copied", data)], purpose="p") for d in ("w", "prov")]
    assert all(r.reason == G.NEVER_LEAVES for r in results)
    leaks.assert_none(*results)


def test_send_tool_refuses_hidden_content_too(conn, certs, monkeypatch):
    e, leaks = hidden_env(conn, certs, monkeypatch)
    payload = json.dumps({"q": MARKER.decode()}, separators=(",", ":")).encode()
    conn.execute("INSERT OR REPLACE INTO labels(artefact_id,repo_class,content_hash,findings_json,derived_from_json) "
                 "VALUES(?,?,?,?,?)", ("hidden-check:t1:c8", "public", content_hash(payload), "[]", "[]"))
    r = e.gw.send_tool("tool:pack", [Segment("hidden-check:t1:c8", payload)],
                       params={"q": MARKER.decode()}, purpose="tool")
    assert not r.sent and r.reason == G.NEVER_LEAVES
    leaks.assert_none(r)


def test_control_same_grants_without_hidden_content_are_sent(conn, certs, monkeypatch):
    """The refusals above come from the hidden-check rule, not from the gate: the same label
    classes and grants on ordinary bytes go out, and visible checks may go to a worker."""
    e, leaks = hidden_env(conn, certs, monkeypatch)
    visible = b"def test_visible():\n    assert solve(1) == 1\n"
    conn.execute("INSERT INTO checks(id, checkset_hash, requirement_id, kind, visibility, sha256) "
                 "VALUES ('c1', ?, 'R1', 'unit', 'visible', ?)", ("cd" * 32, content_hash(visible)))
    e.label("vis", "sens", visible)
    declassify(e, visible)
    assert e.gw.send("w", [Segment("vis", visible)], purpose="p").sent
    assert e.gw.send("prov", [Segment("vis", visible)], purpose="p").sent
    assert [p[0] for p in leaks.posts] == ["w", "prov"] and len(e.requests()) == 1


def test_the_rule_does_not_change_local_destinations(conn, certs):
    gw = Gateway(conn, LabelStore(conn), GrantStore(conn),
                 {"lm": Destination("lm", "http://127.0.0.1:9/v1", local=True)})
    sent = []
    gw._post = lambda dest, payload: sent.append(payload) or SendResult(sent=True)
    assert gw.send("lm", [Segment("hidden-check:x", b"local only")], purpose="p").sent and sent


def test_an_overlong_lineage_is_refused(conn, certs):
    e = Env(conn, certs)
    e.label("n0", "pub", b"root")
    for i in range(1, G._LINEAGE_LIMIT + 2):
        e.labels.put(Label(f"n{i}", RepoClass.PUBLIC, content_hash(b"leaf"), (), (f"n{i - 1}",)))
    r = e.gw.send("w", [Segment(f"n{G._LINEAGE_LIMIT + 1}", b"leaf")], purpose="p")
    assert r.reason == "label lineage too long" and e.connects == []


# ---------------------------------------------------------------- DONE 6: every send is logged

def test_every_worker_send_writes_exactly_one_row(conn, certs):
    e = Env(conn, certs, worker=endpoint(certs, max_response_bytes=4, timeout_s=5))
    seg = e.label("a", "pub", b"bytes")
    outcomes = []

    def run(expect_decision, **conn_kw):
        e.conn_kw.clear()
        e.conn_kw.update(conn_kw)
        before = len(e.rows())
        r = e.gw.send("w", [seg], purpose="dhca:poll", task_id="t9")
        rows = e.rows()
        assert len(rows) == before + 1 and rows[-1]["decision"] == expect_decision
        assert rows[-1]["purpose"] == "dhca:poll" and rows[-1]["task_id"] == "t9"
        outcomes.append(r)

    run("sent", body=b"ok")                                              # delivered
    run("sent", body=b"too long")                                        # oversize response
    run("sent", connect_error=ConnectionResetError())                    # not delivered
    run("sent", on_response=lambda: e.t.__setitem__(0, e.t[0] + 10))    # timed out
    run("blocked", der=OTHER_DER)                                        # pin mismatch
    e.answers = ["127.0.0.1"]
    run("blocked")                                                       # local address
    e.answers = [LAN]
    before = len(e.rows())
    e.gw.send("w", [Segment("ghost", b"x")], purpose="dhca:poll")        # gate
    assert len(e.rows()) == before + 1 and e.rows()[-1]["decision"] == "blocked"
    assert [r.sent for r in outcomes] == [True, True, False, False, False, False]
    assert translog.verify(conn) == (True, None)
    assert len(e.requests()) == 3                                        # delivered, oversize, timed out


# ---------------------------------------------------------------- DONE 7: label_control + envelope

JOB = "0f8e2a64-5b1c-4d3e-9a7f-1c2b3d4e5f60"
TASK = "1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"
NONCE = "ab" * 32
JOB_SPEC = hashlib.sha256(b"invented job spec").hexdigest()
SECRET_HASH = hashlib.sha256(b"a guessed proprietary file").hexdigest()


@pytest.fixture
def posts(monkeypatch):
    calls, real = [], Gateway._post

    def spy(gw, dest, payload, **kw):
        calls.append((dest.name, payload))
        return real(gw, dest, payload, **kw)
    monkeypatch.setattr(Gateway, "_post", spy)
    return calls


def test_label_control_header_passes_a_real_send_with_protocol_envelope(env, posts):
    header = P.encode(P.PollRequest(job_id=JOB, epoch=3, lease_nonce=NONCE))
    lab = P.label_control(env.labels, header, allowed_hashes=set())
    r = env.gw.send("w", [Segment(lab.artefact_id, header)], purpose="dhca:poll", envelope=P.envelope)
    assert r.sent and posts == [("w", header + b"\n")]
    (_, _, _, body, _), = env.requests()
    assert body == header + b"\n" and P.unframe(body)[0] == P.PollRequest(job_id=JOB, epoch=3, lease_nonce=NONCE)
    row = env.rows()[-1]
    assert row["decision"] == "sent" and json.loads(row["artefacts_json"]) == [
        {"id": lab.artefact_id, "repo_class": "public"}]


def test_blob_put_header_and_slice_frame_through_send(env, posts):
    body = b"invented slice bytes"
    header = P.encode(P.BlobPutRequest(hash=JOB_SPEC, offset=0, length=len(body),
                                       slice_sha256=content_hash(body)))
    lab = P.label_control(env.labels, header, allowed_hashes={JOB_SPEC})
    sl = env.label(f"slice:{JOB_SPEC}:0", "pub", body)
    r = env.gw.send("w", [Segment(lab.artefact_id, header), sl], purpose="dhca:blob/put",
                    envelope=P.envelope)
    assert r.sent and env.requests()[0][3] == P.frame(header, body)


def test_unlabelled_header_is_blocked(env, posts):
    header = P.encode(P.PollRequest(job_id=JOB, epoch=4, lease_nonce=NONCE))
    r = env.gw.send("w", [Segment(P.CONTROL_ID_PREFIX + content_hash(header), header)],
                    purpose="dhca:poll", envelope=P.envelope)
    assert not r.sent and r.reason == "unlabelled segment" and posts == [] and env.connects == []


@pytest.mark.parametrize("pos", [0, 10, -2])
def test_one_byte_altered_header_is_blocked(env, posts, pos):
    header = P.encode(P.PollRequest(job_id=JOB, epoch=3, lease_nonce=NONCE))
    lab = P.label_control(env.labels, header, allowed_hashes=set())
    altered = bytearray(header)
    altered[pos] ^= 0x01
    r = env.gw.send("w", [Segment(lab.artefact_id, bytes(altered))], purpose="dhca:poll",
                    envelope=P.envelope)
    assert not r.sent and r.reason == "content changed since labelling"
    assert posts == [] and env.connects == []


def test_a_disallowed_hash_never_reaches_post(env, posts):
    header = P.encode(P.OfferRequest(job_id=JOB, task_id=TASK, worker_id="pc-1", epoch=3,
                                     lease_nonce=NONCE, attempt_no=1, ttl_ms=90_000,
                                     job_spec_hash=SECRET_HASH))
    with pytest.raises(P.HashNotAllowed):
        P.label_control(env.labels, header, allowed_hashes={JOB_SPEC})
    aid = P.CONTROL_ID_PREFIX + content_hash(header)
    assert env.labels.get(aid) is None
    r = env.gw.send("w", [Segment(aid, header)], purpose="dhca:offer", envelope=P.envelope)
    assert not r.sent and r.reason == "unlabelled segment"
    assert posts == [] and env.connects == [] and env.requests() == []
    assert env.rows()[-1]["decision"] == "blocked"


def test_post_without_the_worker_callbacks_sends_nothing(env):
    r = env.gw._post(env.gw.destinations["w"], b"payload")
    assert not r.sent and r.reason == "internal error" and env.connects == []
