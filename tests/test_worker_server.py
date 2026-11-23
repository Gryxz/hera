"""W4.4b: the worker listener (docs/DHCA-v2.md D1, D2, sections 4, 5, 10).

Loopback only: the listener binds 127.0.0.1 and the coordinator side reaches it through the
gateway's `worker_connector` seam (as in tests/test_gateway_worker.py), while the destination names
an invented LAN host. Certificates, keys, jobs and bytes are invented. Jobs run with mechanism
`none` and `allow_unsandboxed=True` explicitly, as the other worker tests do."""
import ast
import hashlib
import json
import os
import socket
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from hera import sandbox
from hera.artifacts import manifest
from hera.artifacts.store import LocalArtifactStore
from hera.dhca import protocol as P
from hera.dhca.leases import WState
from hera.inference import JobSpec, encode_job_spec
from hera.privacy import gateway as G
from hera.privacy import translog
from hera.privacy.gateway import Destination, Gateway, Segment
from hera.privacy.grants import GrantStore
from hera.privacy.labels import LabelStore, label_bytes
from hera.privacy.policy import Policy
from hera.types import RepoClass
from hera.worker import server as S
from hera.worker.runtime import LeaseSlot, LocalWorkerRuntime

from test_gateway_worker import (LAN, URL, WORKER_DER, _COORDINATOR_CRT, _der, _pem, certs,  # noqa: F401
                                 endpoint)
from test_network_isolation import LOOPBACK_ONLY, WORKER_LISTENER, banned_imports

SRC = Path(__file__).resolve().parents[1] / "src" / "hera"
COORD_PIN = hashlib.sha256(_der(_COORDINATOR_CRT)).hexdigest()
WID = "pc-1"
JOB_A = "0f8e2a64-5b1c-4d3e-9a7f-1c2b3d4e5f60"
JOB_B = "6c1d2e3f-4a5b-4c6d-8e7f-0a1b2c3d4e5f"
TASK = "1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"
NONCE, NONCE2 = "ab" * 32, "cd" * 32
SLICE = P.SLICE_BYTES

# Invented client certificate signed by the invented coordinator key: it verifies against the
# worker's trust anchor (the coordinator certificate) but is not the pinned certificate.
_SIGNED_CRT = ("MIIBMTCB2AIBBzAKBggqhkjOPQQDAjAfMR0wGwYDVQQDDBRpbnZlbnRlZC1jb29yZGluYXRvcjAgFw0yNjEx"
    "MjMxMTUzMTNaGA8yMTI2MTAzMDExNTMxM1owKTEnMCUGA1UEAwweaW52ZW50ZWQtc2lnbmVkLWJ5LWNvb3JkaW5h"
    "dG9yMFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAE+EBTgM994nORiV2zyClatwvlBmd1CDRrKH7KK3y3U8M62A8f"
    "DhG4Fx33ty6CVUe/6qJdgpk0+ExwxSYtY8/jdzAKBggqhkjOPQQDAgNIADBFAiA8TDYAxexl/97L7npRrLULYn0N"
    "9a3lHBid9Dwitg5MfQIhAL0FGkgzCkNkJ99ocn6imLiUKVbxl1vr4ZEKrFZrdufa")
_SIGNED_KEY = ("MIGHAgEAMBMGByqGSM49AgEGCCqGSM49AwEHBG0wawIBAQQgC/bbYOdC8vW4Va6ideSJgMeEP4Rzld9Qp+fM"
    "Jh1Oe8KhRANCAAT4QFOAz33ic5GJXbPIKVq3C+UGZ3UINGsofsorfLdTwzrYDx8OEbgXHfe3LoJVR7/qol2CmTT4"
    "THDFJi1jz+N3")


class Clock:
    def __init__(self):
        self.t = 0

    def __call__(self):
        return self.t


@pytest.fixture
def signed(tmp_path):
    crt, key = tmp_path / "signed.crt", tmp_path / "signed.key"
    crt.write_text(_pem("CERTIFICATE", _SIGNED_CRT))
    key.write_text(_pem("PRIVATE KEY", _SIGNED_KEY))
    return str(crt), str(key)


def config(tmp_path, certs, **kw):
    base = dict(worker_id=WID, host="127.0.0.1", port=0, cert_file=certs["worker"][0],
                key_file=certs["worker"][1], coordinator_cert=certs["coordinator"][0],
                coordinator_pin=COORD_PIN, store_root=str(tmp_path / "worker-store"),
                workspace_root=str(tmp_path / "worker-ws"), mechanism="none", allow_unsandboxed=True,
                handshake_timeout_s=5.0, request_timeout_s=5.0)
    base.update(kw)
    return S.WorkerConfig(**base)


@pytest.fixture
def listener(tmp_path, certs):
    srv = S.WorkerServer(config(tmp_path, certs)).start()
    yield srv
    srv.close(wait_job_s=30)


def make_service(tmp_path, *, clock=None, max_wall_s=1800, max_blob_bytes=64 * 1024 ** 3):
    store = LocalArtifactStore(tmp_path / "svc-store")
    slot = LeaseSlot(clock) if clock is not None else LeaseSlot()
    rt = LocalWorkerRuntime(store, mechanism="none", allow_unsandboxed=True, lease=slot,
                            workspace_root=tmp_path / "svc-ws")
    return S.WorkerService(worker_id=WID, store=store, runtime=rt, slot=slot, max_wall_s=max_wall_s,
                           max_blob_bytes=max_blob_bytes,
                           probe=lambda: S.local_probe(WID, "none", sandbox_ok=False))


def call(svc, msg, body=b""):
    status, out = svc.handle(P.frame(P.encode(msg), body))
    assert status == 200
    return P.unframe(out)


def spec_bytes(tree, argv, *, limits=None, env=None, workload="command"):
    if workload != "command":
        return encode_job_spec(JobSpec(workload="embed", model_ref="provider:x", inputs=(tree,), params={},
                                       requires={}, limits={}, determinism="nondeterministic"))
    return encode_job_spec(JobSpec(workload="command", model_ref=None, inputs=(tree,),
                                   params={"argv": argv, "env": env or {}}, requires={},
                                   limits={"wall_s": 60} if limits is None else limits,
                                   determinism="nondeterministic"))


def tree_in(store, tmp_path, name="input"):
    src = tmp_path / name
    src.mkdir(exist_ok=True)
    (src / "in.txt").write_bytes(b"invented input\n")
    return store.put_tree(src)


def job(store, tmp_path, argv, **kw):
    tree = tree_in(store, tmp_path)
    return store.put(spec_bytes(tree, argv, **kw))


def offer(job_id=JOB_A, epoch=1, nonce=NONCE, spec=None, worker_id=WID, ttl_ms=90_000):
    return P.OfferRequest(job_id=job_id, task_id=TASK, worker_id=worker_id, epoch=epoch, lease_nonce=nonce,
                          attempt_no=1, ttl_ms=ttl_ms, job_spec_hash=spec)


def wait_finished(svc, job_id=JOB_A, epoch=1, nonce=NONCE, timeout=30):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        r, _ = call(svc, P.PollRequest(job_id=job_id, epoch=epoch, lease_nonce=nonce))
        if r.status != "running":
            return r
        time.sleep(0.05)
    raise AssertionError("job did not finish")


PRINT = ["{python}", "-c", "print(open('in.txt').read().strip().upper())"]
SLEEP = ["{python}", "-c", "import time; time.sleep(30)"]


# ================================================================ DONE 1: the network rule

def test_the_worker_listener_allowance_is_one_file_and_narrow():
    assert set(WORKER_LISTENER) == {"worker/server.py"} and set(LOOPBACK_ONLY) == {"modelhost.py"}
    hits = banned_imports(ast.parse((SRC / "worker" / "server.py").read_text(encoding="utf-8")))
    assert set(hits) == WORKER_LISTENER["worker/server.py"] == {"http.server", "ssl"}


def _imported_modules(path: Path, root: Path) -> set[str]:
    """Absolute module names `path` imports; `root` is the `hera` package directory."""
    package = ["hera", *path.relative_to(root).parent.parts]
    out = set()
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            base = package[:len(package) - node.level + 1] if node.level else []
            mod = ".".join(base + ([node.module] if node.module else []))
            out.add(mod)
            out |= {f"{mod}.{a.name}" for a in node.names}
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) \
                and node.value.startswith("hera.worker"):
            out.add(node.value)                      # importlib.import_module("hera.worker...")
    return out


def _coordinator_offenders(root: Path) -> dict:
    found = {}
    for p in sorted(root.rglob("*.py")):
        if (root / "worker") in p.parents:
            continue
        bad = sorted(m for m in _imported_modules(p, root) if m == "hera.worker" or m.startswith("hera.worker."))
        if bad:
            found[str(p.relative_to(root))] = bad
    return found


def test_no_coordinator_module_imports_hera_worker():
    """README rule 3: the listener runs only in the worker process."""
    assert _coordinator_offenders(SRC) == {}


@pytest.mark.parametrize("code", ["import hera.worker.server", "from hera.worker import server",
                                  "from hera import worker", "from .worker.server import WorkerServer",
                                  "from ..worker import runtime", "import importlib\nimportlib.import_module('hera.worker.server')"])
def test_the_coordinator_import_check_catches_a_planted_import(tmp_path, code):
    root = tmp_path / "hera"
    (root / "agent").mkdir(parents=True)
    (root / "worker").mkdir()
    (root / "worker" / "server.py").write_text("import ssl\n")
    target = root / "agent" / "x.py" if code.startswith("from ..") else root / "x.py"
    target.write_text(code + "\n")
    assert list(_coordinator_offenders(root)) == [str(target.relative_to(root))]


def test_importing_the_listener_loads_no_coordinator_client():
    code = ("import sys, hera.worker.server; "
            "print(' '.join(sorted(m for m in sys.modules if m.startswith('hera'))))")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60,
                         check=True).stdout.split()
    assert "hera.privacy.gateway" not in out and not any(m.startswith("hera.agent") for m in out)
    assert "urllib.request" not in subprocess.run(
        [sys.executable, "-c", "import sys, hera.worker.server; print(' '.join(sys.modules))"],
        capture_output=True, text=True, timeout=60, check=True).stdout.split()


# ================================================================ configuration

def test_config_refuses_names_bad_pins_and_mismatched_certificates(tmp_path, certs):
    with pytest.raises(ValueError, match="address literal"):
        config(tmp_path, certs, host="pc-1.lan.invented")
    with pytest.raises(ValueError, match="IPv4"):
        config(tmp_path, certs, host="::1")
    with pytest.raises(ValueError, match="coordinator_pin"):
        config(tmp_path, certs, coordinator_pin="AB" * 32)
    for kw in (dict(max_wall_s=0), dict(max_wall_s=True), dict(port=70000), dict(path="v1"),
               dict(worker_id="PC_1"), dict(handshake_timeout_s=0)):
        with pytest.raises(ValueError):
            config(tmp_path, certs, **kw)
    with pytest.raises(ValueError, match="does not match"):           # the file is not the pinned one
        S.WorkerServer(config(tmp_path, certs, coordinator_cert=certs["other"][0]))
    both = tmp_path / "both.crt"
    both.write_text(Path(certs["coordinator"][0]).read_text() + Path(certs["other"][0]).read_text())
    with pytest.raises(ValueError, match="exactly one"):
        S.WorkerServer(config(tmp_path, certs, coordinator_cert=str(both)))


def test_a_worker_without_a_sandbox_refuses_to_start(tmp_path, certs):
    with pytest.raises(ValueError, match="refuses to start"):
        S.WorkerServer(config(tmp_path, certs, allow_unsandboxed=False))
    cfg = tmp_path / "w.json"
    cfg.write_text(json.dumps({**{f: getattr(config(tmp_path, certs), f) for f in
                                  ("worker_id", "host", "port", "cert_file", "key_file", "coordinator_cert",
                                   "coordinator_pin", "store_root", "workspace_root")},
                               "mechanism": "none"}))
    assert S.main(["--config", str(cfg)]) == 2


def test_server_tls_context_is_tls13_with_a_required_client_certificate(tmp_path, certs):
    ctx = S.server_tls_context(config(tmp_path, certs))
    assert ctx.minimum_version == ssl.TLSVersion.TLSv1_3 and ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.num_tickets == 0


# ================================================================ DONE 2: authentication before any handler

def tls_connect(port, cert=None, timeout=5.0):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
    if cert is not None:
        ctx.load_cert_chain(*cert)
    raw = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    try:
        return ctx.wrap_socket(raw, server_hostname="pc-1.lan.invented")
    except BaseException:
        raw.close()
        raise


def http_bytes(body, *, path="/v1/dhca", method="POST", headers=None, length=None):
    lines = [f"{method} {path} HTTP/1.1", "Host: pc-1.lan.invented:8443"]
    if headers is None:
        lines.append(f"Content-Length: {len(body) if length is None else length}")
    else:
        lines += headers
    return ("\r\n".join(lines) + "\r\n\r\n").encode() + body


def read_response(sock):
    data = b""
    while True:
        try:
            chunk = sock.recv(65536)
        except (ssl.SSLError, ConnectionError, socket.timeout):
            break
        if not chunk:
            break
        data += chunk
    head, _, body = data.partition(b"\r\n\r\n")
    if not head:
        return None, b""
    return int(head.split(b" ")[1]), body


def raw_post(port, raw_request, cert):
    s = tls_connect(port, cert)
    try:
        assert s.getpeercert(binary_form=True) == WORKER_DER
        s.sendall(raw_request)
        return read_response(s)
    finally:
        s.close()


PROBE = P.frame(P.encode(P.ProbeRequest(worker_id=WID)))


@pytest.fixture
def handlers(monkeypatch):
    """Counts request handlers socketserver builds (their `setup` runs first)."""
    made = []
    real = S._Handler.setup

    def setup(self):
        made.append(1)
        return real(self)
    monkeypatch.setattr(S._Handler, "setup", setup)
    return made


def wait_for(pred, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end and not pred():
        time.sleep(0.02)
    return pred()


def test_the_pinned_coordinator_is_served(listener, certs, handlers):
    status, body = raw_post(listener.address[1], http_bytes(PROBE), certs["coordinator"])
    assert status == 200
    reply, _ = P.unframe(body)
    assert isinstance(reply, P.ProbeReply) and reply.worker_id == WID and reply.mode == "jobs"
    assert handlers == [1] and listener.server.rejected == 0 and listener.service.handled == 1


def _attempt(port, cert):
    try:
        s = tls_connect(port, cert)
    except (ssl.SSLError, OSError):
        return None
    try:
        s.sendall(http_bytes(PROBE))
        return read_response(s)[0]
    except (ssl.SSLError, OSError):
        return None
    finally:
        s.close()


@pytest.mark.parametrize("who", ["no certificate", "untrusted certificate", "trusted but not pinned"])
def test_unauthenticated_or_unpinned_peers_are_closed_before_any_handler(listener, certs, signed, handlers, who):
    cert = {"no certificate": None, "untrusted certificate": certs["other"],
            "trusted but not pinned": signed}[who]
    assert _attempt(listener.address[1], cert) is None
    assert wait_for(lambda: listener.server.rejected == 1)
    assert handlers == [] and listener.service.handled == 0
    # the listener keeps serving its coordinator afterwards
    assert raw_post(listener.address[1], http_bytes(PROBE), certs["coordinator"])[0] == 200


def test_the_signed_certificate_really_passes_the_handshake_layer(tmp_path, certs, signed):
    """So the 'trusted but not pinned' case above is stopped by the pin, not by the trust store."""
    ctx = S.server_tls_context(config(tmp_path, certs))
    srv = socket.create_server(("127.0.0.1", 0))
    got = {}

    def serve():
        raw, _ = srv.accept()
        with ctx.wrap_socket(raw, server_side=True) as tls:
            got["der"] = tls.getpeercert(binary_form=True)
            tls.sendall(b"x")
    t = threading.Thread(target=serve, daemon=True)
    t.start()
    s = tls_connect(srv.getsockname()[1], signed)
    s.recv(1)
    s.close()
    t.join(5)
    srv.close()
    assert got["der"] == _der(_SIGNED_CRT) and hashlib.sha256(got["der"]).hexdigest() != COORD_PIN


def test_plain_tcp_is_closed_before_any_handler(listener, handlers):
    with socket.create_connection(("127.0.0.1", listener.address[1]), timeout=5) as s:
        s.sendall(http_bytes(PROBE))
        s.settimeout(5)
        try:
            data = s.recv(65536)
        except OSError:
            data = b""
    assert b"HTTP/" not in data
    assert wait_for(lambda: listener.server.rejected == 1)
    assert handlers == [] and listener.service.handled == 0


# ================================================================ DONE 4: strict codec, oversize dropped

def test_oversize_body_is_dropped_unread(listener, certs):
    s = tls_connect(listener.address[1], certs["coordinator"])
    try:
        s.sendall(http_bytes(b"", length=S.MAX_REQUEST_BYTES + 1))   # headers only: body never sent
        status, body = read_response(s)
    finally:
        s.close()
    assert (status, body) == (413, b"") and listener.service.handled == 0


@pytest.mark.parametrize("raw, expect", [
    (http_bytes(PROBE, path="/elsewhere"), 404),
    (http_bytes(PROBE, method="GET"), 501),
    (http_bytes(PROBE, method="PUT"), 501),
    (http_bytes(b"", headers=[]), 411),
    (http_bytes(PROBE, headers=["Content-Length: 5", "Content-Length: 5"]), 411),
    (http_bytes(PROBE, headers=["Content-Length: -1"]), 411),
    (http_bytes(PROBE, headers=["Transfer-Encoding: chunked"]), 400),
])
def test_http_framing_is_strict(listener, certs, raw, expect):
    status, body = raw_post(listener.address[1], raw, certs["coordinator"])
    assert (status, body) == (expect, b"") and listener.service.handled == 0


GOOD = P.encode(P.PollRequest(job_id=JOB_A, epoch=1, lease_nonce=NONCE))
BAD_BODIES = [
    b"",
    b"not json\n",
    GOOD,                                                          # no frame separator
    GOOD + b"\nbody on a message without one",
    GOOD.replace(b'"epoch":1', b'"epoch":1.0') + b"\n",            # float
    GOOD.replace(b",", b", ", 1) + b"\n",                          # non-canonical spacing
    GOOD.replace(b'"kind":"poll"', b'"kind":"poll","kind":"poll"') + b"\n",   # duplicate key
    GOOD.replace(b'"v":1', b'"v":2') + b"\n",                      # protocol version
    GOOD.replace(b'"kind":"poll"', b'"extra":1,"kind":"poll"') + b"\n",       # unknown field
    P.encode(P.PollReply(job_id=JOB_A, epoch=1, status="running", reason="none")) + b"\n",  # a reply kind
    b'{"kind":"shell","v":1}\n',
    b"x" * (P.REPLY_CAP_BYTES + 2),
    P.encode(P.BlobPutRequest(hash="ab" * 32, offset=0, length=4, slice_sha256="cd" * 32)) + b"\nabcd",
]


@pytest.mark.parametrize("body", BAD_BODIES)
def test_every_request_goes_through_the_strict_codec(tmp_path, body):
    svc = make_service(tmp_path)
    assert svc.handle(body) == (400, b"")
    assert svc.slot.lease.state is WState.IDLE and svc.slot.lease.seen == ()


def test_a_refused_body_over_mtls_gets_400_and_an_empty_body(listener, certs):
    for body in (BAD_BODIES[1], b"y" * S.MAX_REQUEST_BYTES):
        assert raw_post(listener.address[1], http_bytes(body), certs["coordinator"]) == (400, b"")
    assert listener.service.handled == 2


# ================================================================ DONE 3: one lease at a time; job flow

def test_a_job_runs_and_reports_its_output_record(tmp_path):
    svc = make_service(tmp_path)
    spec = job(svc.store, tmp_path, PRINT)
    r, _ = call(svc, offer(spec=spec))
    assert (r.status, r.reason) == ("accepted", "none")
    assert wait_finished(svc).status == "done"
    res, _ = call(svc, P.ResultRequest(job_id=JOB_A, epoch=1, lease_nonce=NONCE))
    assert res.status == "ok" and res.exit_code == 0 and res.output_manifest_hash
    record = json.loads(svc.store.get(res.outputs[0].hash))
    assert set(record) == {"exit", "stderr", "stdout", "timed_out", "tree", "truncated"}
    assert record["tree"] == res.output_manifest_hash and record["exit"] == 0
    assert svc.store.get(record["stdout"]) == b"INVENTED INPUT\n"
    assert [e.hash for e in res.outputs] == list(dict.fromkeys(
        [res.outputs[0].hash, record["stdout"], record["stderr"]]))
    assert all(e.size == len(svc.store.get(e.hash)) for e in res.outputs)
    got, data = call(svc, P.BlobGetRequest(hash=record["stdout"], offset=0, length=SLICE))
    assert got.status == "ok" and data == b"INVENTED INPUT\n"
    rel, _ = call(svc, P.ReleaseRequest(job_id=JOB_A, epoch=1, lease_nonce=NONCE, reason="accepted"))
    assert rel.released
    assert call(svc, P.PollRequest(job_id=JOB_A, epoch=1, lease_nonce=NONCE))[0].status == "unknown_job"


def test_one_lease_at_a_time(tmp_path):
    svc = make_service(tmp_path)
    spec = job(svc.store, tmp_path, PRINT)
    assert call(svc, offer(spec=spec))[0].status == "accepted"
    assert call(svc, offer(job_id=JOB_B, nonce=NONCE2, spec=spec))[0].status == "busy"
    assert wait_finished(svc).status == "done"
    svc.wait_idle(30)
    # done but not yet released: the slot still holds job A
    assert call(svc, offer(job_id=JOB_B, nonce=NONCE2, spec=spec))[0].status == "busy"
    call(svc, P.ReleaseRequest(job_id=JOB_A, epoch=1, lease_nonce=NONCE, reason="accepted"))
    assert call(svc, offer(job_id=JOB_B, nonce=NONCE2, spec=spec))[0].status == "accepted"
    assert wait_finished(svc, job_id=JOB_B, nonce=NONCE2).status == "done"


def test_a_duplicate_offer_is_idempotent_and_a_stale_one_refused(tmp_path):
    svc = make_service(tmp_path)
    spec = job(svc.store, tmp_path, ["{python}", "-c", "import time; time.sleep(1)"])
    started = []
    with sandbox.before_each_job(lambda: started.append(1)):
        assert call(svc, offer(epoch=2, spec=spec))[0].status == "accepted"
        assert call(svc, offer(epoch=2, spec=spec))[0].status == "accepted"     # coordinator unsure
        r, _ = call(svc, offer(epoch=1, spec=spec))
        assert (r.status, r.reason) in (("busy", "none"), ("refused", "stale_epoch"))
        svc.wait_idle(30)
    assert started == [1]
    call(svc, P.ReleaseRequest(job_id=JOB_A, epoch=2, lease_nonce=NONCE, reason="accepted"))
    r, _ = call(svc, offer(epoch=1, spec=spec))                                 # lower than seen
    assert (r.status, r.reason) == ("refused", "stale_epoch")


@pytest.mark.parametrize("case", ["absent spec", "not a command", "environment", "wrong worker"])
def test_offers_the_worker_cannot_honour_are_refused_before_any_job(tmp_path, case):
    svc = make_service(tmp_path)
    tree = tree_in(svc.store, tmp_path)
    spec = {"absent spec": "ef" * 32,
            "not a command": svc.store.put(spec_bytes(tree, None, workload="embed")),
            "environment": svc.store.put(spec_bytes(tree, PRINT, env={"A": "1"})),
            "wrong worker": svc.store.put(spec_bytes(tree, PRINT))}[case]
    r, _ = call(svc, offer(spec=spec, worker_id="pc-2" if case == "wrong worker" else WID))
    assert (r.status, r.reason) == ("refused", "unsupported")
    assert not svc.job_running() and svc.slot.lease.state is WState.IDLE


# ================================================================ DONE 7: no overlap; wall_s capped

def test_no_new_job_starts_until_a_fenced_run_has_returned(tmp_path):
    clock = Clock()
    svc = make_service(tmp_path, clock=clock)
    slow = job(svc.store, tmp_path, ["{python}", "-c", "import time; time.sleep(2)"], limits={"wall_s": 30})
    quick = svc.store.put(spec_bytes(tree_in(svc.store, tmp_path), PRINT))
    started = []
    with sandbox.before_each_job(lambda: started.append(1)):
        assert call(svc, offer(spec=slow, ttl_ms=1000))[0].status == "accepted"
        assert wait_for(lambda: started == [1])
        clock.t += 5000                                   # no poll within ttl: the worker self-fences
        assert call(svc, P.PollRequest(job_id=JOB_A, epoch=1, lease_nonce=NONCE))[0].status == "fenced"
        assert svc.slot.lease.state is WState.FENCED and svc.job_running()
        for i in range(3):                                # fenced, but the run has not returned
            r, _ = call(svc, offer(job_id=JOB_B, nonce=NONCE2, epoch=1 + i, spec=quick))
            assert r.status == "busy"
        assert started == [1]
        assert svc.wait_idle(30)
        assert call(svc, offer(job_id=JOB_B, nonce=NONCE2, epoch=9, spec=quick))[0].status == "accepted"
        assert wait_finished(svc, job_id=JOB_B, epoch=9, nonce=NONCE2).status == "done"
    assert started == [1, 1]
    res, _ = call(svc, P.ResultRequest(job_id=JOB_A, epoch=1, lease_nonce=NONCE))
    assert res.status in ("fenced", "unknown_job") and res.outputs == ()


def test_no_new_job_starts_until_a_released_run_has_returned(tmp_path):
    svc = make_service(tmp_path)
    slow = job(svc.store, tmp_path, ["{python}", "-c", "import time; time.sleep(2)"], limits={"wall_s": 30})
    started = []
    with sandbox.before_each_job(lambda: started.append(1)):
        assert call(svc, offer(spec=slow))[0].status == "accepted"
        assert wait_for(lambda: started == [1])
        assert call(svc, P.ReleaseRequest(job_id=JOB_A, epoch=1, lease_nonce=NONCE, reason="expired"))[0].released
        assert svc.slot.lease.state is WState.IDLE and svc.job_running()
        assert call(svc, offer(job_id=JOB_B, nonce=NONCE2, spec=slow))[0].status == "busy"
        # even the same lease offered again cannot start a second copy beside the first
        assert call(svc, offer(spec=slow))[0].status == "busy"
        assert started == [1]
        svc.wait_idle(30)
        assert call(svc, offer(job_id=JOB_B, nonce=NONCE2, spec=slow))[0].status == "accepted"
        svc.wait_idle(30)
    assert started == [1, 1]


def test_a_fenced_job_runs_at_most_its_wall_s(tmp_path):
    clock = Clock()
    svc = make_service(tmp_path, clock=clock, max_wall_s=1)
    spec = job(svc.store, tmp_path, SLEEP, limits={"wall_s": 1})
    t0 = time.monotonic()
    assert call(svc, offer(spec=spec, ttl_ms=1000))[0].status == "accepted"
    clock.t += 5000
    assert call(svc, P.PollRequest(job_id=JOB_A, epoch=1, lease_nonce=NONCE))[0].status == "fenced"
    assert svc.wait_idle(20) and time.monotonic() - t0 < 15          # stopped by wall_s, not by sleep(30)


@pytest.mark.parametrize("limits, expect", [({"wall_s": 61}, None), ({"wall_s": 60}, 60), ({}, 60),
                                            ({"cpu_s": 5}, 60)])
def test_wall_s_is_capped_at_offer_acceptance(tmp_path, monkeypatch, limits, expect):
    svc = make_service(tmp_path, max_wall_s=60)
    seen = []
    real = svc.runtime.run

    def spy(argv, *, cwd_artifact, limits):
        seen.append(dict(limits))
        return real(argv, cwd_artifact=cwd_artifact, limits=limits)
    monkeypatch.setattr(svc.runtime, "run", spy)
    spec = job(svc.store, tmp_path, PRINT, limits=limits)
    r, _ = call(svc, offer(spec=spec))
    if expect is None:
        assert (r.status, r.reason) == ("refused", "unsupported") and not svc.job_running()
        assert seen == [] and svc.slot.lease.state is WState.IDLE
    else:
        assert r.status == "accepted"
        svc.wait_idle(30)
        assert seen[0]["wall_s"] == expect and {k: v for k, v in seen[0].items() if k != "wall_s"} == \
            {k: v for k, v in limits.items() if k != "wall_s"}


def test_an_absent_wall_s_defaults_to_the_sandbox_default_under_a_large_cap(tmp_path, monkeypatch):
    svc = make_service(tmp_path, max_wall_s=1800)
    seen = []
    monkeypatch.setattr(svc.runtime, "run", lambda argv, *, cwd_artifact, limits: seen.append(limits) or
                        {"status": "failed", "reason": "internal"})
    call(svc, offer(spec=job(svc.store, tmp_path, PRINT, limits={})))
    svc.wait_idle(10)
    assert seen[0]["wall_s"] == S.DEFAULT_WALL_S == sandbox.Limits().wall_s


def test_a_failed_run_is_reported_with_a_protocol_reason(tmp_path):
    svc = make_service(tmp_path)
    spec = job(svc.store, tmp_path, SLEEP, limits={"wall_s": 1})
    call(svc, offer(spec=spec))
    r = wait_finished(svc)
    assert (r.status, r.reason) == ("failed", "timeout")
    res, _ = call(svc, P.ResultRequest(job_id=JOB_A, epoch=1, lease_nonce=NONCE))
    assert res.status == "not_done" and res.outputs == ()


# ================================================================ blobs

def put(svc, h, offset, data):
    return call(svc, P.BlobPutRequest(hash=h, offset=offset, length=len(data),
                                      slice_sha256=hashlib.sha256(data).hexdigest()), data)[0]


def test_blob_upload_in_slices_is_adopted_and_served(tmp_path):
    svc = make_service(tmp_path)
    blob = os.urandom(2 * SLICE + 123)
    h = hashlib.sha256(blob).hexdigest()
    assert call(svc, P.BlobHasRequest(hash=h))[0] == P.BlobHasReply(hash=h, present=False, size=0, committed=0)
    assert put(svc, h, 0, blob[:SLICE]) == P.BlobPutReply(hash=h, status="ok", committed=SLICE)
    assert put(svc, h, 0, blob[:SLICE]) == P.BlobPutReply(hash=h, status="bad_offset", committed=SLICE)
    assert put(svc, h, 2 * SLICE, blob[2 * SLICE:]).status == "bad_offset"
    assert call(svc, P.BlobHasRequest(hash=h))[0].committed == SLICE
    assert put(svc, h, SLICE, blob[SLICE:2 * SLICE]).committed == 2 * SLICE
    assert put(svc, h, 2 * SLICE, b"a short slice that is not the end").status == "bad_slice"
    assert call(svc, P.BlobHasRequest(hash=h))[0].committed == 2 * SLICE      # nothing was written
    assert put(svc, h, 2 * SLICE, blob[2 * SLICE:]) == P.BlobPutReply(hash=h, status="ok", committed=0)
    assert call(svc, P.BlobHasRequest(hash=h))[0] == P.BlobHasReply(hash=h, present=True, size=len(blob),
                                                                    committed=0)
    assert svc.store.get(h) == blob and not (svc.store.tmp_dir / f"{h}.part").exists()
    assert put(svc, h, 0, blob[:SLICE]).status == "ok"                         # already present
    got = b""
    for off in range(0, len(blob), SLICE):
        r, data = call(svc, P.BlobGetRequest(hash=h, offset=off, length=SLICE))
        assert r.status == "ok" and r.length == len(data)
        got += data
    assert got == blob
    assert call(svc, P.BlobGetRequest(hash=h, offset=3 * SLICE, length=1))[0].status == "bad_offset"
    assert call(svc, P.BlobGetRequest(hash="ef" * 32, offset=0, length=1))[0].status == "absent"


def test_an_exact_multiple_of_the_slice_size_is_adopted_on_its_last_full_slice(tmp_path):
    svc = make_service(tmp_path)
    blob = os.urandom(SLICE)
    h = hashlib.sha256(blob).hexdigest()
    assert put(svc, h, 0, blob) == P.BlobPutReply(hash=h, status="ok", committed=0)
    assert svc.store.get(h) == blob


def test_a_torn_part_is_truncated_to_whole_slices_on_restart(tmp_path):
    svc = make_service(tmp_path)
    blob = os.urandom(SLICE + 50)
    h = hashlib.sha256(blob).hexdigest()
    (svc.store.tmp_dir / f"{h}.part").write_bytes(blob[:SLICE] + blob[SLICE:SLICE + 10])
    svc2 = make_service(tmp_path)                                               # restart
    assert (svc2.store.tmp_dir / f"{h}.part").stat().st_size == SLICE
    assert call(svc2, P.BlobHasRequest(hash=h))[0].committed == SLICE
    assert put(svc2, h, SLICE, blob[SLICE:]) == P.BlobPutReply(hash=h, status="ok", committed=0)
    assert svc2.store.get(h) == blob


def test_blob_size_cap(tmp_path):
    svc = make_service(tmp_path, max_blob_bytes=SLICE)
    blob = os.urandom(SLICE + 1)
    h = hashlib.sha256(blob).hexdigest()
    assert put(svc, h, 0, blob[:SLICE]).status == "ok"
    assert put(svc, h, SLICE, blob[SLICE:]).status == "refused"


# ================================================================ DONE 5: two processes over loopback mTLS

def start_worker_process(tmp_path, certs):
    cfg = config(tmp_path, certs)
    path = tmp_path / "worker.json"
    path.write_text(json.dumps({f: getattr(cfg, f) for f in
                                ("worker_id", "host", "port", "cert_file", "key_file", "coordinator_cert",
                                 "coordinator_pin", "store_root", "workspace_root", "mechanism",
                                 "allow_unsandboxed", "handshake_timeout_s", "request_timeout_s")}))
    env = dict(os.environ, HERA_HOME=str(tmp_path / "worker-home"))
    proc = subprocess.Popen([sys.executable, "-m", "hera.worker.server", "--config", str(path)],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
    line = proc.stdout.readline()
    if not line.startswith("listening 127.0.0.1:"):
        proc.kill()
        raise AssertionError("worker did not start: " + line + proc.stderr.read())
    return proc, int(line.rsplit(":", 1)[1])


class Coordinator:
    """The coordinator's side: every request is a labelled `Gateway.send` (section 5)."""

    def __init__(self, conn, certs, port):
        self.labels = LabelStore(conn)
        self.policy = Policy(repos={"pub": (None, RepoClass.PUBLIC)})
        self.seen = []

        def connector(address, port_, host, timeout, context):
            self.seen.append((address, port_, host))
            return G._WorkerConnection("127.0.0.1", port, host, timeout, context)
        self.gw = Gateway(conn, self.labels, GrantStore(conn), {"w": Destination("w", URL, worker=endpoint(certs))},
                          resolver=lambda h, p: [LAN], worker_connector=connector)

    def send(self, msg, body=b"", allowed=frozenset()):
        header = P.encode(msg)
        lab = P.label_control(self.labels, header, allowed_hashes=set(allowed))
        segs = [Segment(lab.artefact_id, header)]
        if body:
            sl = label_bytes(self.labels, self.policy, artefact_id=f"slice:{msg.hash}:{msg.offset}",
                             repo_id="pub", data=body)
            segs.append(Segment(sl.artefact_id, body))
        r = self.gw.send("w", segs, purpose="dhca:" + msg.KIND, envelope=P.envelope)
        assert r.sent and r.status == 200, r
        return P.unframe(r.body)

    def upload(self, data):
        h = hashlib.sha256(data).hexdigest()
        for off in range(0, max(len(data), 1), SLICE):
            chunk = data[off:off + SLICE]
            r, _ = self.send(P.BlobPutRequest(hash=h, offset=off, length=len(chunk),
                                              slice_sha256=hashlib.sha256(chunk).hexdigest()), chunk, {h})
            assert r.status == "ok"
        assert self.send(P.BlobHasRequest(hash=h), allowed={h})[0].present
        return h

    def download(self, h, size):
        out = b""
        while len(out) < size:
            r, data = self.send(P.BlobGetRequest(hash=h, offset=len(out), length=SLICE), allowed={h})
            assert r.status == "ok"
            out += data
        assert hashlib.sha256(out).hexdigest() == h
        return out


def test_two_process_loopback_job_over_mutual_tls(conn, tmp_path, certs, signed):
    proc, port = start_worker_process(tmp_path, certs)
    try:
        co = Coordinator(conn, certs, port)
        probe, _ = co.send(P.ProbeRequest(worker_id=WID))
        assert probe.worker_id == WID and probe.protocol_version == P.PROTOCOL_VERSION
        # inputs: the tree (members, then manifest) and the job spec, all by blob/put
        local = LocalArtifactStore(tmp_path / "coordinator-store")
        src = tmp_path / "input"
        (src / "pkg").mkdir(parents=True)
        (src / "in.txt").write_bytes(b"invented input\n")
        (src / "pkg" / "big.bin").write_bytes(bytes(range(256)) * 5000)          # > 1 MiB: two slices
        tree = local.put_tree(src)
        for e in manifest.load_tree(local, tree):
            co.upload(local.get(e["sha256"]))
        co.upload(local.get(tree))
        argv = ["{python}", "-c", "import os;print(open('in.txt').read().strip().upper(),"
                                  "os.path.getsize('pkg/big.bin'))"]
        spec = co.upload(spec_bytes(tree, argv))
        r, _ = co.send(offer(spec=spec), allowed={spec})
        assert (r.status, r.reason) == ("accepted", "none")
        end = time.monotonic() + 60
        while True:
            p, _ = co.send(P.PollRequest(job_id=JOB_A, epoch=1, lease_nonce=NONCE))
            if p.status != "running" or time.monotonic() > end:
                break
            time.sleep(0.1)
        assert p.status == "done"
        res, _ = co.send(P.ResultRequest(job_id=JOB_A, epoch=1, lease_nonce=NONCE))
        assert res.status == "ok" and res.exit_code == 0
        record = json.loads(co.download(res.outputs[0].hash, res.outputs[0].size))
        size = {e.hash: e.size for e in res.outputs}[record["stdout"]]
        assert co.download(record["stdout"], size) == b"INVENTED INPUT 1280000\n"
        assert co.send(P.ReleaseRequest(job_id=JOB_A, epoch=1, lease_nonce=NONCE, reason="accepted"))[0].released
        # an unpinned peer is turned away; the worker keeps serving its coordinator
        assert _attempt(port, signed) is None
        assert co.send(P.ProbeRequest(worker_id=WID))[0].worker_id == WID
        assert all(s == (LAN, 8443, "pc-1.lan.invented") for s in co.seen)
        rows = [dict(x) for x in conn.execute("SELECT decision FROM transmissions")]
        assert rows and all(x["decision"] == "sent" for x in rows)
        assert translog.verify(conn) == (True, None)
    finally:
        proc.terminate()
        try:
            proc.wait(15)
        finally:
            proc.stdout.close()
            proc.stderr.close()
    assert proc.returncode == 0
