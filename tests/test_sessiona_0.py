"""Session A fixes in the gateway's plain HTTP transport (`Gateway._post`):

- a destination can carry its own read deadline (`Destination.timeout_s`), so a slow local model
  is not cut off by the 60 s default meant for remote providers; a timeout says "timed out";
- `_post` never goes through an HTTP proxy, so a loopback send cannot be rerouted off this machine.
"""
import math
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn

import pytest

from hera.privacy import gateway as gwmod
from hera.privacy.gateway import Destination, Gateway, Segment
from hera.privacy.grants import GrantStore
from hera.privacy.labels import LabelStore


class _ThreadingServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True


def _server(delay: float = 0.0):
    """A loopback HTTP server that records each POST (path, body) and answers after `delay` s."""
    got: list[tuple[str, bytes]] = []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            got.append((self.path, self.rfile.read(int(self.headers["Content-Length"]))))
            time.sleep(delay)
            try:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok")
            except OSError:
                pass

        def log_message(self, *a):
            pass

    srv = _ThreadingServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, got


@pytest.fixture
def servers():
    made = []

    def make(delay: float = 0.0):
        srv, got = _server(delay)
        made.append(srv)
        return f"http://127.0.0.1:{srv.server_address[1]}", got

    yield make
    for srv in made:
        srv.shutdown()
        srv.server_close()


def _gw(conn, dest: Destination, **kw) -> Gateway:
    return Gateway(conn, LabelStore(conn), GrantStore(conn), {dest.name: dest}, **kw)


# --- per-destination deadline ----------------------------------------------------------------


def test_destination_timeout_defaults_to_none():
    assert Destination("mlx", "http://127.0.0.1:1/v1", local=True).timeout_s is None


def test_destination_timeout_overrides_a_shorter_gateway_timeout(conn, servers):
    url, got = servers(delay=1.0)
    gw = _gw(conn, Destination("mlx", url + "/v1", local=True, timeout_s=5), timeout=0.3)
    r = gw.send("mlx", [Segment("a", b"hello")], purpose="p")
    assert r.sent and r.status == 200 and r.body == b"ok"
    assert got == [("/v1", b"hello")]


def test_destination_timeout_is_enforced_and_says_timed_out(conn, servers):
    url, got = servers(delay=2.0)
    gw = _gw(conn, Destination("mlx", url + "/v1", local=True, timeout_s=0.3), timeout=60)
    start = time.monotonic()
    r = gw.send("mlx", [Segment("a", b"hello")], purpose="p")
    assert time.monotonic() - start < 1.5
    assert not r.sent and r.reason == gwmod.TOOL_TIMEOUT == "transport error: timed out"
    assert r.transport_error and r.may_have_arrived


def test_without_destination_timeout_the_gateway_timeout_applies(conn, servers):
    url, _ = servers(delay=2.0)
    gw = _gw(conn, Destination("mlx", url + "/v1", local=True), timeout=0.3)
    r = gw.send("mlx", [Segment("a", b"hello")], purpose="p")
    assert not r.sent and r.reason == "transport error: timed out" and r.transport_error


@pytest.mark.parametrize("bad", [0, -1, math.nan, math.inf, 601, True, "5"])
def test_bad_destination_timeout_is_refused(conn, bad):
    with pytest.raises(ValueError, match="timeout_s"):
        _gw(conn, Destination("mlx", "http://127.0.0.1:1/v1", local=True, timeout_s=bad))


def test_destination_timeout_at_the_cap_is_accepted(conn):
    gw = _gw(conn, Destination("mlx", "http://127.0.0.1:1/v1", local=True, timeout_s=600))
    assert gw.destinations["mlx"].timeout_s == 600


# --- no proxy --------------------------------------------------------------------------------


@pytest.mark.parametrize("var", ["HTTP_PROXY", "http_proxy", "ALL_PROXY"])
def test_local_send_ignores_proxy_environment(conn, servers, monkeypatch, var):
    model_url, model_got = servers()
    proxy_url, proxy_got = servers()
    for v in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setenv(var, proxy_url)
    gw = _gw(conn, Destination("mlx", model_url + "/v1/chat", local=True), timeout=5)
    r = gw.send("mlx", [Segment("unlabelled", b"AWS key AKIAABCDEFGHIJKLMNOP")], purpose="t")
    assert r.sent and r.status == 200
    assert proxy_got == []
    assert model_got == [("/v1/chat", b"AWS key AKIAABCDEFGHIJKLMNOP")]
