import socket
import threading

import pytest

from hera.privacy.gateway import Destination, Gateway, Segment
from hera.privacy.grants import GrantStore
from hera.privacy.labels import LabelStore


def _raw_server(response: bytes):
    """One-shot TCP server on loopback: reads the request, writes `response`, closes."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)

    def run():
        c, _ = srv.accept()
        c.settimeout(5)
        buf = b""
        try:
            while b"\r\n\r\n" not in buf:
                buf += c.recv(65536)
            head, _, rest = buf.partition(b"\r\n\r\n")
            n = 0
            for line in head.split(b"\r\n"):
                if line.lower().startswith(b"content-length:"):
                    n = int(line.split(b":")[1])
            while len(rest) < n:
                rest += c.recv(65536)
            c.sendall(response)
        finally:
            c.close()
            srv.close()
    threading.Thread(target=run, daemon=True).start()
    return srv.getsockname()[1]


@pytest.mark.xfail(strict=True, reason="OPEN BUG GATEWAY-1: Gateway._post reads an HTTPError body outside any handler; a truncated/failed error body raises out of send()")
def test_http_error_with_truncated_body_does_not_escape_send(conn):
    # The peer answers HTTP 500 announcing 100 body bytes, sends 3, and hangs up.
    port = _raw_server(b"HTTP/1.1 500 Oops\r\nContent-Length: 100\r\nConnection: close\r\n\r\nabc")
    dest = Destination("ollama", f"http://127.0.0.1:{port}/v1", local=True)
    gw = Gateway(conn, LabelStore(conn), GrantStore(conn), {"ollama": dest}, timeout=5)
    # documented: transport failures come back as a SendResult, they never raise
    r = gw.send("ollama", [Segment("a", b"hello")], purpose="p")
    assert not r.sent and r.transport_error


def _fake_proxy():
    """Loopback 'proxy' that records the first request line it gets and refuses it."""
    got: list[bytes] = []
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    srv.settimeout(5)

    def run():
        try:
            c, _ = srv.accept()
        except OSError:
            return
        try:
            c.settimeout(5)
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = c.recv(4096)
                if not chunk:
                    break
                buf += chunk
            got.append(buf.split(b"\r\n", 1)[0])
            c.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
        finally:
            c.close()
            srv.close()
    t = threading.Thread(target=run, daemon=True)
    t.start()
    return f"http://127.0.0.1:{srv.getsockname()[1]}", got, t


@pytest.mark.xfail(strict=True, reason="OPEN BUG GATEWAY-2: ambient NO_PROXY/system bypass list makes _post skip HERA_HTTPS_PROXY and connect directly")
def test_hera_proxy_is_not_bypassed_by_ambient_no_proxy(conn, monkeypatch):
    # gateway.remote_proxy_for / _post: "ambient HTTPS_PROXY/system settings are ignored on purpose";
    # only HERA_HTTPS_PROXY decides. An ambient NO_PROXY must not switch a remote send to direct.
    from hera.privacy.labels import label_bytes
    from hera.privacy.policy import Policy
    from hera.types import RepoClass
    for v in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy",
              "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(v, raising=False)
    proxy_url, got, t = _fake_proxy()
    monkeypatch.setenv("HERA_HTTPS_PROXY", proxy_url)
    monkeypatch.setenv("no_proxy", "*")
    labels = LabelStore(conn)
    policy = Policy(repos={"pub": (None, RepoClass.PUBLIC)})
    label_bytes(labels, policy, artefact_id="a", repo_id="pub", data=b"hello")
    dest = Destination("prov", "https://api.provider.invalid/v1", {"Authorization": "Bearer invented"})
    gw = Gateway(conn, labels, GrantStore(conn), {"prov": dest}, timeout=5)
    gw.send("prov", [Segment("a", b"hello")], purpose="p")
    t.join(6)
    assert got and got[0].startswith(b"CONNECT api.provider.invalid:443")


@pytest.mark.xfail(strict=True, reason="OPEN BUG GATEWAY-3: remote_proxy_for runs outside _post's try; an unparsable url raises ValueError out of send() after a sent row")
def test_malformed_url_with_hera_proxy_does_not_escape_send(conn, monkeypatch):
    # A provider url urlsplit cannot parse is accepted by add_destination and _decide; with
    # HERA_HTTPS_PROXY set, _post calls remote_proxy_for outside its try and the ValueError escapes
    # send() after a "sent" row was already written ("fail closed ... never raises").
    from hera.privacy.labels import label_bytes
    from hera.privacy.policy import Policy
    from hera.types import RepoClass
    monkeypatch.setenv("HERA_HTTPS_PROXY", "http://127.0.0.1:9")
    labels = LabelStore(conn)
    policy = Policy(repos={"pub": (None, RepoClass.PUBLIC)})
    label_bytes(labels, policy, artefact_id="a", repo_id="pub", data=b"hello")
    dest = Destination("prov", "https://[api.provider.invalid/v1", {"Authorization": "Bearer invented"})
    gw = Gateway(conn, labels, GrantStore(conn), {"prov": dest}, timeout=5)
    r = gw.send("prov", [Segment("a", b"hello")], purpose="p")
    assert not r.sent


@pytest.mark.xfail(strict=True, reason="OPEN BUG GATEWAY-4: an https:// HERA_HTTPS_PROXY is accepted but spoken to in cleartext (CONNECT + Proxy-Authorization unencrypted)")
def test_https_proxy_url_is_not_spoken_to_in_cleartext(conn, monkeypatch):
    # remote_proxy_for accepts an https:// HERA_HTTPS_PROXY, but urllib only ever speaks plain TCP to
    # the proxy: the CONNECT line and the Proxy-Authorization credentials of an "https" proxy leave in
    # cleartext. Expected: the first bytes the proxy sees are a TLS handshake (0x16), or no send at all.
    from hera.privacy.labels import label_bytes
    from hera.privacy.policy import Policy
    from hera.types import RepoClass
    for v in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy",
              "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(v, raising=False)
    proxy_url, got, t = _fake_proxy()
    monkeypatch.setenv("HERA_HTTPS_PROXY", proxy_url.replace("http://", "https://proxyuser:proxypass@"))
    labels = LabelStore(conn)
    policy = Policy(repos={"pub": (None, RepoClass.PUBLIC)})
    label_bytes(labels, policy, artefact_id="a", repo_id="pub", data=b"hello")
    dest = Destination("prov", "https://api.provider.invalid/v1", {"Authorization": "Bearer invented"})
    gw = Gateway(conn, labels, GrantStore(conn), {"prov": dest}, timeout=5)
    gw.send("prov", [Segment("a", b"hello")], purpose="p")
    t.join(6)
    assert not any(line.startswith(b"CONNECT ") for line in got)
