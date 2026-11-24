"""W4.8: tier 2, a worker serves a whole model as a remote provider (docs/DHCA-v2.md D3, section 6).

DONE (1) the worker forwards to 127.0.0.1 only, through `modelhost.loopback_post`; (2) the gate treats
the worker destination as remote, so a sensitive payload is blocked exactly as for a cloud provider;
(3) calls appear in the cost ledger and the transmission log; (4) non-streaming, a bounded
per-destination timeout; (5) jobs and serve modes are exclusive, enforced worker-side. Plus the
models.lock rule on the worker, request and reply caps, the forwarded subset, the pool's use of the
tier 2 router, and the two review items (W4.5: failed `.part` adoption; W4.4b: listener pin, `_plan`
errors, non-ASCII Content-Length).

Everything is invented: certificates (tests/test_gateway_worker.py), model bytes, replies. The model
server is a tiny HTTP server on 127.0.0.1 inside the test; no real model runs."""
import ast
import hashlib
import inspect
import json
import socket
import threading
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from hera import modelhost, modelpolicy
from hera.artifacts.store import ArtifactCorrupt
from hera.config import Budget, TierPrice
from hera.dhca import policies as POL
from hera.dhca import protocol as P
from hera.ledger import Ledger
from hera.privacy import gateway as G
from hera.privacy.gateway import Destination, Gateway, SendResult
from hera.privacy.grants import GrantStore
from hera.privacy.labels import LabelStore, content_hash, label_bytes
from hera.privacy.policy import Policy
from hera.providers import registry
from hera.providers import worker as PW
from hera.providers.base import Message, ProviderBlocked, ProviderError
from hera.providers.openai_compat import OpenAICompatProvider
from hera.types import RepoClass
from hera.worker import serve as SV
from hera.worker import server as S

from test_gateway_worker import LAN, WORKER_DER, WORKER_PIN, certs  # noqa: F401
from test_network_isolation import LOOPBACK_ONLY, WORKER_LISTENER, banned_imports
from test_worker_server import WID, config, http_bytes, make_service, raw_post

SRC = Path(__file__).resolve().parents[1] / "src" / "hera"
MODEL = "invented-7b.gguf"
CHAT = SV.SERVE_PATH
DHCA_URL = "https://pc-1.lan.invented:8443/v1/dhca"
LAN2 = "192.168.50.21"
PRICES = {"worker": TierPrice(0.0, 0.0), "cheap": TierPrice(1.0, 4.0), "local": TierPrice(0.0, 0.0)}
COMPLETION = json.dumps({"id": "chatcmpl-invented", "object": "chat.completion", "model": MODEL,
                         "choices": [{"index": 0, "finish_reason": "stop",
                                      "message": {"role": "assistant", "content": "invented answer"}}],
                         "usage": {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15}}).encode()


def chat_body(**kw):
    body = {"model": MODEL, "messages": [{"role": "user", "content": "say hi"}], "max_tokens": 64,
            "stream": False}
    body.update(kw)
    return json.dumps(body).encode()


# ================================================================ fixtures: model server, lock, worker

class FakeModelServer:
    """An OpenAI-compatible chat server on 127.0.0.1 (invented replies), recording each request."""

    def __init__(self, status=200, body=COMPLETION):
        self.status, self.body, self.requests = status, body, []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                data = self.rfile.read(int(self.headers["Content-Length"]))
                outer.requests.append((self.path, data))
                body = outer.body(data) if callable(outer.body) else outer.body
                self.send_response(outer.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def model_server():
    srv = FakeModelServer()
    yield srv
    srv.close()


@pytest.fixture
def locked(tmp_path):
    f = tmp_path / "models" / "invented-7b-q4.gguf"
    f.parent.mkdir()
    f.write_bytes(b"GGUF" + bytes(range(60)))
    lock = tmp_path / "worker-models.lock"
    modelpolicy.add_entry(f, name=MODEL, lock=lock)
    return f, lock


def serve_config(tmp_path, certs, locked, port, **kw):
    f, lock = locked
    base = dict(mode="serve", serve_port=port, serve_model=MODEL, serve_model_path=str(f),
                models_lock=str(lock))
    base.update(kw)
    return config(tmp_path, certs, **base)


def settings(locked, port, **kw):
    f, lock = locked
    base = dict(port=port, model=MODEL, model_path=str(f), lock=str(lock))
    base.update(kw)
    return SV.ServeSettings(**base)


@pytest.fixture
def serve_listener(tmp_path, certs, locked, model_server):
    srv = S.WorkerServer(serve_config(tmp_path, certs, locked, model_server.port)).start()
    yield srv
    srv.close()


def chat_post(port, body, certs, *, headers=None, length=None):
    return raw_post(port, http_bytes(body, path=CHAT, headers=headers, length=length), certs["coordinator"])


# ================================================================ DONE 1: forwarding reaches 127.0.0.1 only

def test_the_listener_pin_is_one_file_and_serve_imports_no_network_library():
    assert set(WORKER_LISTENER) == {"worker/server.py"}                 # W4.4b review item
    assert set(LOOPBACK_ONLY) == {"modelhost.py"}
    assert set(banned_imports(ast.parse((SRC / "worker" / "server.py").read_text()))) == {"http.server", "ssl"}
    assert banned_imports(ast.parse((SRC / "worker" / "serve.py").read_text())) == []
    assert banned_imports(ast.parse((SRC / "providers" / "worker.py").read_text())) == []


def _names(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return ({n.id for n in ast.walk(tree) if isinstance(n, ast.Name)},
            {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)})


def test_the_worker_program_opens_no_client_socket_outside_the_helper():
    for name in ("server.py", "serve.py", "runtime.py"):
        names, attrs = _names(SRC / "worker" / name)
        assert "socket" not in names, name                  # no socket module in scope (the server's own
        assert not (names | attrs) & {"HTTPConnection", "HTTPSConnection", "create_connection", "connect",
                                      "connect_ex", "urlopen", "socketpair"}, name   # listener only accepts)
    tree = ast.parse((SRC / "worker" / "serve.py").read_text(encoding="utf-8"))
    calls = {ast.unparse(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call)}
    assert "modelhost.loopback_post" in calls
    assert not {c for c in calls if c.startswith("modelhost.")} - {"modelhost.loopback_post"}


def test_the_helper_can_name_no_host_and_only_the_chat_path():
    assert "host" not in inspect.signature(modelhost.loopback_post).parameters
    for path in ("/v1/models", "/v1/completions", "http://192.168.50.20/v1/chat/completions", ""):
        with pytest.raises(ValueError):
            modelhost.loopback_post(8080, path, b"{}", timeout=1, max_reply_bytes=10)
    for kw in (dict(timeout=601), dict(timeout=0), dict(timeout=True), dict(max_reply_bytes=0)):
        with pytest.raises(ValueError):
            modelhost.loopback_post(8080, CHAT, b"{}", **{"timeout": 1, "max_reply_bytes": 10, **kw})


def test_a_forwarded_request_connects_to_127_0_0_1_on_the_configured_port_only(locked, model_server, monkeypatch):
    seen, helper = [], []
    real_create, real_post = socket.create_connection, modelhost.loopback_post

    def create_connection(address, *a, **kw):
        seen.append(tuple(address[:2]))
        return real_create(address, *a, **kw)

    def post(*a, **kw):
        helper.append((a[0], a[1], kw["timeout"], kw["max_reply_bytes"]))
        return real_post(*a, **kw)
    monkeypatch.setattr(socket, "create_connection", create_connection)
    monkeypatch.setattr(SV.modelhost, "loopback_post", post)
    fw = SV.Forwarder(settings(locked, model_server.port))
    status, body = fw.handle(chat_body())
    assert status == 200 and json.loads(body)["choices"][0]["message"]["content"] == "invented answer"
    assert seen == [("127.0.0.1", model_server.port)]
    assert helper == [(model_server.port, CHAT, SV.DEFAULT_FORWARD_TIMEOUT_S, SV.TIER2_COMPLETION_CAP_BYTES)]
    assert [p for p, _ in model_server.requests] == [CHAT]


def test_the_model_server_not_answering_is_503(locked):
    with socket.socket() as s:                       # a port with nothing listening
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    status, body = SV.Forwarder(settings(locked, port, timeout_s=2)).handle(chat_body())
    assert status == 503 and b"did not answer" in body


# ================================================================ forwarded subset and caps

def test_the_forwarded_body_is_the_re_encoded_subset_with_the_served_model(locked, model_server):
    fw = SV.Forwarder(settings(locked, model_server.port))
    body = chat_body(temperature=0.2, top_p=0.9, stop=["\n\n"], seed=7, parallel_tool_calls=False,
                     tool_choice="auto", chat_template_kwargs={"enable_thinking": False}, store=False,
                     tools=[{"type": "function", "function": {"name": "read_file", "description": "d",
                                                              "parameters": {"type": "object"}}}],
                     messages=[{"role": "system", "content": "be brief"}, {"role": "user", "content": "hi"},
                               {"role": "assistant", "content": "",
                                "tool_calls": [{"id": "call_1", "type": "function",
                                                "function": {"name": "read_file", "arguments": "{}"}}]},
                               {"role": "tool", "tool_call_id": "call_1", "content": "file text"}])
    assert fw.handle(body)[0] == 200
    sent = json.loads(model_server.requests[0][1])
    want = json.loads(body)
    del want["store"]
    assert sent == want and sent["model"] == MODEL and sent["stream"] is False


def coordinator_request_body(max_tokens=64, **opts):
    """The exact bytes HERA's own adapter builds for a worker provider."""
    gw = Gateway(None, None, None, {"tier2:pc-1": PW.tier2_destination("pc-1", DHCA_URL, fingerprint=WORKER_PIN,
                                                                       client_cert="c", client_key="k")})
    p = PW.WorkerProvider("tier2:pc-1", "worker", MODEL, gw, Ledger(None, Budget(), PRICES), worker_id="pc-1")
    msgs = [Message("system", "s", b"be brief"), Message("user", "u", b"say hi")]
    return p._build(msgs, max_tokens, p.render_tools([{"name": "t", "description": "d",
                                                        "parameters": {"type": "object"}}]), opts)


def test_the_coordinator_s_own_request_is_accepted_unchanged(locked, model_server):
    body = coordinator_request_body(temperature=0, tool_choice="auto")
    assert SV.Forwarder(settings(locked, model_server.port)).handle(body)[0] == 200
    assert json.loads(model_server.requests[0][1]) == json.loads(body)


DENIED = [
    (chat_body(lora=[{"id": 0, "scale": 1.0}]), 400),                     # selects an adapter
    (chat_body(n_probs=5), 400),
    (chat_body(web_search_options={}), 400),                              # a server-side network tool
    (chat_body(response_format={"type": "json_object"}), 400),
    (chat_body(stream=True), 400),
    (chat_body(store=True), 400),
    (chat_body(tools=[{"type": "web_search"}]), 400),
    (chat_body(tools=[{"type": "mcp", "server_url": "https://invented.example"}]), 400),
    (chat_body(messages=[{"role": "user", "content": [{"type": "image_url",
                                                         "image_url": {"url": "https://invented.example/x.png"}}]}]), 400),
    (chat_body(messages=[{"role": "user", "content": "x", "extra": 1}]), 400),
    (chat_body(messages=[]), 400),
    (chat_body(max_tokens=10 ** 6), 400),
    (chat_body(max_tokens=True), 400),
    (chat_body(max_completion_tokens=10), 400),                           # both limits
    (json.dumps({"model": MODEL, "messages": [{"role": "user", "content": "x"}]}).encode(), 400),   # no limit
    (chat_body(temperature=float("nan")), 400),                           # NaN is refused
    (chat_body(model="other-model.gguf"), 403),
    (chat_body(model=None), 403),
    (b'{"model":"a","model":"b"}', 400),
    (b"not json", 400),
    (b"[]", 400),
    ("é".encode("latin-1"), 400),
]


@pytest.mark.parametrize("body, status", DENIED)
def test_fields_that_could_reach_further_are_refused_and_nothing_is_forwarded(locked, model_server, body, status):
    fw = SV.Forwarder(settings(locked, model_server.port))
    got, reply = fw.handle(body)
    assert got == status and json.loads(reply)["error"]["type"] == "hera_worker"
    assert fw.forwarded == 0 and model_server.requests == []


def test_an_oversize_chat_request_is_dropped_unread(serve_listener, certs, model_server):
    status, body = chat_post(serve_listener.address[1], b"", certs, length=SV.MAX_SERVE_REQUEST_BYTES + 1)
    assert (status, body) == (413, b"") and model_server.requests == []


def test_a_reply_over_the_tier_2_completion_cap_is_not_forwarded(locked):
    srv = FakeModelServer(body=b"x" * (SV.TIER2_COMPLETION_CAP_BYTES + 1))
    try:
        status, body = SV.Forwarder(settings(locked, srv.port)).handle(chat_body())
    finally:
        srv.close()
    assert status == 502 and b"larger than the tier 2 cap" in body
    assert SV.TIER2_COMPLETION_CAP_BYTES == PW.TIER2_COMPLETION_CAP_BYTES == 2_000_000


@pytest.mark.parametrize("status, body, want", [
    (200, b"not json", 502), (200, b'{"no":"choices"}', 502), (503, b"{}", 503),
    (400, b'{"error":{"message":"context length exceeded"}}', 400), (302, b"", 502), (500, b"<html>", 500)])
def test_model_server_replies_are_checked(locked, status, body, want):
    srv = FakeModelServer(status=status, body=body)
    try:
        got, reply = SV.Forwarder(settings(locked, srv.port)).handle(chat_body())
    finally:
        srv.close()
    assert got == want
    if want == 400:
        assert reply == body                         # a JSON error from the model server is passed on
    if status == 500:
        assert b"<html>" not in reply


# ================================================================ models.lock on the worker (SEC.3)

def test_a_serve_worker_refuses_to_start_on_a_model_outside_its_lock(tmp_path, certs, locked, model_server):
    stray = tmp_path / "models" / "stray.gguf"
    stray.write_bytes(b"GGUF" + b"\x01" * 40)
    with pytest.raises(modelpolicy.ModelRefused, match="not in models.lock"):
        S.WorkerServer(serve_config(tmp_path, certs, locked, model_server.port, serve_model_path=str(stray)))
    with pytest.raises(modelpolicy.ModelRefused, match="not the models.lock name"):
        S.WorkerServer(serve_config(tmp_path, certs, locked, model_server.port, serve_model="renamed.gguf"))
    with pytest.raises(modelpolicy.ModelRefused):
        S.WorkerServer(serve_config(tmp_path, certs, locked, model_server.port,
                                    models_lock=str(tmp_path / "absent.lock")))
    pickle = tmp_path / "models" / "weights.bin"
    pickle.write_bytes(b"\x80\x04")
    with pytest.raises(modelpolicy.ModelRefused):
        S.WorkerServer(serve_config(tmp_path, certs, locked, model_server.port, serve_model_path=str(pickle)))
    cfg = tmp_path / "serve.json"
    c = serve_config(tmp_path, certs, locked, model_server.port, serve_model_path=str(stray))
    cfg.write_text(json.dumps({f: getattr(c, f) for f in c.__dataclass_fields__}))
    assert S.main(["--config", str(cfg)]) == 2


def test_a_request_for_a_model_absent_from_the_lock_is_refused(locked, model_server):
    fw = SV.Forwarder(settings(locked, model_server.port))
    assert fw.handle(chat_body(model="other.gguf"))[0] == 403
    f, lock = locked
    data = json.loads(lock.read_text())
    data["models"] = {}
    lock.write_text(json.dumps(data))                # the owner takes the model out of the lock
    status, body = fw.handle(chat_body())
    assert status == 403 and b"no longer in this worker's models.lock" in body
    assert model_server.requests == []
    lock.unlink()
    assert fw.handle(chat_body())[0] == 403


# ================================================================ DONE 5: jobs and serve are exclusive

def test_serve_settings_need_serve_mode_and_are_validated(tmp_path, certs, locked):
    for kw in (dict(serve_port=8080), dict(serve_model=MODEL), dict(models_lock="x"), dict(serve_timeout_s=60)):
        with pytest.raises(ValueError, match="exclusive"):
            config(tmp_path, certs, **kw)                         # a jobs worker takes no serve setting
    with pytest.raises(ValueError, match="mode"):
        config(tmp_path, certs, mode="both")
    for kw in (dict(serve_port=0), dict(serve_model=""), dict(serve_model="a/b.gguf"), dict(serve_model_path=""),
               dict(serve_timeout_s=601), dict(serve_timeout_s=0), dict(serve_max_tokens=0),
               dict(serve_max_tokens=10 ** 6), dict(path=CHAT)):
        with pytest.raises(ValueError):
            serve_config(tmp_path, certs, locked, 8080, **kw)


def test_a_serve_worker_refuses_jobs_and_blobs(tmp_path):
    svc = make_service(tmp_path)
    svc.mode = "serve"
    status, out = svc.handle(P.frame(P.encode(P.OfferRequest(
        job_id="0f8e2a64-5b1c-4d3e-9a7f-1c2b3d4e5f60", task_id="1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d",
        worker_id=WID, epoch=1, lease_nonce="ab" * 32, attempt_no=1, ttl_ms=90_000, job_spec_hash="cd" * 32))))
    reply, _ = P.unframe(out)
    assert status == 200 and (reply.status, reply.reason) == ("refused", "wrong_mode")
    for msg in (P.BlobHasRequest(hash="ab" * 32), P.PollRequest(job_id="0f8e2a64-5b1c-4d3e-9a7f-1c2b3d4e5f60",
                                                                epoch=1, lease_nonce="ab" * 32)):
        assert svc.handle(P.frame(P.encode(msg))) == (409, b"")
    assert svc.slot.lease.seen == ()
    with pytest.raises(ValueError):
        S.WorkerService(worker_id=WID, store=svc.store, runtime=svc.runtime, slot=svc.slot, max_wall_s=10,
                        max_blob_bytes=10, probe=lambda: None, mode="both")


def test_a_serve_listener_answers_chat_and_probe_and_reports_serve_mode(serve_listener, certs, model_server):
    status, body = chat_post(serve_listener.address[1], chat_body(), certs)
    assert status == 200 and json.loads(body)["choices"][0]["message"]["content"] == "invented answer"
    status, body = raw_post(serve_listener.address[1],
                            http_bytes(P.frame(P.encode(P.ProbeRequest(worker_id=WID)))), certs["coordinator"])
    assert status == 200 and P.unframe(body)[0].mode == "serve"


def test_a_jobs_listener_has_no_chat_route(tmp_path, certs, model_server):
    srv = S.WorkerServer(config(tmp_path, certs)).start()
    try:
        assert srv.forwarder is None and srv.server.forwarder is None
        assert chat_post(srv.address[1], chat_body(), certs) == (404, b"")
    finally:
        srv.close()
    assert model_server.requests == []


def test_chat_is_served_only_after_the_mtls_pin_check(serve_listener, certs, model_server):
    from test_worker_server import _attempt          # the same helper the W4.4b listener tests use
    assert _attempt(serve_listener.address[1], certs["other"]) is None
    assert model_server.requests == [] and serve_listener.server.rejected >= 1


# ================================================================ coordinator side: a remote provider

def probe_reply(wid, mode="serve"):
    return P.frame(P.encode(S.local_probe(wid, "none", sandbox_ok=False, wall_ms=lambda: 1, mode=mode)))


class FakeProbeConn:
    """The ready poll's connection (destination tier2-ready:<worker>): answers per `env.probe`."""

    def __init__(self, env, host):
        self.env, self.host, self.wid = env, host, host.split(".")[0]

    def set_deadline(self, deadline, monotonic):
        pass

    def connect(self):
        self.env.probes.append(self.host)
        how = self.env.probe.get(self.host, "serve")
        if isinstance(how, BaseException):
            raise how

    def peer_certificate(self):
        return WORKER_DER

    def request(self, method, target, body=None, headers=None):
        assert (method, target) == ("POST", "/v1/dhca") and P.unframe(body)[0].KIND == "probe"

    def getresponse(self):
        how = self.env.probe.get(self.host, "serve")
        body = probe_reply(self.wid, how) if how in ("serve", "jobs") else b"garbage"
        return types.SimpleNamespace(status=200, read=lambda n=None: body[:n])

    def close(self):
        pass


class FakeWorkerConn:
    """The gateway's worker seam: one pinned connection per call, answering per host."""

    def __init__(self, env, host):
        self.env, self.host = env, host

    def set_deadline(self, deadline, monotonic):
        pass

    def connect(self):
        self.env.connects.append(self.host)
        err = self.env.behaviour.get(self.host, {}).get("connect_error")
        if err:
            raise err

    def peer_certificate(self):
        return WORKER_DER

    def request(self, method, target, body=None, headers=None):
        self.env.requests.append((self.host, method, target, body, dict(headers or {})))
        hook = self.env.behaviour.get(self.host, {}).get("on_request")
        if hook:
            hook()

    def getresponse(self):
        b = self.env.behaviour.get(self.host, {})
        return types.SimpleNamespace(status=b.get("status", 200),
                                     read=lambda n=None: b.get("body", COMPLETION)[:n])

    def close(self):
        pass


class Coord:
    def __init__(self, conn, certs):
        self.conn, self.certs = conn, certs
        self.labels, self.grants = LabelStore(conn), GrantStore(conn)
        self.policy = Policy(repos={"pub": (None, RepoClass.PUBLIC), "prop": (None, RepoClass.PROPRIETARY),
                                    "sens": (None, RepoClass.SENSITIVE)})
        self.ledger = Ledger(conn, Budget(), PRICES)
        self.connects, self.requests, self.timeouts, self.behaviour = [], [], [], {}
        self.probes, self.probe = [], {}              # ready polls made; per-host probe answer
        self.now = [0]
        hosts = {"pc-1.lan.invented": [LAN], "pc-2.lan.invented": [LAN2]}

        def connector(address, port, host, timeout, context):
            if timeout == PW.READY_TIMEOUT_S:
                return FakeProbeConn(self, host)
            self.timeouts.append(timeout)
            return FakeWorkerConn(self, host)
        self.gw = Gateway(conn, self.labels, self.grants, {}, resolver=lambda h, p: hosts[h],
                          worker_connector=connector, clock=lambda: 1000.0)

    def add_worker(self, wid, enabled=1):
        url = f"https://{wid}.lan.invented:8443/v1/dhca"
        self.conn.execute("INSERT INTO workers(worker_id, name, endpoint_url, cert_fingerprint, allowed_labels_json, "
                          "enabled, added_by, added_at) VALUES (?, ?, ?, ?, '[\"public\"]', ?, 'human:owner', 1.0)",
                          (wid, wid, url, WORKER_PIN, enabled))

    def pool(self, *wids, **kw):
        for wid in wids:
            self.add_worker(wid)
        crt, key = self.certs["coordinator"]
        return registry.build_tier2_pool(self.conn, self.gw, self.ledger, model=MODEL,
                                         serves={w: (MODEL,) for w in wids}, client_cert=crt, client_key=key,
                                         clock_ms=lambda: self.now[0], **kw)

    def msg(self, aid, repo, data, role="user"):
        label_bytes(self.labels, self.policy, artefact_id=aid, repo_id=repo, data=data)
        return Message(role, aid, data)

    def rows(self, ready=False):
        rows = [dict(r) for r in self.conn.execute("SELECT * FROM transmissions ORDER BY seq")]
        return [r for r in rows if ready or not r["destination"].startswith(PW.READY_PREFIX)]

    def calls(self):
        return [dict(r) for r in self.conn.execute("SELECT * FROM model_calls ORDER BY rowid")]


@pytest.fixture
def co(conn, certs):
    return Coord(conn, certs)


def test_the_destination_is_worker_kind_remote_and_pinned(co):
    pool = co.pool("pc-1")
    dest = co.gw.destinations["tier2:pc-1"]
    assert dest.worker is not None and not dest.local and not G.is_loopback_url(dest.url)
    assert dest.url == "https://pc-1.lan.invented:8443/v1/chat/completions"
    assert dest.worker.fingerprint == WORKER_PIN and dest.worker.max_response_bytes == 2_000_000
    assert "pc-1" not in co.gw.destinations                   # the DHCA destination is a different name
    assert pool.absent == {} and pool.tier == "worker"
    for url in ("https://127.0.0.1:8443/v1/dhca", "https://localhost/v1", "http://pc-1.lan.invented/v1"):
        with pytest.raises(ValueError):
            PW.tier2_destination("pc-1", url, fingerprint=WORKER_PIN, client_cert="c", client_key="k")


# ---------------------------------------------------------------- DONE 2: remote for the gate

def test_a_sensitive_payload_is_blocked_exactly_as_for_a_cloud_provider(co):
    pool = co.pool("pc-1")
    co.gw.add_destination(Destination("cloud", "https://api.invented.example/v1/chat/completions",
                                      {"Authorization": "Bearer invented-key"}))
    cloud = OpenAICompatProvider("cloud", "cheap", "invented-cloud", co.gw, co.ledger)
    sens = co.msg("s", "sens", b"raw secret notes")
    reasons = []
    for provider in (cloud, pool):
        with pytest.raises(ProviderBlocked) as e:
            provider.complete([sens], max_tokens=32, task_id="t1")
        reasons.append(e.value.reason)
    assert reasons[0] == reasons[1] == "destination not permitted for these labels"
    rows = co.rows()
    assert [(r["destination"], r["decision"], r["reason"]) for r in rows] == [
        ("cloud", "blocked", reasons[0]), ("tier2:pc-1", "blocked", reasons[0])]
    assert co.connects == [] and co.requests == [] and co.calls() == []


def test_unlabelled_and_proprietary_content_follow_the_remote_rules(co):
    pool = co.pool("pc-1")
    with pytest.raises(ProviderBlocked, match="unlabelled segment"):
        pool.complete([Message("user", "ghost", b"never labelled")], max_tokens=32)
    prop = co.msg("p", "prop", b"proprietary invented code")
    co.grants.create(content_hashes=[content_hash(b"proprietary invented code")], destinations=["pc-1"],
                     purpose="implement", expires_at=2000, grant_id="g-dhca")
    with pytest.raises(ProviderBlocked):                     # a grant for the DHCA destination does not count
        pool.complete([prop], max_tokens=32)
    co.grants.create(content_hashes=[content_hash(b"proprietary invented code")], destinations=["tier2:pc-1"],
                     purpose="implement", expires_at=2000, grant_id="g-tier2")
    assert pool.complete([prop], max_tokens=32).text == "invented answer"
    assert len(co.requests) == 1


# ---------------------------------------------------------------- DONE 3: ledger and transmission log

def test_a_call_is_in_the_cost_ledger_and_the_transmission_log(co):
    pool = co.pool("pc-1")
    reply = pool.complete([co.msg("u", "pub", b"say hi")], max_tokens=64, task_id="t1", purpose="implement")
    assert reply.text == "invented answer"
    (host, method, target, body, headers), = co.requests
    assert (host, method, target) == ("pc-1.lan.invented", "POST", "/v1/chat/completions")
    assert headers["Content-Type"] == "application/json"
    call, = co.calls()
    assert (call["destination"], call["tier"], call["model_id"], call["task_id"], call["purpose"]) == (
        "tier2:pc-1", "worker", MODEL, "t1", "implement")
    assert (call["input_tokens"], call["output_tokens"], call["usd"]) == (12, 3, 0.0)
    row, = co.rows()
    assert (row["destination"], row["decision"], row["purpose"], row["task_id"]) == (
        "tier2:pc-1", "sent", "implement", "t1")
    assert row["payload_hash"] == content_hash(body)


def test_a_transport_error_is_logged_and_estimated_in_the_ledger(co):
    pool = co.pool("pc-1")
    co.behaviour["pc-1.lan.invented"] = {"on_request": lambda: (_ for _ in ()).throw(ConnectionResetError())}
    with pytest.raises(PW.Tier2Busy):
        pool.complete([co.msg("u", "pub", b"say hi")], max_tokens=64, task_id="t1")
    assert [r["decision"] for r in co.rows()] == ["sent"]
    call, = co.calls()
    assert call["purpose"] == "implement:transport_error:estimated" and call["usd"] == 0.0


# ---------------------------------------------------------------- DONE 4: non-streaming, bounded timeout

def test_requests_are_non_streaming_and_max_tokens_is_bounded(co):
    pool = co.pool("pc-1")
    pool.complete([co.msg("u", "pub", b"say hi")], max_tokens=64)
    assert json.loads(co.requests[0][3])["stream"] is False
    member = pool._members["pc-1"].provider
    for bad in (0, PW.TIER2_MAX_TOKENS + 1, True):
        with pytest.raises(ProviderError, match="max_tokens"):
            member.complete([co.msg("u", "pub", b"say hi")], max_tokens=bad)
    with pytest.raises(ProviderError, match="non-streaming"):
        member.complete([co.msg("u", "pub", b"say hi")], max_tokens=8, stream=True)
    assert len(co.requests) == 1


def test_the_per_destination_timeout_is_bounded_300_to_600_seconds(co):
    co.pool("pc-1")
    assert co.gw.destinations["tier2:pc-1"].worker.timeout_s == PW.TIER2_DEFAULT_TIMEOUT_S == 600
    for ok in (300, 450.5, 600):
        assert PW.tier2_destination("pc-1", DHCA_URL, fingerprint=WORKER_PIN, client_cert="c", client_key="k",
                                    timeout_s=ok).worker.timeout_s == ok
    for bad in (60, 299.9, 600.1, True, float("inf")):
        with pytest.raises(ValueError, match="timeout_s"):
            PW.tier2_destination("pc-1", DHCA_URL, fingerprint=WORKER_PIN, client_cert="c", client_key="k",
                                 timeout_s=bad)
    # a worker destination built by hand with the gateway's 60 s default is not a tier 2 provider
    co.gw.add_destination(Destination("tier2:pc-9", "https://pc-1.lan.invented:8443/v1/chat/completions",
                                      worker=G.WorkerEndpoint(fingerprint=WORKER_PIN, client_cert="c",
                                                              client_key="k")))
    with pytest.raises(ValueError, match="timeout_s"):
        PW.WorkerProvider("tier2:pc-9", "worker", MODEL, co.gw, co.ledger, worker_id="pc-9")
    assert SV.ServeSettings(port=1, model=MODEL, model_path="/x", timeout_s=600).timeout_s == 600
    with pytest.raises(ValueError):
        SV.ServeSettings(port=1, model=MODEL, model_path="/x", timeout_s=600.5)


def test_the_gateway_uses_the_tier_2_timeout_and_cap(co):
    pool = co.pool("pc-1")
    pool.complete([co.msg("u", "pub", b"say hi")], max_tokens=8)
    assert co.timeouts == [600.0]
    co.behaviour["pc-1.lan.invented"] = {"body": b"x" * (PW.TIER2_COMPLETION_CAP_BYTES + 1)}
    with pytest.raises(ProviderError, match="malformed"):
        pool.complete([co.msg("u", "pub", b"say hi")], max_tokens=8)
    assert co.rows()[-1]["decision"] == "sent"


# ---------------------------------------------------------------- the pool and the router

def test_a_transport_error_cools_the_worker_down_and_the_next_is_tried(co):
    pool = co.pool("pc-1", "pc-2")
    co.behaviour["pc-1.lan.invented"] = {"connect_error": ConnectionRefusedError()}
    m = co.msg("u", "pub", b"say hi")
    assert pool.complete([m], max_tokens=8).text == "invented answer"
    assert co.connects == ["pc-1.lan.invented", "pc-2.lan.invented"]
    cool, = [e for e in pool.events if e["event"] == "tier2_cooldown"]
    assert (cool["worker_id"], cool["strikes"], cool["until_ms"]) == ("pc-1", 1, 5000)
    co.now[0] = 4999                                          # still cooling: straight to pc-2
    pool.complete([m], max_tokens=8)
    assert co.connects[2:] == ["pc-2.lan.invented"]
    co.now[0] = 5000                                          # cooled down: pc-1 first again, fails again
    pool.complete([m], max_tokens=8)
    assert co.connects[3:] == ["pc-1.lan.invented", "pc-2.lan.invented"]
    assert pool._members["pc-1"].cooldown_until_ms == 5000 + 10_000 and pool._members["pc-1"].strikes == 2
    co.behaviour.clear()
    co.now[0] = 15_000
    pool.complete([m], max_tokens=8)
    assert co.connects[-1] == "pc-1.lan.invented" and pool._members["pc-1"].strikes == 0


def test_a_503_cools_down_but_another_error_is_raised_at_once(co):
    pool = co.pool("pc-1", "pc-2")
    m = co.msg("u", "pub", b"say hi")
    co.behaviour["pc-1.lan.invented"] = {"status": 503, "body": b'{"error":{"message":"busy"}}'}
    assert pool.complete([m], max_tokens=8).text == "invented answer"
    assert [h for h, *_ in co.requests] == ["pc-1.lan.invented", "pc-2.lan.invented"]
    co.now[0] = 10 ** 6
    co.behaviour["pc-1.lan.invented"] = {"status": 500, "body": b'{"error":{"message":"boom"}}'}
    with pytest.raises(ProviderError) as e:
        pool.complete([m], max_tokens=8)
    assert e.value.status == 500 and not isinstance(e.value, PW.Tier2Busy)
    assert [h for h, *_ in co.requests][2:] == ["pc-1.lan.invented"]
    m1 = pool._members["pc-1"]                                # a 500 neither cools nor counts as a success
    assert (m1.strikes, m1.cooldown_until_ms) == (1, 5000)


def test_all_busy_is_an_explicit_error_with_no_queue(co):
    pool = co.pool("pc-1")
    m = co.msg("u", "pub", b"say hi")
    seen = []

    def during_request():                                     # a second request while pc-1's one slot is taken
        with pytest.raises(PW.Tier2Busy) as e:
            pool.complete([m], max_tokens=8)
        seen.append(e.value.reason)
    co.behaviour["pc-1.lan.invented"] = {"on_request": during_request}
    assert pool.complete([m], max_tokens=8).text == "invented answer"
    assert seen == ["all_busy"] and len(co.requests) == 1
    assert [e["event"] for e in pool.events] == ["tier2_busy"] and e_kind(pool) == "overloaded"


def e_kind(pool):
    try:
        PW.WorkerPool(MODEL, []).complete([], max_tokens=1)
    except PW.Tier2Busy as e:
        return e.kind


def test_ineligible_workers_are_unavailable_and_nothing_is_sent(co):
    ready = {"pc-1": False}
    pool = co.pool("pc-1", ready=lambda w: ready[w])
    m = co.msg("u", "pub", b"say hi")
    with pytest.raises(PW.Tier2Busy) as e:
        pool.complete([m], max_tokens=8)
    assert e.value.reason == "no_eligible_worker" and co.connects == [] and co.calls() == []
    ready["pc-1"] = True
    co.conn.execute("UPDATE workers SET enabled=0 WHERE worker_id='pc-1'")       # unpaired / disabled
    with pytest.raises(PW.Tier2Busy):
        pool.complete([m], max_tokens=8)
    co.conn.execute("UPDATE workers SET enabled=1, cert_fingerprint=? WHERE worker_id='pc-1'", ("ab" * 32,))
    with pytest.raises(PW.Tier2Busy):                         # re-pinned since the pool was built
        pool.complete([m], max_tokens=8)
    assert co.connects == []


def local_fallback(co, monkeypatch):
    co.gw.add_destination(Destination("local-llm", "http://127.0.0.1:9/v1/chat/completions", local=True))
    real = co.gw._post

    def post(dest, payload, **kw):
        if dest.local:
            return SendResult(sent=True, status=200, body=COMPLETION)
        return real(dest, payload, **kw)
    monkeypatch.setattr(co.gw, "_post", post)
    return OpenAICompatProvider("local-llm", "local", "invented-small", co.gw, co.ledger)


def test_the_local_fallback_is_used_only_when_configured_and_is_logged(co, monkeypatch):
    events = []
    fallback = local_fallback(co, monkeypatch)
    pool = co.pool("pc-1", ready=lambda w: False, fallback=fallback, on_event=events.append)
    reply = pool.complete([co.msg("u", "pub", b"say hi")], max_tokens=8, task_id="t1", purpose="implement")
    assert reply.text == "invented answer" and co.connects == []
    assert events == [{"event": "tier2_fallback", "reason": "no_eligible_worker", "model": MODEL,
                       "fallback": "local-llm", "task_id": "t1"}]
    call, = co.calls()
    assert (call["destination"], call["tier"], call["purpose"]) == (
        "local-llm", "local", "implement:tier2_fallback:no_eligible_worker")
    with pytest.raises(ValueError, match="local"):
        PW.WorkerPool(MODEL, [], fallback=pool._members["pc-1"].provider)


def test_a_block_is_never_turned_into_the_local_fallback(co, monkeypatch):
    pool = co.pool("pc-1", fallback=local_fallback(co, monkeypatch))
    with pytest.raises(ProviderBlocked):
        pool.complete([co.msg("s", "sens", b"raw secret notes")], max_tokens=8)
    assert co.calls() == [] and pool.events == []


def test_the_pool_lists_workers_it_cannot_use(co):
    co.add_worker("pc-1")
    crt, key = co.certs["coordinator"]
    pool = registry.build_tier2_pool(co.conn, co.gw, co.ledger, model=MODEL, client_cert=crt, client_key=key,
                                     serves={"pc-1": (MODEL,), "pc-3": (MODEL,), "pc-2": ("other.gguf",)})
    assert set(pool._members) == {"pc-1"} and set(pool.absent) == {"pc-3"}
    for tier in ("local", "no-price"):
        with pytest.raises(ValueError, match="tier"):
            registry.build_tier2_pool(co.conn, co.gw, co.ledger, model=MODEL, client_cert=crt, client_key=key,
                                      serves={"pc-1": (MODEL,)}, tier=tier)


# ================================================================ end to end over real mutual TLS

def test_end_to_end_coordinator_to_worker_to_loopback_model(conn, tmp_path, certs, locked, model_server):
    srv = S.WorkerServer(serve_config(tmp_path, certs, locked, model_server.port)).start()
    try:
        co = Coord(conn, certs)
        port = srv.address[1]

        def connector(address, port_, host, timeout, context):
            co.connects.append((address, port_, host, timeout))
            return G._WorkerConnection("127.0.0.1", port, host, timeout, context)
        co.gw.worker_connector = connector
        pool = co.pool("pc-1")
        reply = pool.complete([co.msg("u", "pub", b"say hi")], max_tokens=64, task_id="t1")
    finally:
        srv.close()
    assert reply.text == "invented answer"
    assert co.connects == [(LAN, 8443, "pc-1.lan.invented", PW.READY_TIMEOUT_S),     # the ready poll
                           (LAN, 8443, "pc-1.lan.invented", 600.0)]
    (path, forwarded), = model_server.requests
    assert path == CHAT
    sent = json.loads(forwarded)
    assert sent["model"] == MODEL and sent["stream"] is False and sent["messages"][-1]["content"] == "say hi"
    assert srv.forwarder.forwarded == 1 and srv.service.handled == 1                   # one probe
    assert [(r["destination"], r["decision"], r["purpose"]) for r in co.rows(ready=True)] == [
        ("tier2-ready:pc-1", "sent", "dhca:probe"), ("tier2:pc-1", "sent", "implement")]
    assert [(c["destination"], c["usd"]) for c in co.calls()] == [("tier2:pc-1", 0.0)]


# ================================================================ ALSO: review items

def test_a_failed_part_adoption_deletes_the_part_and_replies_committed_zero(tmp_path, monkeypatch):
    svc = make_service(tmp_path)
    data = b"invented blob bytes"
    h = hashlib.sha256(data).hexdigest()

    def refuse(expected, size):
        raise ArtifactCorrupt("invented adoption failure")
    monkeypatch.setattr(svc.store, "adopt_part", refuse)
    status, out = svc.handle(P.frame(P.encode(P.BlobPutRequest(hash=h, offset=0, length=len(data),
                                                                slice_sha256=h)), data))
    reply, _ = P.unframe(out)
    assert status == 200 and (reply.status, reply.committed) == ("bad_slice", 0)
    assert not (svc.store.tmp_dir / f"{h}.part").exists()
    status, out = svc.handle(P.frame(P.encode(P.BlobHasRequest(hash=h))))
    has, _ = P.unframe(out)
    assert (has.present, has.committed) == (False, 0)
    monkeypatch.undo()
    status, out = svc.handle(P.frame(P.encode(P.BlobPutRequest(hash=h, offset=0, length=len(data),
                                                                slice_sha256=h)), data))
    assert P.unframe(out)[0].status == "ok" and svc.store.has(h)


@pytest.mark.parametrize("spec", [
    types.SimpleNamespace(workload="command", params={"env": {}, "argv": ["true"]}, requires={}, limits={},
                          inputs=()),                                                  # IndexError
    types.SimpleNamespace(workload="command", params={"env": {}, "argv": None}, requires={}, limits={},
                          inputs=("ab" * 32,)),                                         # TypeError
    types.SimpleNamespace(workload="command", params={"env": {}, "argv": ["true"]}, requires={},
                          limits={"wall_s": "60"}, inputs=("ab" * 32,)),               # TypeError (str > int)
    types.SimpleNamespace(workload="command", params={}, requires={}, limits={}, inputs=("ab" * 32,)),  # KeyError
])
def test_plan_errors_refuse_the_offer_instead_of_dropping_the_connection(tmp_path, monkeypatch, spec):
    svc = make_service(tmp_path)
    monkeypatch.setattr(S, "parse_job_spec", lambda data: spec)
    h = svc.store.put(b"invented spec bytes")
    status, out = svc.handle(P.frame(P.encode(P.OfferRequest(
        job_id="0f8e2a64-5b1c-4d3e-9a7f-1c2b3d4e5f60", task_id="1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d",
        worker_id=WID, epoch=1, lease_nonce="ab" * 32, attempt_no=1, ttl_ms=90_000, job_spec_hash=h))))
    reply, _ = P.unframe(out)
    assert status == 200 and (reply.status, reply.reason) == ("refused", "unsupported")
    assert not svc.job_running()


@pytest.mark.parametrize("value", ["²", "1¹", "½"])
def test_a_non_ascii_content_length_is_411_not_a_dropped_connection(serve_listener, certs, model_server, value):
    probe = P.frame(P.encode(P.ProbeRequest(worker_id=WID)))
    for path, body in (("/v1/dhca", probe), (CHAT, chat_body())):
        raw = (f"POST {path} HTTP/1.1\r\nHost: pc-1.lan.invented:8443\r\nContent-Length: {value}\r\n\r\n"
               .encode("latin-1") + body)
        assert raw_post(serve_listener.address[1], raw, certs["coordinator"]) == (411, b"")
    assert serve_listener.service.handled == 0 and model_server.requests == []
    # the listener is still serving afterwards
    assert chat_post(serve_listener.address[1], chat_body(), certs)[0] == 200


# ================================================================ Fable review fixes

class DripServer:
    """A loopback server that answers headers at once, then drips the body one byte per `gap` s."""

    def __init__(self, gap=0.1, total=1000):
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.gap, self.total, self.sent = gap, total, 0
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        import time as _t
        conn, _ = self.sock.accept()
        try:
            conn.recv(65536)
            conn.sendall(f"HTTP/1.1 200 OK\r\nContent-Length: {self.total}\r\n\r\n".encode())
            for _ in range(self.total):
                conn.sendall(b"x")
                self.sent += 1
                _t.sleep(self.gap)
        except OSError:
            pass
        finally:
            conn.close()

    def close(self):
        self.sock.close()


def test_a_slow_drip_reply_ends_at_the_one_total_deadline():
    import time as _t
    srv = DripServer(gap=0.05)
    try:
        start = _t.monotonic()
        with pytest.raises(modelhost.HostError):
            modelhost.loopback_post(srv.port, CHAT, b"{}", timeout=1.0, max_reply_bytes=10_000)
        elapsed = _t.monotonic() - start
    finally:
        srv.close()
    assert elapsed < 2.0                   # per-operation timeouts alone would let it run ~50 s
    assert 0 < srv.sent < srv.total


def test_the_deadline_is_recomputed_before_each_receive_on_the_injected_clock():
    srv = DripServer(gap=0.01, total=200)
    clock = [0.0]
    import time as _t

    def monotonic():                       # every look at the clock moves it 0.05 s on
        clock[0] += 0.05
        return clock[0]
    try:
        start = _t.monotonic()
        with pytest.raises(modelhost.HostError):
            modelhost.loopback_post(srv.port, CHAT, b"{}", timeout=1.0, max_reply_bytes=10_000,
                                    monotonic=monotonic)
    finally:
        srv.close()
    assert _t.monotonic() - start < 2.0 and clock[0] > 1.0


def test_a_listener_held_by_a_drip_is_released_at_serve_timeout_s(locked):
    import time as _t
    srv = DripServer(gap=0.05)
    try:
        start = _t.monotonic()
        status, _ = SV.Forwarder(settings(locked, srv.port, timeout_s=1.0)).handle(chat_body())
    finally:
        srv.close()
    assert status == 503 and _t.monotonic() - start < 2.0


@pytest.mark.parametrize("params", [
    {"type": "object", "properties": {"a": {"$ref": "https://invented.example/schema.json"}}},
    {"$ref": "http://192.168.50.9/s"},
    {"type": "object", "properties": {"a": {"items": [{"anyOf": [{"$ref": "file:///etc/passwd"}]}]}}},
    {"$defs": {"x": {"$dynamicRef": "https://invented.example/d"}}},
    {"properties": {"a": {"$ref": 5}}},
    {"properties": {"a": {"$ref": "other.json#/x"}}},
])
def test_a_non_local_ref_in_tool_parameters_is_refused_at_any_depth(locked, model_server, params):
    fw = SV.Forwarder(settings(locked, model_server.port))
    body = chat_body(tools=[{"type": "function", "function": {"name": "t", "parameters": params}}])
    status, reply = fw.handle(body)
    assert status == 400 and b"local references" in reply and model_server.requests == []


def test_local_refs_in_tool_parameters_pass(locked, model_server):
    params = {"type": "object", "$defs": {"p": {"type": "string"}},
              "properties": {"a": {"$ref": "#/$defs/p"}, "b": {"items": [{"$ref": "#"}]}}}
    body = chat_body(tools=[{"type": "function", "function": {"name": "t", "parameters": params}}])
    assert SV.Forwarder(settings(locked, model_server.port)).handle(body)[0] == 200
    assert json.loads(model_server.requests[0][1])["tools"][0]["function"]["parameters"] == params


def test_a_sleeping_worker_costs_one_short_ready_poll_then_cools_down(co):
    pool = co.pool("pc-1", "pc-2")
    co.probe["pc-1.lan.invented"] = TimeoutError()          # drops packets: the probe connect times out
    m = co.msg("u", "pub", b"say hi")
    assert pool.complete([m], max_tokens=8).text == "invented answer"
    assert co.probes == ["pc-1.lan.invented", "pc-2.lan.invented"]
    assert co.connects == ["pc-2.lan.invented"]              # no generation request went to pc-1
    assert co.gw.destinations["tier2-ready:pc-1"].worker.timeout_s == PW.READY_TIMEOUT_S == 5.0
    assert co.gw.destinations["tier2-ready:pc-1"].url == "https://pc-1.lan.invented:8443/v1/dhca"
    ev, = [e for e in pool.events if e["event"] == "tier2_not_ready"]
    assert (ev["worker_id"], ev["strikes"], ev["until_ms"]) == ("pc-1", 1, 5000)
    pool.complete([m], max_tokens=8)                         # still cooling: not even polled
    assert co.probes[2:] == ["pc-2.lan.invented"]
    probes = [r for r in co.rows(ready=True) if r["destination"].startswith("tier2-ready:")]
    assert {r["purpose"] for r in probes} == {"dhca:probe"} and len(probes) == 3


@pytest.mark.parametrize("answer", ["jobs", "garbage"])
def test_a_worker_not_answering_a_serve_probe_is_not_ready(co, answer):
    pool = co.pool("pc-1")
    co.probe["pc-1.lan.invented"] = answer
    with pytest.raises(PW.Tier2Busy):
        pool.complete([co.msg("u", "pub", b"say hi")], max_tokens=8)
    assert co.connects == [] and co.calls() == []


def test_the_ready_poll_bounds_a_silent_worker_on_a_real_socket(conn, certs):
    import time as _t
    silent = socket.create_server(("127.0.0.1", 0))          # accepts, never speaks TLS
    port = silent.getsockname()[1]
    try:
        co = Coord(conn, certs)
        seen = []

        def connector(address, port_, host, timeout, context):
            seen.append(timeout)
            return G._WorkerConnection("127.0.0.1", port, host, timeout, context)
        co.gw.worker_connector = connector
        pool = co.pool("pc-1", ready_timeout_s=0.5)
        start = _t.monotonic()
        with pytest.raises(PW.Tier2Busy):
            pool.complete([co.msg("u", "pub", b"say hi")], max_tokens=8)
        elapsed = _t.monotonic() - start
    finally:
        silent.close()
    assert seen == [0.5] and elapsed < 3.0                   # never the 600 s generation deadline
    for bad in (0, 10.5, True):
        with pytest.raises(ValueError):
            PW.ready_destination("pc-1", DHCA_URL, fingerprint=WORKER_PIN, client_cert="c", client_key="k",
                                 timeout_s=bad)


def test_the_pool_tier_is_its_workers_tier(co):
    assert co.pool("pc-1").tier == "worker"
    co.ledger.prices = dict(PRICES, own=TierPrice(0.0, 0.0))
    co.add_worker("pc-2")
    crt, key = co.certs["coordinator"]
    pool = registry.build_tier2_pool(co.conn, co.gw, co.ledger, model=MODEL, serves={"pc-2": (MODEL,)},
                                     client_cert=crt, client_key=key, tier="own")
    assert pool.tier == "own"
    other = registry.build_tier2_pool(co.conn, co.gw, co.ledger, model=MODEL, serves={"pc-1": (MODEL,)},
                                      client_cert=crt, client_key=key)._members["pc-1"].provider
    with pytest.raises(ValueError, match="one tier"):
        PW.WorkerPool(MODEL, [pool._members["pc-2"].provider, other])
