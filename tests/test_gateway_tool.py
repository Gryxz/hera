"""TP.4: the gateway's http tool endpoint (docs/TOOLS.md section 7). Invented data only.

The resolver and connector seams are replaced in every test, so nothing reaches a network."""
import hashlib
import json
import socket
import ssl
import pytest
from hera.privacy import gateway as gwmod
from hera.privacy import translog
from hera.privacy.gateway import Destination, Gateway, Segment, ToolEndpoint, is_global_address
from hera.privacy.grants import GrantStore
from hera.privacy.labels import LabelStore, content_hash, label_bytes
from hera.privacy.policy import Policy
from hera.types import RepoClass

KEY = "Bearer invented-tool-key-7f3a9c"
PROV_KEY = "Bearer invented-provider-key-0000"
URL = "https://pkgindex.example/api/v1/lookup"
TOOL = "tool:pkgdocs"
PURPOSE = "tool:x_pkgdocs"
PUBLIC_IP = "93.184.216.34"


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


class FakeResponse:
    def __init__(self, status, body):
        self.status, self._body, self.reads = status, body, []

    def read(self, n=-1):
        self.reads.append(n)
        return self._body if n is None or n < 0 else self._body[:n]


class FakeConnection:
    def __init__(self, net):
        self.net, self.requests, self.closed = net, [], False

    def connect(self):
        if self.net.connect_error:
            raise self.net.connect_error

    def request(self, method, url, body=None, headers=None):
        if self.net.request_error:
            raise self.net.request_error
        self.requests.append({"method": method, "url": url, "body": body, "headers": dict(headers)})

    def getresponse(self):
        self.net.response = FakeResponse(self.net.status, self.net.body)
        return self.net.response

    def close(self):
        self.closed = True


class FakeNet:
    """The resolver and connector seams: records every resolution and connection."""

    def __init__(self, answers=(PUBLIC_IP,), status=200, body=b'{"ok":true}'):
        self.answers, self.status, self.body = list(answers), status, body
        self.resolves, self.connects, self.conns = [], [], []
        self.connect_error = self.request_error = None
        self.response = None

    def resolve(self, host, port):
        self.resolves.append((host, port))
        return list(self.answers)

    def connect(self, address, port, server_hostname, timeout):
        self.connects.append((address, port, server_hostname, timeout))
        c = FakeConnection(self)
        self.conns.append(c)
        return c

    @property
    def requests(self):
        return [r for c in self.conns for r in c.requests]


def tool_dest(method="GET", url=URL, cap=64 * 1024, params=("package", "version"), name=TOOL):
    return Destination(name, url, {"Authorization": KEY},
                       tool=ToolEndpoint(method, 20, cap, tuple(params)))


class Env:
    def __init__(self, conn, *, dests=None, scanners=(lambda d: [],), net=None, **kw):
        self.conn = conn
        self.now = 1000.0
        self.labels, self.grants = LabelStore(conn), GrantStore(conn)
        self.policy = Policy(repos={"pub": (None, RepoClass.PUBLIC), "pers": (None, RepoClass.PERSONAL),
                                    "prop": (None, RepoClass.PROPRIETARY),
                                    "sens": (None, RepoClass.SENSITIVE)})
        self.net = net or FakeNet()
        if dests is None:
            dests = {TOOL: tool_dest(),
                     "prov": Destination("prov", "https://api.provider.example/v1",
                                         {"Authorization": PROV_KEY})}
        self.gw = Gateway(conn, self.labels, self.grants, dests, scanners=scanners,
                          clock=lambda: self.now, resolver=self.net.resolve,
                          connector=self.net.connect, **kw)

    def label(self, aid, repo, data):
        label_bytes(self.labels, self.policy, artefact_id=aid, repo_id=repo, data=data)
        return Segment(aid, data)

    def rows(self):
        return [dict(r) for r in self.conn.execute("SELECT * FROM transmissions ORDER BY seq")]

    def call(self, params=None, segments=None, name=TOOL):
        if segments is None:
            try:    # segment bytes equal the payload the gateway will build
                dest = self.gw.destinations[name]
                body = self.gw._tool_payload(dest.tool, self.gw._tool_params(
                    dest.tool, {"package": "demo"} if params is None else params))
            except Exception:    # unusable parameters/destination: the call is refused before this matters
                body = b"call x_pkgdocs"
            segments = [self.label("req", "pub", body)]
        n = len(self.rows())
        r = self.gw.send_tool(name, segments, params={"package": "demo"} if params is None else params,
                              purpose=PURPOSE, task_id="t1")
        rows = self.rows()
        assert len(rows) == n + 1                    # exactly one transmissions row per call
        assert r.transmission_seq == rows[-1]["seq"]
        return r, rows[-1]


@pytest.fixture
def env(conn):
    return Env(conn)


def assert_nothing_left(env):
    assert env.net.connects == [] and env.net.requests == []


# -- payloads ---------------------------------------------------------------------------------
def test_get_puts_parameters_in_the_query_in_pack_order(env):
    r, row = env.call({"version": "1.0 rc", "package": "a&b=c"})       # given out of order
    assert r.sent and r.status == 200 and r.body == b'{"ok":true}' and not r.truncated
    [req] = env.net.requests
    query = b"package=a%26b%3Dc&version=1.0+rc"
    assert req["method"] == "GET" and req["body"] is None
    assert req["url"] == "/api/v1/lookup?" + query.decode()
    assert "Content-Type" not in req["headers"]
    assert req["headers"]["User-Agent"] == "hera-toolpack/1"
    assert row["decision"] == "sent" and row["destination"] == TOOL and row["purpose"] == PURPOSE
    assert row["payload_hash"] == sha(query) and row["bytes"] == len(query)
    assert json.loads(row["artefacts_json"]) == [{"id": "req", "repo_class": "public"}]


def test_get_with_an_omitted_parameter_and_none(env):
    env.call({"version": "2"})
    env.call({})
    assert [q["url"] for q in env.net.requests] == ["/api/v1/lookup?version=2", "/api/v1/lookup"]
    assert env.rows()[-1]["payload_hash"] == sha(b"")


def test_post_sends_flat_json_of_strings(conn):
    e = Env(conn, dests={TOOL: tool_dest("POST")})
    r, row = e.call({"version": "3", "package": "zeta"})
    [req] = e.net.requests
    body = b'{"package":"zeta","version":"3"}'
    assert r.sent and req["method"] == "POST" and req["url"] == "/api/v1/lookup"
    assert req["body"] == body and json.loads(body) == {"package": "zeta", "version": "3"}
    assert req["headers"]["Content-Type"] == "application/json"
    assert row["payload_hash"] == sha(body)


@pytest.mark.parametrize("params", [{"nope": "x"}, {"package": 3}, {"package": ["a"]}, [("package", "a")]])
def test_bad_parameters_block(env, params):
    r, row = env.call(params)
    assert not r.sent and r.reason == "bad tool parameters" and row["decision"] == "blocked"
    assert_nothing_left(env)


# -- labels, grants and scanners --------------------------------------------------------------
@pytest.mark.parametrize("repo,declassified", [("pers", False), ("prop", False), ("sens", True)])
def test_non_public_segment_blocked_even_with_a_grant_naming_the_destination(env, repo, declassified):
    seg = env.label("p", repo, b"private notes")
    env.grants.create(content_hashes=[content_hash(b"private notes")], destinations=[TOOL],
                      purpose="p", expires_at=2000, declassified=declassified)
    r, row = env.call(segments=[env.label("req", "pub", b"call"), seg])
    assert not r.sent and r.reason == "tool destinations take public data only"
    assert row["decision"] == "blocked" and row["reason"] == r.reason
    assert_nothing_left(env)
    assert env.net.resolves == []


def test_unlabelled_or_changed_segment_blocks(env):
    r, _ = env.call(segments=[Segment("ghost", b"x")])
    assert r.reason == "unlabelled segment"
    env.label("a", "pub", b"v1")
    r, _ = env.call(segments=[Segment("a", b"v2")])
    assert r.reason == "content changed since labelling"
    r, _ = env.call(segments=[])
    assert r.reason == "no labelled segments"
    assert_nothing_left(env)


def test_no_scanners_blocks(conn):
    e = Env(conn, scanners=())
    r, row = e.call()
    assert not r.sent and r.reason == "no scanners configured" and row["decision"] == "blocked"
    assert_nothing_left(e)


def test_invented_secret_in_a_parameter_blocks(conn):
    from hera.privacy.scanners import default_scanners
    secret = "AKIA" + "TESTFAKE0000KEY1"                         # invented, format-valid
    e = Env(conn, scanners=default_scanners())
    r, row = e.call({"package": f"lib {secret}"})                # the segment itself is clean
    assert not r.sent and r.reason == "restricted data finding" and row["decision"] == "blocked"
    assert "secret:aws_access_key" in row["scanner_json"] and "(parameters)" in row["scanner_json"]
    assert secret not in str(row) and "TESTFAKE" not in str(row) and secret not in r.reason
    assert_nothing_left(e)
    assert e.call({"package": "lib"})[0].sent                    # the same call without it goes


def test_signal_only_finding_does_not_block(conn):
    e = Env(conn, scanners=[lambda d: ["term:signal#0"] if b"demo" in d else []],
            blocking=lambda f: [n for n in f if not n.startswith("term:signal")])
    r, row = e.call({"package": "demo"})
    assert r.sent and "term:signal#0" in row["scanner_json"]


def test_scanner_error_blocks(conn):
    def boom(data):
        raise RuntimeError("details")
    e = Env(conn, scanners=[boom])
    r, row = e.call()
    assert r.reason == "scanner error" and "details" not in str(row)


def test_oversize_payload_blocks(conn):
    e = Env(conn, max_payload_bytes=40)
    r, _ = e.call({"package": "x" * 40})
    assert not r.sent and r.reason == "oversize payload"
    assert_nothing_left(e)


# -- one row per call, hash of the bytes ------------------------------------------------------
def test_every_send_and_block_writes_one_row_whose_hash_matches_the_bytes(conn):
    e = Env(conn, scanners=[lambda d: ["pii:email"] if b"@" in d else []])
    pub = e.label("req", "pub", b"package=a")
    pub_x = e.label("reqx", "pub", b"package=a%40b.example")
    pers = e.label("p", "pers", b"mine")
    cases = [  # (params, segments, name, expected decision, bytes the row must hash)
        ({"package": "a"}, [pub], TOOL, "sent", b"package=a"),
        ({"package": "a@b.example"}, [pub_x], TOOL, "blocked", b"package=a%40b.example"),
        ({"package": "a"}, [pub, pers], TOOL, "blocked", b"package=a"),
        ({"package": "a"}, [Segment("ghost", b"g")], TOOL, "blocked", b"package=a"),
        ({"package": "a"}, [pub], "tool:missing", "blocked", b"package=a"),
        ({"package": "a"}, [pub], "prov", "blocked", b"package=a"),
        ({"nope": "a"}, [pub], TOOL, "blocked", b"package=a"),
    ]
    for params, segs, name, decision, sent_bytes in cases:
        r, row = e.call(params, segs, name)
        assert row["decision"] == decision and r.sent == (decision == "sent")
        assert row["payload_hash"] == sha(sent_bytes) and row["bytes"] == len(sent_bytes)
    e.net.answers = ["10.0.0.7"]
    r, row = e.call({"package": "b"})
    assert row["decision"] == "blocked" and row["payload_hash"] == sha(b"package=b")
    assert len(e.net.requests) == 1
    assert translog.verify(conn) == (True, None)


# -- which path reaches which destination -----------------------------------------------------
def test_send_to_a_tool_destination_is_blocked(env):
    seg = env.label("req", "pub", b"call")
    r = env.gw.send(TOOL, [seg], purpose=PURPOSE)
    assert not r.sent and r.reason == "a tool destination is reached only by send_tool"
    row = env.rows()[-1]
    assert row["decision"] == "blocked" and row["destination"] == TOOL
    assert len(env.rows()) == 1
    assert_nothing_left(env)


def test_send_tool_to_a_provider_destination_is_blocked(env):
    r, row = env.call(name="prov")
    assert not r.sent and r.reason == "not a tool destination" and row["destination"] == "prov"
    r, row = env.call(name="local")
    assert not r.sent and row["decision"] == "blocked"
    assert_nothing_left(env)
    assert env.net.resolves == []


def test_tool_destination_registration_checks(conn):
    def make(d, key=None):
        Gateway(conn, LabelStore(conn), GrantStore(conn), {key or d.name: d})
    make(tool_dest())
    make(tool_dest(url="https://pkgindex.example:8443/api"))
    bad_urls = ["http://pkgindex.example/api", "https://93.184.216.34/api", "https://[2606:4700::1]/api",
                "https://user@pkgindex.example/api", "https://pkgindex.example/api?x=1",
                "https://pkgindex.example/api?", "https://pkgindex.example/api#f",
                "https://PkgIndex.example/api", "https://localhost/api", "https://pkgindex.example",
                "https://2130706433/api", "https://pkg_index.example/api", "https://-a.example/api",
                "ftp://pkgindex.example/api", "https://pkgindex.example:0/api"]
    for url in bad_urls:
        with pytest.raises(ValueError):
            make(tool_dest(url=url))
    with pytest.raises(ValueError, match="cannot be local"):
        make(Destination(TOOL, URL, local=True, tool=ToolEndpoint("GET", 5, 10)))
    with pytest.raises(ValueError, match="tool:"):
        make(tool_dest(name="pkgdocs"))
    with pytest.raises(ValueError, match="tool:"):
        make(Destination("tool:prov", "https://api.provider.example/v1"))
    with pytest.raises(ValueError):
        make(Destination(TOOL, URL, tool=ToolEndpoint("PUT", 5, 10)))
    with pytest.raises(ValueError):
        make(Destination(TOOL, URL, tool=ToolEndpoint("GET", 0, 10)))
    with pytest.raises(ValueError):
        make(Destination(TOOL, URL, tool=ToolEndpoint("GET", 5, 0)))
    with pytest.raises(ValueError):
        make(Destination(TOOL, URL, tool=ToolEndpoint("GET", 5, 10, ("a", "a"))))
    for header in ("Host", "user-agent", "Content-Type", "Proxy-Authorization", "Cookie"):
        with pytest.raises(ValueError):
            make(Destination(TOOL, URL, {header: "v"}, tool=ToolEndpoint("GET", 5, 10)))


# -- the address check ------------------------------------------------------------------------
NON_GLOBAL = [
    "127.0.0.1", "127.8.9.10", "10.0.0.5", "172.16.1.1", "192.168.1.1", "169.254.169.254",
    "224.0.0.1", "239.255.255.250", "240.0.0.1", "255.255.255.255", "0.0.0.0", "100.64.0.1",
    "192.0.2.1", "::1", "::", "fc00::1", "fd12:3456::1", "fe80::1", "fe80::1%2", "ff02::1",
    "ff0e::1", "2001:db8::1", "::ffff:127.0.0.1", "::ffff:10.0.0.1", "::ffff:169.254.169.254",
    "::ffff:224.0.0.1", "::ffff:7f00:1", "64:ff9b::a00:1", "2002:a00:1::1", "::127.0.0.1",
    "not-an-address", "",
]


@pytest.mark.parametrize("address", NON_GLOBAL)
def test_hosts_resolving_to_non_global_addresses_are_refused(conn, address):
    e = Env(conn, net=FakeNet(answers=[address]))
    r, row = e.call()
    assert not r.sent and r.reason == "tool host resolves to a non-global address"
    assert row["decision"] == "blocked" and row["reason"] == r.reason
    assert e.net.resolves == [("pkgindex.example", 443)]
    assert_nothing_left(e)


@pytest.mark.parametrize("answers", [
    [PUBLIC_IP, "10.0.0.1"], ["10.0.0.1", PUBLIC_IP], ["2606:4700::1111", "::1"],
    [PUBLIC_IP, "::ffff:127.0.0.1"], [PUBLIC_IP, "fe80::1"]])
def test_a_mixed_answer_is_refused(conn, answers):
    e = Env(conn, net=FakeNet(answers=answers))
    r, _ = e.call()
    assert r.reason == "tool host resolves to a non-global address"
    assert len(e.net.resolves) == 1
    assert_nothing_left(e)


@pytest.mark.parametrize("address", [PUBLIC_IP, "1.1.1.1", "2606:4700::1111", "::ffff:93.184.216.34"])
def test_global_addresses_are_accepted(address):
    assert is_global_address(address)


def test_no_answer_or_resolver_failure_blocks(conn):
    e = Env(conn, net=FakeNet(answers=[]))
    assert e.call()[0].reason == "tool host did not resolve"

    def fail(host, port):
        raise socket.gaierror(socket.EAI_NONAME, "no such host")
    e.gw.resolver = fail
    r, row = e.call()
    assert r.reason == "tool host did not resolve" and row["decision"] == "blocked"
    assert_nothing_left(e)


def test_connect_uses_the_checked_address_with_exactly_one_resolution(conn):
    net = FakeNet(answers=[PUBLIC_IP, "93.184.216.35"])
    e = Env(conn, net=net)
    r, row = e.call()
    assert r.sent
    assert net.resolves == [("pkgindex.example", 443)]                  # resolved once
    assert net.connects == [(PUBLIC_IP, 443, "pkgindex.example", 20.0)]  # IP to connect, name for TLS
    assert net.requests[0]["headers"]["Host"] == "pkgindex.example"
    assert row["decision"] == "sent"


def test_explicit_port_is_kept_for_connect_and_host(conn):
    net = FakeNet()
    e = Env(conn, net=net, dests={TOOL: tool_dest(url="https://pkgindex.example:8443/api")})
    assert e.call()[0].sent
    assert net.resolves == [("pkgindex.example", 8443)]
    assert net.connects == [(PUBLIC_IP, 8443, "pkgindex.example", 20.0)]
    assert net.requests[0]["headers"]["Host"] == "pkgindex.example:8443"


def test_default_resolver_is_called_once_through_the_system(conn, monkeypatch):
    calls = []

    def fake_getaddrinfo(host, port, *a, **kw):
        calls.append((host, port))
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_IP, port)),
                (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", port, 0, 0))]
    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    net = FakeNet()
    e = Env(conn, net=net)
    e.gw.resolver = gwmod._system_resolve
    r, _ = e.call()
    assert calls == [("pkgindex.example", 443)]
    assert r.reason == "tool host resolves to a non-global address"      # the ::1 answer refuses it
    assert_nothing_left(e)


def test_pinned_connection_connects_to_the_address_and_verifies_the_hostname(monkeypatch):
    seen = {}

    class Sock:
        def close(self):
            seen["closed"] = True

    def fake_create_connection(addr, timeout=None, *a, **kw):
        seen["addr"], seen["timeout"] = addr, timeout
        return Sock()

    def no_resolution(*a, **kw):
        raise AssertionError("the connection must not resolve the name again")

    class Ctx:
        verify_mode = ssl.CERT_REQUIRED
        check_hostname = True

        def wrap_socket(self, sock, server_hostname=None):
            seen["server_hostname"] = server_hostname
            return sock
    monkeypatch.setattr(socket, "create_connection", fake_create_connection)
    monkeypatch.setattr(socket, "getaddrinfo", no_resolution)
    c = gwmod._PinnedHTTPSConnection(PUBLIC_IP, 443, "pkgindex.example", 7.0, context=Ctx())
    c.connect()
    assert seen == {"addr": (PUBLIC_IP, 443), "timeout": 7.0, "server_hostname": "pkgindex.example"}
    assert c.host == "pkgindex.example"                         # Host header http.client would send
    default = gwmod._pinned_connect(PUBLIC_IP, 443, "pkgindex.example", 7.0)
    assert isinstance(default, gwmod._PinnedHTTPSConnection)
    assert default._context.check_hostname is True and default._context.verify_mode == ssl.CERT_REQUIRED
    assert default._tunnel_host is None                          # never through a proxy


def test_pinned_connection_closes_the_socket_when_tls_fails(monkeypatch):
    closed = []

    class Sock:
        def close(self):
            closed.append(True)

    class Ctx:
        verify_mode = ssl.CERT_REQUIRED
        check_hostname = True

        def wrap_socket(self, sock, server_hostname=None):
            raise ssl.SSLCertVerificationError("certificate verify failed")
    monkeypatch.setattr(socket, "create_connection", lambda addr, timeout=None, *a, **kw: Sock())
    c = gwmod._PinnedHTTPSConnection(PUBLIC_IP, 443, "pkgindex.example", 7.0, context=Ctx())
    with pytest.raises(ssl.SSLError):
        c.connect()
    assert closed == [True]


# -- the reply --------------------------------------------------------------------------------
def test_a_302_returns_302_without_a_second_request(conn):
    net = FakeNet(status=302, body=b"")
    e = Env(conn, net=net)
    r, row = e.call()
    assert r.sent and r.status == 302
    assert len(net.connects) == 1 and len(net.requests) == 1 and len(net.resolves) == 1
    assert row["decision"] == "sent"


def test_a_body_over_the_cap_is_cut_with_truncated(conn):
    net = FakeNet(body=b"x" * 25)
    e = Env(conn, net=net, dests={TOOL: tool_dest(cap=10)})
    r, _ = e.call()
    assert r.sent and r.body == b"x" * 10 and r.truncated is True
    assert net.response.reads == [11]                            # read up to the cap plus one
    net.body = b"y" * 10
    r, _ = e.call()
    assert r.body == b"y" * 10 and r.truncated is False
    assert all(c.closed for c in net.conns)


def test_http_error_status_comes_back_as_its_status(conn):
    e = Env(conn, net=FakeNet(status=503, body=b"busy"))
    r, _ = e.call()
    assert r.sent and r.status == 503 and r.body == b"busy"


def test_connect_failure_certainly_did_not_arrive(conn):
    net = FakeNet()
    net.connect_error = ConnectionRefusedError()
    e = Env(conn, net=net)
    r, row = e.call()
    assert not r.sent and r.transport_error and r.may_have_arrived is False
    assert r.reason == "transport error: ConnectionRefusedError" and row["decision"] == "sent"
    net.connect_error = ssl.SSLCertVerificationError("certificate verify failed")
    assert e.call()[0].may_have_arrived is False


def test_failure_after_connect_may_have_arrived(conn):
    net = FakeNet()
    net.request_error = TimeoutError()
    e = Env(conn, net=net)
    r, row = e.call()
    assert not r.sent and r.transport_error and r.may_have_arrived is True
    assert row["decision"] == "sent" and all(c.closed for c in net.conns)


# -- the key ----------------------------------------------------------------------------------
def test_key_header_is_sent_and_never_logged_or_shown(conn):
    from hera.privacy.scanners import default_scanners
    e = Env(conn, scanners=default_scanners())
    r, _ = e.call()
    assert e.net.requests[0]["headers"]["Authorization"] == KEY
    e.call({"nope": "x"})                                               # a block
    e.net.answers = ["127.0.0.1"]
    e.call()                                                            # a refused address
    e.gw.send(TOOL, [e.label("req", "pub", b"call")], purpose=PURPOSE)  # the wrong path
    rows = e.rows()
    assert len(rows) == 4
    for text in (str(rows), repr(e.gw.destinations[TOOL]), repr(e.gw.destinations[TOOL].tool), repr(r)):
        assert "invented-tool-key" not in text and KEY not in text
    assert "invented-provider-key" not in str(rows)
    assert translog.verify(conn) == (True, None)


# -- GW-F: one total deadline, the request segment is the payload, a failed connect's row ---------
class Clock:
    """A fake monotonic clock: only the fakes below move it."""

    def __init__(self):
        self.t = 500.0

    def __call__(self):
        return self.t


class DripSocket:
    """A fake TLS socket: the reply's head arrives in one receive, then its body one byte per (fake)
    second. Never touches a network."""

    def __init__(self, clock, head, body_len, handshake_wants=False):
        self.clock, self.head, self.left, self.handshake_wants = clock, head, body_len, handshake_wants
        self.sent, self.recvs, self.closed = [], 0, False

    def setblocking(self, flag):
        pass

    def settimeout(self, t):
        assert 0 < t <= 20                     # never more than what is left of the deadline

    def do_handshake(self):
        if self.handshake_wants:
            raise ssl.SSLWantReadError()

    def sendall(self, data, *a):
        self.sent.append(bytes(data))

    def recv_into(self, buf, *a):
        self.recvs += 1
        if self.head:
            n = min(len(buf), len(self.head))
            buf[:n], self.head = self.head[:n], self.head[n:]
            return n
        if not self.left:
            return 0
        self.clock.t += 1.0
        self.left -= 1
        buf[0:1] = b"x"
        return 1

    def fileno(self):
        return -1

    def close(self):
        self.closed = True


def pinned_rig(conn, monkeypatch, body_len, content_length=None, handshake_wants=False):
    """The real pinned connection and http.client over a DripSocket, with a fake clock."""
    clock = Clock()
    head = (b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n"
            % (body_len if content_length is None else content_length))
    sock = DripSocket(clock, head, body_len, handshake_wants)
    seen = {}

    def fake_create_connection(addr, timeout=None, *a, **kw):
        seen["addr"], seen["timeout"] = addr, timeout
        return sock

    class Ctx:
        verify_mode = ssl.CERT_REQUIRED
        check_hostname = True

        def wrap_socket(self, s, server_hostname=None, do_handshake_on_connect=True):
            seen["server_hostname"], seen["handshake_on_connect"] = server_hostname, do_handshake_on_connect
            return s
    monkeypatch.setattr(socket, "create_connection", fake_create_connection)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: pytest.fail("no resolution here"))
    e = Env(conn, monotonic=clock)
    e.gw.connector = lambda address, port, host, timeout: gwmod._PinnedHTTPSConnection(
        address, port, host, timeout, context=Ctx())
    return e, clock, sock, seen


def test_a_slow_drip_reply_ends_at_the_total_deadline(conn, monkeypatch):
    cap = 64 * 1024
    e, clock, sock, seen = pinned_rig(conn, monkeypatch, body_len=cap + 100)
    r, row = e.call()
    assert not r.sent and r.reason == gwmod.TOOL_TIMEOUT and r.reason == "transport error: timed out"
    assert r.transport_error and r.may_have_arrived is True              # the request had left
    assert r.body == b"" and r.status is None and not r.truncated        # no partial body
    assert row["decision"] == "sent" and row["reason"] == ""             # the one row, written before
    assert clock.t - 500.0 <= 20                                         # timeout_s, not cap seconds
    assert sock.recvs < 30 and sock.left > cap                           # far from cap x drip time
    assert b"".join(sock.sent).startswith(b"GET /api/v1/lookup?package=demo HTTP/1.1\r\n")
    assert sock.closed
    assert seen == {"addr": (PUBLIC_IP, 443), "timeout": 20.0, "server_hostname": "pkgindex.example",
                    "handshake_on_connect": False}


def test_a_drip_that_finishes_inside_the_deadline_is_read_whole(conn, monkeypatch):
    e, clock, sock, _ = pinned_rig(conn, monkeypatch, body_len=5)
    r, row = e.call()
    assert r.sent and r.status == 200 and r.body == b"xxxxx" and not r.truncated
    assert row["decision"] == "sent" and row["reason"] == "" and clock.t - 500.0 == 5
    assert sock.closed


def test_a_handshake_that_never_finishes_ends_at_the_deadline(conn, monkeypatch):
    e, clock, sock, _ = pinned_rig(conn, monkeypatch, body_len=0, handshake_wants=True)
    waits = []

    def fake_select(r, w, x, timeout):
        waits.append(timeout)
        clock.t += 7.0
        return r, w, []
    monkeypatch.setattr(gwmod.select, "select", fake_select)
    r, row = e.call()
    assert not r.sent and r.reason == gwmod.TOOL_TIMEOUT and r.may_have_arrived is False
    assert waits == [20.0, 13.0, 6.0]                                    # each wait only what is left
    assert row["decision"] == "sent" and row["reason"] == f"{gwmod.TOOL_TIMEOUT}; may not have been delivered"
    assert sock.sent == [] and sock.closed


class LateResponse(FakeResponse):
    def __init__(self, status, body, clock, seconds):
        super().__init__(status, body)
        self.clock, self.seconds = clock, seconds

    def read(self, n=-1):
        self.clock.t += self.seconds
        return super().read(n)


def test_a_reply_after_the_deadline_is_never_handed_over_whatever_the_connection(conn):
    clock = Clock()

    class LateNet(FakeNet):
        def connect(self, address, port, server_hostname, timeout):
            c = super().connect(address, port, server_hostname, timeout)
            c.getresponse = lambda: LateResponse(200, b"late body", clock, self.seconds)
            return c
    net = LateNet()
    e = Env(conn, net=net, monotonic=clock)
    net.seconds = 21.0
    r, row = e.call()
    assert not r.sent and r.reason == gwmod.TOOL_TIMEOUT and r.body == b"" and r.may_have_arrived
    assert row["decision"] == "sent" and row["reason"] == "" and all(c.closed for c in net.conns)
    net.seconds = 19.0
    r, _ = e.call()
    assert r.sent and r.body == b"late body"


def test_a_request_segment_that_is_not_the_payload_is_refused(conn):
    e = Env(conn)
    for segs in ([e.label("call", "pub", b"call x_pkgdocs")],
                 [e.label("req", "pub", b"package=demo"), e.label("other", "pub", b"more")],
                 [e.label("near", "pub", b"package=demo\n")]):
        r, row = e.call({"package": "demo"}, segs)
        assert not r.sent and r.reason == "request segment is not the payload"
        assert row["decision"] == "blocked" and row["reason"] == r.reason
        assert row["payload_hash"] == sha(b"package=demo")
        assert e.net.resolves == [] and e.net.connects == [] and e.net.requests == []
    r, row = e.call({"package": "demo"}, [e.label("req", "pub", b"package=demo")])
    assert r.sent and row["decision"] == "sent" and len(e.net.connects) == 1
    p = Env(conn, dests={TOOL: tool_dest("POST")})
    body = b'{"package":"zeta"}'
    assert p.call({"package": "zeta"}, [p.label("req", "pub", body)])[0].sent
    assert p.call({"package": "zeta"}, [p.label("req2", "pub", b"package=zeta")])[0].reason == \
        "request segment is not the payload"


def test_the_request_segment_rule_is_unconditional_with_the_default_seam_connector(conn):
    e = Env(conn)
    r, row = e.call({"package": "demo"}, [e.label("call", "pub", b"call x_pkgdocs")])
    assert not r.sent and r.reason == "request segment is not the payload"
    assert row["decision"] == "blocked" and row["reason"] == r.reason
    assert e.net.resolves == [] and e.net.connects == [] and e.net.requests == []


def test_a_connector_that_raises_records_may_not_have_been_delivered(conn):
    net = FakeNet()
    e = Env(conn, net=net)

    def refuse(address, port, server_hostname, timeout):
        raise OSError("no route")
    e.gw.connector = refuse
    r, row = e.call()
    assert not r.sent and r.transport_error and r.may_have_arrived is False
    assert r.reason == "transport error: OSError"
    assert row["decision"] == "sent" and row["reason"] == "transport error: OSError; may not have been delivered"
    assert row["payload_hash"] == sha(b"package=demo")
    e.gw.connector = net.connect
    net.connect_error = ConnectionRefusedError()
    r, row = e.call()
    assert row["reason"] == "transport error: ConnectionRefusedError; may not have been delivered"
    assert net.requests == [] and all(c.closed for c in net.conns)
    net.connect_error = None
    r, row = e.call()
    assert r.sent and row["reason"] == ""                     # a connected call's row is unmarked
    assert translog.verify(conn) == (True, None)


def test_a_row_that_cannot_be_written_after_connect_sends_nothing(conn, monkeypatch):
    net = FakeNet()
    e = Env(conn, net=net)
    seg = e.label("req", "pub", b"package=demo")

    def broken(*a, **kw):
        raise RuntimeError("disk full")
    monkeypatch.setattr(translog, "append", broken)
    r = e.gw.send_tool(TOOL, [seg], params={"package": "demo"}, purpose=PURPOSE, task_id="t1")
    assert not r.sent and r.reason == "internal error" and r.transmission_seq is None
    assert len(net.connects) == 1 and net.requests == [] and all(c.closed for c in net.conns)
