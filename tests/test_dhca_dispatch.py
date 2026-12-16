"""W4.D: the production DHCA dispatch driver (`hera.dhca.dispatch`), `paths.certs_dir()`,
`hera verify --worker NAME` and the `hera init` backfill hook.

Two kinds of worker. Fast tests answer the gateway's `worker_connector` seam with in-process
`WorkerService`s (as tests/test_dhca_transfer.py does) under an injected fake monotonic clock; the
loopback tests start the real worker program as a subprocess on 127.0.0.1 and reach it over mutual TLS
(as tests/test_dhca_conformance.py does). Destinations name invented LAN hosts; certificates, keys,
commands and bytes are invented. Jobs run with mechanism `none` and `allow_unsandboxed=True`; the
worker's capability claim says `bwrap` (a test launcher or probe), because the scheduler admits no
unsandboxed worker."""
from __future__ import annotations

import ast
import dataclasses
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time
import weakref
from contextlib import closing
from pathlib import Path

import pytest

from hera import cli, paths
from hera.artifacts import index, manifest
from hera.artifacts.store import LocalArtifactStore
from hera.dhca import dispatch as D
from hera.dhca import protocol as P
from hera.dhca import scheduler as S
from hera.dhca import transfer as T
from hera.dhca.leases import LeaseConfig
from hera.inference import JobSpec, encode_job_spec
from hera.oracle import checkstore
from hera.oracle.checkstore import freeze
from hera.privacy import gateway as G
from hera.privacy import translog
from hera.privacy.gateway import Destination, Gateway
from hera.privacy.grants import GrantStore
from hera.privacy.labels import LabelStore
from hera.privacy.scanners import BLOCKING, default_scanners
from hera.store import db
from hera.types import CheckStatus, Verdict
from hera.worker import server as WS
from hera.worker.runtime import LeaseSlot, LocalWorkerRuntime

from test_dhca_conformance import _read_line, _stop
from test_dhca_transfer import Bridge
from test_gateway_worker import LAN, URL, WORKER_DER, WORKER_PIN, certs, endpoint  # noqa: F401
from test_network_isolation import banned_imports
from test_worker_server import config
from toyrepo import CONTRACT_CHECKS, CONTRACT_FILES, CT_SEVEN, REQUIREMENTS

posix_only = pytest.mark.skipif(sys.platform not in ("linux", "darwin"),
                                reason="the worker program runs on Linux (WSL2) or macOS only")

URL2 = "https://pc-2.lan.invented:8443/v1/dhca"
TASK = "task-w4d"
NOW = 1000.0
FAST = LeaseConfig(ttl_ms=5_000, poll_interval_ms=1_000, ack_window_ms=2_000, max_lease_total_ms=600_000,
                   max_attempts=3, backoff_ms=100)
HELLO = ["{python}", "-c", "print('hello')"]


# ================================================================ fakes: clock, workers, local runtime

_SERVICES = weakref.WeakSet()             # every in-process worker made by `service()`
REAL_WAIT_CAP_S = 1.0                     # below the worker's own (real-clock) ttl in FAST, so it never fences


class FakeClock:
    """Monotonic milliseconds that only `sleep` moves (plus a short real pause, so worker threads run).

    While an in-process worker's job is running, `sleep(s)` first waits up to `s` real seconds (at most
    `REAL_WAIT_CAP_S`) for it to finish: the fake clock never runs ahead of a job that is still running
    in real time. Without that, 1000 fake ms passed per few real ms, so a job slowed by a loaded machine
    (a cold Python start of seconds) overran `max_lease_total_ms` in fake time and was expired and
    re-offered to a worker still busy with it (BLOCKED); a job thread still exiting when the next job
    was offered was `busy` in the same way."""

    def __init__(self, start=10_000):
        self.t = start
        self.hooks = []

    def __call__(self):
        return self.t

    def sleep(self, seconds):
        for h in self.hooks:
            h()
        wait = min(max(seconds, 0.0), REAL_WAIT_CAP_S)
        for svc in list(_SERVICES):
            if svc.job_running():
                svc.wait_idle(wait)
        self.t += max(1, int(seconds * 1000))
        time.sleep(0.003)


def service(tmp_path, wid, *, clock_ms=None):
    """An in-process worker program (request handler) that claims a sandbox it does not use. The fake
    clock paces itself to its running jobs (`FakeClock.sleep`)."""
    store = LocalArtifactStore(tmp_path / f"{wid}-store")
    slot = LeaseSlot() if clock_ms is None else LeaseSlot(clock_ms)
    rt = LocalWorkerRuntime(store, mechanism="none", allow_unsandboxed=True, lease=slot,
                            workspace_root=tmp_path / f"{wid}-ws")
    def probe():                             # fixed memory, so the ranking is pc-1 before pc-2 (worker_id)
        return dataclasses.replace(WS.local_probe(wid, "bwrap", sandbox_ok=True), total_ram_bytes=16 * 2 ** 30,
                                   free_ram_bytes_at_probe=8 * 2 ** 30)
    svc = WS.WorkerService(worker_id=wid, store=store, runtime=rt, slot=slot, max_wall_s=600,
                           max_blob_bytes=2 ** 30, probe=probe)
    _SERVICES.add(svc)
    return svc


class _Dead:
    def set_deadline(self, deadline, monotonic):
        pass

    def connect(self):
        raise ConnectionRefusedError("invented: the worker is gone")

    def close(self):
        pass


class Router:
    """The gateway's worker seam: routes each connection by host to a `Bridge`; a dead host refuses."""

    def __init__(self, bridges):
        self.bridges, self.dead = bridges, set()

    def __call__(self, address, port, host, timeout, context):
        if host in self.dead:
            return _Dead()
        return self.bridges[host](address, port, host, timeout, context)


class LocalRT:
    """The coordinator's own runtime for local fallback. It claims `bwrap` (the scheduler admits no
    unsandboxed candidate) and runs unsandboxed, as every test here does."""
    mechanism = "bwrap"

    def __init__(self, store):
        self.inner = LocalWorkerRuntime(store, mechanism="none", allow_unsandboxed=True)
        self.calls = 0

    def run(self, argv, *, cwd_artifact, limits):
        self.calls += 1
        return self.inner.run(argv, cwd_artifact=cwd_artifact, limits=limits)


def add_worker(conn, wid, url, labels='["public"]'):
    conn.execute("INSERT INTO workers(worker_id, name, endpoint_url, cert_fingerprint, allowed_labels_json, "
                 "enabled, added_by, added_at) VALUES (?, ?, ?, ?, ?, 1, 'human:owner', 1.0)",
                 (wid, wid, url, WORKER_PIN, labels))


class Coord:
    """The coordinator: store, gateway (worker destinations pc-1 and pc-2), helpers to publish a job."""

    def __init__(self, conn, certs, tmp_path, connector, *, workers=("pc-1",)):
        self.conn, self.tmp = conn, tmp_path
        self.store = LocalArtifactStore(tmp_path / "coordinator-store")
        urls = {"pc-1": URL, "pc-2": URL2}
        self.gw = Gateway(conn, LabelStore(conn), GrantStore(conn),
                          {w: Destination(w, urls[w], worker=endpoint(certs)) for w in workers},
                          scanners=default_scanners(), blocking=BLOCKING, resolver=lambda h, p: [LAN],
                          worker_connector=connector, clock=lambda: NOW)
        for w in workers:
            if conn.execute("SELECT 1 FROM workers WHERE worker_id=?", (w,)).fetchone() is None:
                add_worker(conn, w, urls[w])

    def publish(self, data, kind="dataset"):
        h = self.store.put(data)
        index.record(self.conn, self.store, h, kind=kind, label="public", origin="local:cli")
        T.scan_artifact(self.conn, self.store, h, scanners=self.gw.scanners, blocking=self.gw.blocking,
                        clock=lambda: NOW - 1)
        return h

    def job(self, argv=HELLO, files=None, job_id=None):
        src = self.tmp / f"src-{len(list(self.tmp.glob('src-*')))}"
        src.mkdir()
        for rel, text in (files or {"a.txt": "invented input\n"}).items():
            (src / rel).write_text(text)
        tree = self.store.put_tree(src)
        members = [e["sha256"] for e in manifest.load_tree(self.store, tree)]
        for h in dict.fromkeys(members):
            index.record(self.conn, self.store, h, kind="dataset", label="public", origin="local:cli")
            T.scan_artifact(self.conn, self.store, h, scanners=self.gw.scanners, blocking=self.gw.blocking,
                            clock=lambda: NOW - 1)
        self.publish(self.store.get(tree), kind="manifest")
        spec = encode_job_spec(JobSpec(workload="command", model_ref=None, inputs=(tree,),
                                       params={"argv": list(argv), "env": {}}, requires={},
                                       limits={"wall_s": 30}, determinism="nondeterministic"))
        spec_h = self.publish(spec, kind="config")
        return D.Job(job_id or D.new_job_id(), TASK, spec_h, (*dict.fromkeys(members), tree))

    def dispatcher(self, clock, **kw):
        kw.setdefault("lease_config", FAST)
        kw.setdefault("staging_dir", self.tmp / "staging")
        return D.Dispatcher(self.conn, self.gw, self.store, clock_ms=clock, sleep=clock.sleep,
                            wall=lambda: NOW, **kw)


@pytest.fixture
def one(conn, certs, tmp_path):
    """One in-process worker, pc-1."""
    svc = service(tmp_path, "pc-1")
    bridge = Bridge(svc)
    router = Router({"pc-1.lan.invented": bridge})
    c = Coord(conn, certs, tmp_path, router)
    yield c, svc, bridge, router
    svc.wait_idle(30)


def kinds(conn, task=TASK):
    return [r[0] for r in conn.execute("SELECT kind FROM task_events WHERE task_id=? ORDER BY seq", (task,))]


def lease_row(conn, job_id):
    return tuple(conn.execute("SELECT state, epoch, worker_id, attempt_no FROM job_leases WHERE job_id=?",
                              (job_id,)).fetchone())


def results(conn):
    return [tuple(r) for r in conn.execute("SELECT job_id, epoch, output_manifest_hash FROM job_results")]


# ================================================================ DONE 1: the composed path

def test_run_job_composes_the_tier1_path_in_order(one, monkeypatch):
    c, svc, bridge, _ = one
    job = c.job()
    trace = []

    def spy(mod, name):
        real = getattr(mod, name)

        def wrapped(*a, **k):
            if name == "save_lease":
                trace.append(f"save_lease:{a[1].state.value}")
            else:
                trace.append(name)
            return real(*a, **k)
        monkeypatch.setattr(mod, name, wrapped)
    for mod, name in ((S, "build_snapshot"), (S, "assign"), (S, "save_lease"), (T, "upload"), (T, "download"),
                      (T, "record_worker_output"), (S, "accept_result")):
        spy(mod, name)
    real_send = c.gw.send

    def send(dest, segments, *, purpose, **k):
        trace.append(purpose)
        return real_send(dest, segments, purpose=purpose, **k)
    monkeypatch.setattr(c.gw, "send", send)

    out = c.dispatcher(FakeClock()).run_job(job)
    assert out.state == "ACCEPTED" and out.worker_id == "pc-1" and out.epoch == 1
    assert c.store.get(out.record["stdout"]) == b"hello\n" and out.record["exit"] == 0

    def first(x):
        return trace.index(x)
    order = ["build_snapshot", "assign", "save_lease:OFFERED", "upload", "dhca:offer", "dhca:poll", "dhca:result",
             "download", "record_worker_output", "accept_result", "dhca:release"]
    assert [first(x) for x in order] == sorted(first(x) for x in order), trace
    assert first("save_lease:OFFERED") < first("dhca:blob/has") < first("dhca:offer")   # epoch on disk first
    assert lease_row(c.conn, job.job_id) == ("ACCEPTED", 1, "pc-1", 1)
    assert results(c.conn) == [(job.job_id, 1, out.record_hash)]
    assert {"lease_offered", "lease_started"} <= set(kinds(c.conn)) and "result_accepted" in kinds(c.conn)
    row = index.get(c.conn, out.record["stdout"])
    assert row["origin"] == "worker:pc-1" and row["kind"] == "worker-output" and row["label"] == "public"
    assert {r[0] for r in c.conn.execute("SELECT decision FROM transmissions")} == {"sent"}
    assert translog.verify(c.conn) == (True, None)
    assert svc.slot.lease.state.value == "IDLE"                     # released on acceptance


def test_the_offer_carries_the_persisted_epoch_and_nonce_and_the_wire_task_is_a_uuid(one):
    c, _svc, bridge, _ = one
    job = c.job()
    c.dispatcher(FakeClock()).run_job(job)
    offer = next(m for m in bridge.requests if m.KIND == "offer")
    assert (offer.job_id, offer.epoch, offer.worker_id, offer.attempt_no) == (job.job_id, 1, "pc-1", 1)
    assert offer.task_id == D.wire_task_id(TASK) and len(offer.task_id) == 36
    nonce = c.conn.execute("SELECT lease_nonce FROM job_leases WHERE job_id=?", (job.job_id,)).fetchone()[0]
    assert offer.lease_nonce == nonce and offer.job_spec_hash == job.spec_hash
    assert D.wire_task_id(job.job_id) == job.job_id                 # a UUID task id is carried as it is


def test_rerunning_an_accepted_job_returns_its_result_without_sending(one):
    c, _svc, bridge, _ = one
    job = c.job()
    first = c.dispatcher(FakeClock()).run_job(job)
    n = len(bridge.requests)
    again = c.dispatcher(FakeClock(start=5)).run_job(job)
    assert (again.state, again.record_hash, again.record) == ("ACCEPTED", first.record_hash, first.record)
    assert len(bridge.requests) == n and results(c.conn) == [(job.job_id, 1, first.record_hash)]


@pytest.mark.parametrize(("lost", "reachable"), [
    ("request", True), ("reply", True), ("coordinator_crash", True), ("coordinator_crash", False),
])
def test_post_accept_release_loss_preserves_result_and_bounds_worker_occupancy(certs, tmp_path, monkeypatch, lost, reachable):
    """A lost cleanup exchange changes when the worker is reusable, while acceptance is durable."""
    path = tmp_path / "state.sqlite"
    clock, worker_clock = FakeClock(), FakeClock()
    svc = service(tmp_path, "pc-1", clock_ms=worker_clock)
    bridge = Bridge(svc)
    executions = []
    real_run = svc.runtime.run

    def run(argv, **kwargs):
        executions.append(argv[-1])
        return real_run(argv, **kwargs)

    monkeypatch.setattr(svc.runtime, "run", run)
    dropped = []
    expiry_ms = None

    def drop(msg):
        if isinstance(msg, P.ReleaseRequest) and msg.job_id == job_a.job_id:
            assert msg.reason == "accepted"
            with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as peer:
                assert lease_row(peer, job_a.job_id) == ("ACCEPTED", 1, "pc-1", 1)
            dropped.append(msg)
            raise ConnectionResetError("invented post-accept release loss")

    def before(msg):
        nonlocal expiry_ms
        if isinstance(msg, P.ReleaseRequest) and msg.job_id == job_a.job_id:
            expiry_ms = svc.slot.lease.deadline_ms
            if lost == "request":
                drop(msg)

    bridge.before = before
    if lost == "reply":
        bridge.after = drop

    with closing(db.connect(path)) as conn:
        c = Coord(conn, certs, tmp_path, bridge)
        job_a = c.job()
        dispatcher = c.dispatcher(clock)
        if lost == "coordinator_crash":
            original_verified = dispatcher._verified

            def crash_after_acceptance(run, status):
                if status == "accepted":
                    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as peer:
                        assert lease_row(peer, job_a.job_id) == ("ACCEPTED", 1, "pc-1", 1)
                    raise Crash()
                return original_verified(run, status)

            monkeypatch.setattr(dispatcher, "_verified", crash_after_acceptance)
            with pytest.raises(Crash):
                dispatcher.run_job(job_a)
            expiry_ms = svc.slot.lease.deadline_ms
            assert not any(isinstance(msg, P.ReleaseRequest) for msg in bridge.requests)
            original_outcome = None
        else:
            original_outcome = dispatcher.run_job(job_a)
        (accepted_result,) = results(conn)
        assert accepted_result[:2] == (job_a.job_id, 1)
    assert svc.wait_idle(30)

    assert len(dropped) == (0 if lost == "coordinator_crash" else 1)
    assert expiry_ms is not None and expiry_ms > worker_clock()
    if lost == "request":
        assert dropped[0] not in bridge.requests
        assert svc.slot.lease.state.value == "DONE"
    elif lost == "reply":
        assert dropped[0] in bridge.requests
        assert bridge.replies[-1] == P.ReleaseReply(job_id=job_a.job_id, epoch=1, released=True)
        assert svc.slot.lease.state.value == "IDLE"

    replay_attempts = []
    router = Router({"pc-1.lan.invented": bridge})

    def connect(address, port, host, timeout, context):
        replay_attempts.append(timeout)
        return router(address, port, host, timeout, context)

    if not reachable:
        router.dead.add("pc-1.lan.invented")
    bridge.before = bridge.after = None
    request_count = len(bridge.requests)
    with closing(db.connect(path)) as reopened:
        fresh = Coord(reopened, certs, tmp_path, connect)
        dispatch = fresh.dispatcher(clock)
        resumed = dispatch.start(job_a)
        out_a = dispatch.advance(resumed)
        assert dispatch.advance(resumed) == out_a
        assert (out_a.state, out_a.epoch, out_a.record_hash) == ("ACCEPTED", 1, accepted_result[2])
        if original_outcome is not None:
            assert out_a == original_outcome
        assert fresh.store.get(out_a.record["stdout"]) == b"hello\n"
        assert results(reopened) == [(job_a.job_id, 1, out_a.record_hash)]
        assert kinds(reopened).count("result_accepted") == 1
        assert replay_attempts == [1.0] and executions == [HELLO[-1]]
        if reachable:
            (release,) = bridge.requests[request_count:]
            nonce = reopened.execute("SELECT lease_nonce FROM job_leases WHERE job_id=?", (job_a.job_id,)).fetchone()[0]
            assert release == P.ReleaseRequest(job_id=job_a.job_id, epoch=1, lease_nonce=nonce, reason="accepted")
            assert bridge.replies[-1].released is (lost != "reply")
            assert svc.slot.lease.state.value == "IDLE"
            assert dispatch.run_job(job_a) == out_a
            assert replay_attempts == [1.0]
        else:
            assert len(bridge.requests) == request_count
            assert svc.slot.lease.state.value == "DONE"
            router.dead.clear()


        argv_b = ["{python}", "-c", "print('second job')"]
        job_b = dataclasses.replace(fresh.job(argv=argv_b), pin_worker="pc-1")

        def offer_statuses():
            return [r.status for r in bridge.replies if isinstance(r, P.OfferReply) and r.job_id == job_b.job_id]

        if not reachable:
            worker_clock.t = expiry_ms - 1
            assert dispatch.run_job(job_b).state == "BLOCKED"
            assert offer_statuses() == ["busy"] and executions == [HELLO[-1]]
            assert svc.slot.lease.job_id == job_a.job_id
            worker_clock.t = expiry_ms

        out_b = dispatch.run_job(job_b)
        assert out_b.state == "ACCEPTED" and out_b.worker_id == "pc-1"
        assert fresh.store.get(out_b.record["stdout"]) == b"second job\n"
        if not reachable:
            assert offer_statuses() == ["busy", "accepted"] and worker_clock() == expiry_ms
        else:
            assert offer_statuses() == ["accepted"] and worker_clock() < expiry_ms
        assert executions == [HELLO[-1], argv_b[-1]]
        assert sorted(results(reopened)) == sorted([
            (job_a.job_id, 1, out_a.record_hash), (job_b.job_id, out_b.epoch, out_b.record_hash),
        ])
    assert svc.wait_idle(30)


# ================================================================ DONE 2: allowed sets and reported hashes

def test_every_allowed_set_comes_from_allowed_hashes_and_downloads_use_reported(one, monkeypatch):
    c, *_ = one
    job = c.job()
    made, labelled, downloads = [], [], []
    real_allowed, real_label, real_download = T.allowed_hashes, P.label_control, T.download

    def allowed(*a, **k):
        out = real_allowed(*a, **k)
        made.append((out, tuple(k.get("reported", ()))))
        return out

    def label(store, data, *, allowed_hashes):
        labelled.append((P.decode(data).KIND, allowed_hashes))
        return real_label(store, data, allowed_hashes=allowed_hashes)

    def download(*a, **k):
        downloads.append(k["allowed"])
        return real_download(*a, **k)
    monkeypatch.setattr(T, "allowed_hashes", allowed)
    monkeypatch.setattr(P, "label_control", label)
    monkeypatch.setattr(T, "download", download)
    assert c.dispatcher(FakeClock()).run_job(job).state == "ACCEPTED"
    seen = {k for k, _ in labelled}
    assert {"probe", "blob/has", "blob/put", "offer", "poll", "result", "blob/get", "release"} <= seen
    for kind, s in labelled:                                          # identity: no set built anywhere else
        assert any(s is m for m, _ in made), kind
    offer_set = next(s for k, s in labelled if k == "offer")
    assert job.spec_hash in offer_set
    assert downloads and all(any(s is m and rep for m, rep in made) for s in downloads)
    get_sets = [s for k, s in labelled if k == "blob/get"]
    assert get_sets and all(any(s is m and rep for m, rep in made) for s in get_sets)


def test_a_reported_hash_already_here_but_not_indexed_is_a_mismatch_and_never_relabelled(one):
    c, *_ = one
    job = c.job()
    planted = c.store.put(b"hello\n")                                 # e.g. a local object nobody indexed
    out = c.dispatcher(FakeClock(), lease_config=dataclasses.replace(FAST, max_attempts=1)).run_job(job)
    assert out.state == "FAILED"
    assert index.get(c.conn, planted) is None                         # never indexed
    assert LabelStore(c.conn).get(index.label_id(planted)) is None    # never labelled
    assert results(c.conn) == [] and "result_rejected" in kinds(c.conn)
    assert lease_row(c.conn, job.job_id)[0] == "FAILED"


def _rewrite_result(field):
    def rewrite(msg, out):
        if msg.KIND != "result":
            return out
        reply = P.unframe(out)[0]
        if reply.status != "ok":
            return out
        change = {"exit_code": reply.exit_code + 1} if field == "exit" else {"output_manifest_hash": "e" * 64}
        return P.frame(P.encode(dataclasses.replace(reply, **change)))
    return rewrite


@pytest.mark.parametrize("field", ["exit", "tree"])
def test_a_record_whose_exit_or_tree_differs_from_the_reply_is_a_mismatch(one, field):
    c, _svc, bridge, _ = one
    bridge.rewrite = _rewrite_result(field)
    job = c.job()
    out = c.dispatcher(FakeClock(), lease_config=dataclasses.replace(FAST, max_attempts=1)).run_job(job)
    assert out.state == "FAILED" and results(c.conn) == []
    assert "result_rejected" in kinds(c.conn) and "result_accepted" not in kinds(c.conn)


def test_a_mismatch_is_retried_and_an_honest_attempt_is_accepted(one):
    c, _svc, bridge, _ = one
    calls = []

    def once(msg, out):
        if msg.KIND == "result" and not calls:
            calls.append(1)
            return _rewrite_result("exit")(msg, out)
        return out
    bridge.rewrite = once
    job = c.job()
    out = c.dispatcher(FakeClock()).run_job(job)
    assert out.state == "ACCEPTED" and out.epoch == 2 and lease_row(c.conn, job.job_id)[3] == 2
    assert kinds(c.conn).count("result_rejected") == 1


def test_an_identical_output_indexed_from_another_origin_is_reused_not_refused(one):
    """An empty stderr from an earlier local run is the same object: no transfer, label only raised."""
    c, *_ = one
    empty = c.store.put(b"")
    index.record(c.conn, c.store, empty, kind="worker-output", label="public", origin="worker:local")
    T.scan_artifact(c.conn, c.store, empty, scanners=c.gw.scanners, blocking=c.gw.blocking, clock=lambda: NOW)
    out = c.dispatcher(FakeClock()).run_job(c.job())
    assert out.state == "ACCEPTED" and out.record["stderr"] == empty
    assert index.get(c.conn, empty)["origin"] == "worker:local"


@pytest.mark.parametrize("worker_labels", ['["public"]', '["public","proprietary"]'])
def test_a_job_whose_inputs_this_worker_may_not_see_is_blocked_not_sent(conn, certs, tmp_path, worker_labels):
    """A proprietary input: refused by the worker's configured labels (scheduler), or, when those allow
    proprietary, by the gate (no grant names the worker), so it is never in `allowed_hashes`."""
    add_worker(conn, "pc-1", URL, worker_labels)
    svc = service(tmp_path, "pc-1")
    bridge = Bridge(svc)
    c = Coord(conn, certs, tmp_path, Router({"pc-1.lan.invented": bridge}))
    job = c.job()
    index.record(conn, c.store, job.uploads[0], kind="dataset", label="proprietary", origin="local:cli")
    out = c.dispatcher(FakeClock()).run_job(job)
    assert out.state == "BLOCKED" and "privacy" in out.reason
    assert [m.KIND for m in bridge.requests] == ["probe"]          # nothing about the job left
    assert conn.execute("SELECT count(*) FROM job_leases").fetchone()[0] == 0


# ================================================================ DONE 1: worker death, restart

def _kill_after_first_poll(router, bridge, host="pc-1.lan.invented"):
    seen = []

    def before(msg):
        if msg.KIND == "poll":
            seen.append(msg)
            router.dead.add(host)
            raise ConnectionResetError("invented: died during the poll")
    bridge.before = before
    return seen


def test_worker_death_expires_the_lease_and_the_job_falls_back_to_local(one):
    c, _svc, bridge, router = one
    local = LocalRT(c.store)
    _kill_after_first_poll(router, bridge)
    job = c.job()
    out = c.dispatcher(FakeClock(), local_runtime=local).run_job(job)
    assert (out.state, out.worker_id, out.epoch) == ("ACCEPTED", "local", 2)
    assert c.store.get(out.record["stdout"]) == b"hello\n" and local.calls == 1
    assert lease_row(c.conn, job.job_id) == ("ACCEPTED", 2, "local", 2)
    ev = kinds(c.conn)
    assert ev.index("lease_expired") < ev.index("job_requeued") < ev.index("result_accepted")
    assert results(c.conn) == [(job.job_id, 2, out.record_hash)]


def test_worker_death_reoffers_the_job_to_another_worker(conn, certs, tmp_path):
    s1, s2 = service(tmp_path, "pc-1"), service(tmp_path, "pc-2")
    b1, b2 = Bridge(s1), Bridge(s2)
    router = Router({"pc-1.lan.invented": b1, "pc-2.lan.invented": b2})
    c = Coord(conn, certs, tmp_path, router, workers=("pc-1", "pc-2"))
    _kill_after_first_poll(router, b1)
    job = c.job()
    out = c.dispatcher(FakeClock()).run_job(job)
    assert (out.state, out.worker_id, out.epoch) == ("ACCEPTED", "pc-2", 2)
    assert [m.KIND for m in b1.requests].count("offer") == 1 and [m.KIND for m in b2.requests].count("offer") == 1
    s1.wait_idle(30)
    s2.wait_idle(30)


def test_a_busy_worker_moves_the_job_down_the_frozen_list(conn, certs, tmp_path):
    s1, s2 = service(tmp_path, "pc-1"), service(tmp_path, "pc-2")
    b1, b2 = Bridge(s1), Bridge(s2)
    c = Coord(conn, certs, tmp_path, Router({"pc-1.lan.invented": b1, "pc-2.lan.invented": b2}),
              workers=("pc-1", "pc-2"))
    b1.rewrite = lambda msg, out: (P.frame(P.encode(P.OfferReply(job_id=msg.job_id, epoch=msg.epoch, status="busy",
                                                                 reason="none"))) if msg.KIND == "offer" else out)
    job = c.job()
    out = c.dispatcher(FakeClock()).run_job(job)
    assert (out.state, out.worker_id, out.epoch) == ("ACCEPTED", "pc-2", 2) and "lease_declined" in kinds(conn)
    snaps = conn.execute("SELECT count(*) FROM capability_snapshots").fetchone()[0]
    assert snaps == 1                                                # the move used the same frozen snapshot
    s1.wait_idle(30)
    s2.wait_idle(30)


class Crash(Exception):
    pass


def _crash_when(conn_holder, job_id, state):
    def hook():
        row = conn_holder[0].execute("SELECT state FROM job_leases WHERE job_id=?", (job_id,)).fetchone()
        if row is not None and row[0] == state:
            raise Crash()
    return hook


@pytest.mark.parametrize("crash_in", ["RUNNING", "OFFERED"])
def test_coordinator_restart_reloads_the_lease_from_sqlite(certs, tmp_path, crash_in, monkeypatch):
    path = tmp_path / "state.sqlite"
    conn = db.connect(path)
    svc = service(tmp_path, "pc-1")
    bridge = Bridge(svc)
    router = Router({"pc-1.lan.invented": bridge})
    c = Coord(conn, certs, tmp_path, router)
    job = c.job()
    clock = FakeClock()
    holder = [conn]
    if crash_in == "RUNNING":
        clock.hooks.append(_crash_when(holder, job.job_id, "RUNNING"))
    else:                                    # the epoch is on disk, the offer never left
        def boom(*a, **k):
            raise Crash()
        monkeypatch.setattr(T, "upload", boom)
    with pytest.raises(Crash):
        c.dispatcher(clock).run_job(job)
    monkeypatch.undo()
    assert lease_row(conn, job.job_id)[0] == crash_in
    conn.close()

    conn2 = db.connect(path)                                         # a new process: state from SQLite only
    c2 = Coord(conn2, certs, tmp_path, router)
    c2.store = c.store
    out = c2.dispatcher(FakeClock(start=3)).run_job(job)
    assert out.state == "ACCEPTED" and c2.store.get(out.record["stdout"]) == b"hello\n"
    offers = [m for m in bridge.requests if m.KIND == "offer"]
    if crash_in == "RUNNING":                                        # the same lease continued
        assert out.epoch == 1 and len(offers) == 1
    else:                                                            # unknown to the worker: a fresh epoch
        assert out.epoch == 2 and [o.epoch for o in offers] == [2]
    assert results(conn2) == [(job.job_id, out.epoch, out.record_hash)]
    svc.wait_idle(30)
    conn2.close()


def test_every_lease_event_is_stamped_by_the_injected_clock(one, monkeypatch):
    c, *_ = one
    job = c.job()
    given = []

    class Recording(FakeClock):
        def __call__(self):
            given.append(self.t)
            return self.t
    stamps, real = [], D.coordinator_step

    def step(lease, ev, cfg):
        stamps.append(ev.now_ms)
        return real(lease, ev, cfg)
    monkeypatch.setattr(D, "coordinator_step", step)
    clock = Recording(start=777_000)
    assert c.dispatcher(clock).run_job(job).state == "ACCEPTED"
    assert stamps and set(stamps) <= set(given) and min(stamps) >= 777_000


# ================================================================ DONE 4: results are advisory

DISPATCH = Path(D.__file__)


def test_dispatch_writes_no_receipt_or_verdict(one):
    c, *_ = one
    c.dispatcher(FakeClock()).run_job(c.job())
    for table in ("receipts", "verdicts", "attributions"):
        assert c.conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    text = DISPATCH.read_text(encoding="utf-8").lower()
    assert "insert into receipts" not in text and "insert into verdicts" not in text


def test_dispatch_imports_neither_the_oracles_verify_nor_its_verdict():
    tree = ast.parse(DISPATCH.read_text(encoding="utf-8"))
    names = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom):
            names.add("." * n.level + (n.module or ""))
            names.update(f"{'.' * n.level}{n.module or ''}.{a.name}" for a in n.names)
        elif isinstance(n, ast.Import):
            names.update(a.name for a in n.names)
    bad = [x for x in names if any(k in x for k in ("oracle.verify", "oracle.verdict", "oracle import verify",
                                                    ".verdict"))]
    assert bad == []
    assert banned_imports(tree) == []                               # DONE 5: network only via the gateway


# ================================================================ DONE 5: credentials and paths

def test_certs_dir_is_under_hera_home(hera_home):
    assert paths.certs_dir() == paths.hera_home() / "certs"


def _write_creds(root, certs, mode=0o600):
    root.mkdir(parents=True, exist_ok=True)
    (root / "coordinator.crt").write_bytes(Path(certs["coordinator"][0]).read_bytes())
    (root / "coordinator.key").write_bytes(Path(certs["coordinator"][1]).read_bytes())
    os.chmod(root / "coordinator.key", mode)


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")
@pytest.mark.parametrize("mode", [0o644, 0o640, 0o604, 0o660])
def test_a_group_or_world_readable_coordinator_key_is_refused_with_the_fix(hera_home, certs, mode):
    _write_creds(paths.certs_dir(), certs, mode)
    with pytest.raises(D.CredentialError) as e:
        D.coordinator_credentials()
    key = str(paths.certs_dir() / "coordinator.key")
    assert f"chmod 600 {key}" in str(e.value)


def test_a_private_key_and_the_default_location_are_accepted(hera_home, certs):
    _write_creds(paths.certs_dir(), certs)
    assert D.coordinator_credentials() == (str(paths.certs_dir() / "coordinator.crt"),
                                           str(paths.certs_dir() / "coordinator.key"))


def test_missing_credentials_name_the_folder(hera_home):
    with pytest.raises(D.CredentialError) as e:
        D.coordinator_credentials()
    assert str(paths.certs_dir()) in str(e.value)


def test_hera_verify_on_a_worker_refuses_a_readable_key_before_anything_else(hera_home, certs, capsys, monkeypatch):
    conn = db.connect(paths.db_path())
    add_worker(conn, "pc-1", URL)
    conn.close()
    _write_creds(paths.certs_dir(), certs, 0o644)
    called = []
    monkeypatch.setattr("hera.oracle.verify.verify", lambda *a, **k: called.append(1))
    monkeypatch.setattr("hera.workspace.TaskRepo.open", classmethod(lambda cls, t: object()))
    monkeypatch.setattr(checkstore, "load", lambda conn, h: object())
    code = cli.main(["verify", "--task", "toy", "--checkset", "0" * 64, "--commit", "a" * 40, "--worker", "pc-1"])
    err = capsys.readouterr().err
    assert code == 2 and "chmod 600" in err and called == []


# ================================================================ DONE 6: hera init and the W4.5c backfill

def test_init_without_the_backfill_function_skips_it_cleanly(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HERA_HOME", str(tmp_path / "h"))
    monkeypatch.delattr(checkstore, "backfill_never_leaving", raising=False)
    assert not hasattr(checkstore, "backfill_never_leaving")         # the absent path, asserted
    assert cli.main(["init"]) == 0
    assert "initialised" in capsys.readouterr().out and paths.db_path().exists()


def test_init_calls_the_backfill_function_when_it_exists(tmp_path, monkeypatch):
    monkeypatch.setenv("HERA_HOME", str(tmp_path / "h"))
    calls = []
    monkeypatch.setattr(checkstore, "backfill_never_leaving",
                        lambda conn: calls.append(conn.execute("PRAGMA user_version").fetchone()[0]), raising=False)
    assert cli.main(["init"]) == 0
    assert len(calls) == 1 and calls[0] >= 12                        # called once, on the migrated store


# ================================================================ loopback: the real worker program over mTLS

LAUNCHER = '''
import sys
from hera.worker import server as S

real = S.local_probe


def probe(worker_id, mechanism, *, sandbox_ok, **kw):
    # test only: the claim says bwrap, so the scheduler admits it; jobs still run unsandboxed
    return real(worker_id, "bwrap", sandbox_ok=True, **kw)


S.local_probe = probe
sys.exit(S.main(sys.argv[1:]))
'''


@pytest.fixture
def spawn(tmp_path, certs):
    procs = []

    def start(name="w"):
        home = tmp_path / name
        home.mkdir()
        cfg = config(home, certs)
        (home / "worker.json").write_text(json.dumps(
            {f: getattr(cfg, f) for f in ("worker_id", "host", "port", "cert_file", "key_file", "coordinator_cert",
                                          "coordinator_pin", "store_root", "workspace_root", "mechanism",
                                          "allow_unsandboxed", "handshake_timeout_s", "request_timeout_s")}))
        (home / "launcher.py").write_text(LAUNCHER)
        env = dict(os.environ, HERA_HOME=str(home / "home"))
        with open(home / "stderr.txt", "wb") as err:
            proc = subprocess.Popen([sys.executable, str(home / "launcher.py"), "--config", str(home / "worker.json")],
                                    stdout=subprocess.PIPE, stderr=err, text=True, env=env)
        procs.append(proc)
        line = _read_line(proc.stdout, 30)
        if not line or not line.startswith("listening 127.0.0.1:"):
            _stop(proc)
            raise AssertionError(f"worker did not start: {line!r}")
        return proc, int(line.rsplit(":", 1)[1]), home
    try:
        yield start
    finally:
        for p in procs:
            _stop(p)


def loopback(port):
    def connect(address, port_, host, timeout, context):
        return G._WorkerConnection("127.0.0.1", port, host, timeout, context)
    return connect


class RealClock:
    """The real monotonic clock, through the injection point, with a hook run on every wait."""

    def __init__(self):
        self.hooks = []

    def __call__(self):
        return time.monotonic_ns() // 1_000_000

    def sleep(self, seconds):
        for h in self.hooks:
            h()
        time.sleep(min(seconds, 0.2))


LOOP = LeaseConfig(ttl_ms=1_500, poll_interval_ms=200, ack_window_ms=1_500, max_lease_total_ms=120_000,
                   max_attempts=3, backoff_ms=100)
# without an intended failure: a ttl that a slow (loaded) machine cannot miss between polls or a restart
STEADY = LeaseConfig(ttl_ms=20_000, poll_interval_ms=200, ack_window_ms=10_000, max_lease_total_ms=120_000,
                     max_attempts=3, backoff_ms=100)


@posix_only
def test_loopback_worker_runs_a_job_over_pinned_mutual_tls(conn, certs, tmp_path, spawn):
    _proc, port, home = spawn()
    c = Coord(conn, certs, tmp_path, loopback(port))
    job = c.job(argv=["{python}", "-c", "import sys; print('out'); sys.stderr.write('err'); sys.exit(3)"])
    out = c.dispatcher(RealClock(), lease_config=STEADY).run_job(job)
    assert (out.state, out.worker_id, out.epoch) == ("ACCEPTED", "pc-1", 1)
    assert out.record["exit"] == 3 and c.store.get(out.record["stdout"]) == b"out\n"
    assert c.store.get(out.record["stderr"]) == b"err"
    purposes = {r[0] for r in conn.execute("SELECT purpose FROM transmissions")}
    assert {"dhca:probe", "dhca:blob/put", "dhca:offer", "dhca:poll", "dhca:result", "dhca:blob/get",
            "dhca:release"} <= purposes
    assert {r[0] for r in conn.execute("SELECT decision FROM transmissions")} == {"sent"}
    assert translog.verify(conn) == (True, None)


@posix_only
def test_loopback_worker_killed_mid_job_expires_and_the_job_falls_back_to_local(conn, certs, tmp_path, spawn):
    proc, port, _home = spawn()
    c = Coord(conn, certs, tmp_path, loopback(port))
    job = c.job(argv=["{python}", "-c", "import time; time.sleep(4); print('slow')"])
    clock = RealClock()

    def kill_once_running():
        row = conn.execute("SELECT state FROM job_leases WHERE job_id=?", (job.job_id,)).fetchone()
        if row and row[0] == "RUNNING" and proc.poll() is None:
            proc.kill()
            proc.wait(15)
    clock.hooks.append(kill_once_running)
    local = LocalRT(c.store)
    out = c.dispatcher(clock, lease_config=LOOP, local_runtime=local).run_job(job)
    assert (out.state, out.worker_id, out.epoch) == ("ACCEPTED", "local", 2)
    assert c.store.get(out.record["stdout"]) == b"slow\n" and local.calls == 1
    ev = kinds(conn)
    assert "lease_expired" in ev and "job_requeued" in ev


@posix_only
def test_loopback_coordinator_restart_continues_the_same_lease(certs, tmp_path, spawn):
    _proc, port, home = spawn()
    path = tmp_path / "state.sqlite"
    conn = db.connect(path)
    c = Coord(conn, certs, tmp_path, loopback(port))
    job = c.job(argv=["{python}", "-c", "import time; time.sleep(1); print('done')"])
    clock = RealClock()
    clock.hooks.append(_crash_when([conn], job.job_id, "RUNNING"))
    with pytest.raises(Crash):
        c.dispatcher(clock, lease_config=STEADY).run_job(job)
    conn.close()
    conn2 = db.connect(path)
    c2 = Coord(conn2, certs, tmp_path, loopback(port))
    c2.store = c.store
    out = c2.dispatcher(RealClock(), lease_config=STEADY).run_job(job)
    assert (out.state, out.worker_id, out.epoch) == ("ACCEPTED", "pc-1", 1)
    assert c2.store.get(out.record["stdout"]) == b"done\n"
    offers = conn2.execute("SELECT count(*) FROM transmissions WHERE purpose='dhca:offer'").fetchone()[0]
    assert offers == 1                                               # never offered twice
    conn2.close()


# ================================================================ DONE 4: hera verify --worker NAME

@posix_only
def test_hera_verify_on_a_worker_is_advice_then_the_oracle_verifies_here(hera_home, toy, certs, tmp_path, spawn,
                                                                          capsys, monkeypatch):
    _proc, port, whome = spawn()
    conn = db.connect(paths.db_path())
    cs = freeze(conn, task_id="toy", requirements=REQUIREMENTS, checks=tuple(CONTRACT_CHECKS),
                files=dict(CONTRACT_FILES))
    conn.execute("INSERT INTO tasks(id, repo_id, objective, status, created_at, updated_at) "
                 "VALUES ('toy', 'toy-repo', 'invented', 'new', 1, 1)")
    conn.close()
    paths.policy_dir().mkdir(parents=True, exist_ok=True)
    (paths.policy_dir() / "policy.toml").write_text(
        f'[[repo]]\nid = "toy-repo"\nclass = "public"\npath = "{toy.source.as_posix()}"\n')
    _write_creds(paths.certs_dir(), certs)
    assert cli.main(["worker", "add", "pc-1", "--url", URL, "--fingerprint", WORKER_PIN]) == 0
    monkeypatch.setattr(cli, "_WORKER_SEAMS", {"resolver": lambda h, p: [LAN], "worker_connector": loopback(port)})
    import hera.oracle.verify as OV
    real_verify, verify_calls = OV.verify, []

    def spy(*a, **k):
        verify_calls.append(k.get("include_hidden"))
        return real_verify(*a, **k)
    monkeypatch.setattr(OV, "verify", spy)
    capsys.readouterr()
    code = cli.main(["verify", "--task", "toy", "--checkset", cs.hash, "--commit", toy.base, "--allow-unsandboxed",
                     "--worker", "pc-1"])
    out = capsys.readouterr().out
    assert code == 3 and "verdict: FAIL" in out                      # the oracle's verdict, on this computer
    assert verify_calls == [True]                                    # run exactly as `hera verify` runs it
    assert "worker pc-1: visible checks (advice only" in out
    for cid, status in (("chk-c-add", "PASS"), ("chk-c-basic", "FAIL"), ("chk-c-empty", "FAIL")):
        assert f"  {cid}: {status} (pc-1)" in out, out
    assert "chk-c-hidden" not in out.split("verdict:")[0]            # hidden checks are not run there
    assert "the worker and this computer disagree on: nothing" in out
    seven = hashlib.sha256(CT_SEVEN).hexdigest()
    worker_objects = {p.name for p in (whome / "worker-store").rglob("*") if p.is_file()}
    assert seven not in worker_objects                               # the hidden check file never left
    conn = db.connect(paths.db_path())
    assert conn.execute("SELECT count(*) FROM job_results").fetchone()[0] == 3
    assert {r[0] for r in conn.execute("SELECT decision FROM transmissions")} == {"sent"}
    assert conn.execute("SELECT count(*) FROM receipts").fetchone()[0] == 1   # verify's own receipt only
    conn.close()


@posix_only
def test_hera_verify_on_a_worker_skips_a_sensitive_repository_but_still_verifies(hera_home, toy, certs, capsys,
                                                                                  monkeypatch):
    conn = db.connect(paths.db_path())
    cs = freeze(conn, task_id="toy", requirements=REQUIREMENTS, checks=tuple(CONTRACT_CHECKS),
                files=dict(CONTRACT_FILES))
    conn.close()
    _write_creds(paths.certs_dir(), certs)
    assert cli.main(["worker", "add", "pc-1", "--url", URL, "--fingerprint", WORKER_PIN]) == 0
    sent = []
    monkeypatch.setattr(cli, "_WORKER_SEAMS", {"resolver": lambda h, p: [LAN],
                                               "worker_connector": lambda *a: sent.append(a)})
    capsys.readouterr()
    code = cli.main(["verify", "--task", "toy", "--checkset", cs.hash, "--commit", toy.base, "--allow-unsandboxed",
                     "--worker", "pc-1"])
    out = capsys.readouterr().out
    assert code == 3 and "verdict: FAIL" in out and "skipped" in out and sent == []


# ================================================================ W4.D review fixes

HELLO_OUT = hashlib.sha256(b"hello\n").hexdigest()
ONE_TRY = dataclasses.replace(FAST, max_attempts=1)


def _staged(c):
    root = c.tmp / "staging"
    return sorted(p.name for p in root.iterdir()) if root.exists() else []


def test_a_rejected_result_leaves_nothing_behind_so_an_honest_job_with_the_same_stdout_is_accepted(one):
    """Review reproduction 1: the downloads of a rejected result used to stay in the store, unindexed,
    and turned every later result naming them into a mismatch (an honest job went FAILED 3/3)."""
    c, _svc, bridge, _ = one
    bridge.rewrite = _rewrite_result("exit")
    bad = c.dispatcher(FakeClock(), lease_config=ONE_TRY).run_job(c.job())
    assert bad.state == "FAILED" and "result_rejected" in kinds(c.conn)
    assert any(m.KIND == "blob/get" for m in bridge.requests)               # it was downloaded...
    assert not c.store.has(HELLO_OUT) and index.get(c.conn, HELLO_OUT) is None   # ...but never kept
    assert _staged(c) == []
    bridge.rewrite = None
    good = c.dispatcher(FakeClock()).run_job(c.job())
    assert (good.state, good.epoch) == ("ACCEPTED", 1)
    assert good.record["stdout"] == HELLO_OUT and c.store.get(HELLO_OUT) == b"hello\n"
    assert kinds(c.conn).count("result_rejected") == 1 and _staged(c) == []


@pytest.mark.parametrize("crash_at", ["download", "record"])
def test_a_coordinator_restart_after_the_download_still_accepts(certs, tmp_path, monkeypatch, crash_at):
    """Review reproduction 2: a crash after the download (or between copying into the store and indexing)
    used to leave unindexed objects in the store, and the restarted job went FAILED."""
    path = tmp_path / "state.sqlite"
    conn = db.connect(path)
    svc = service(tmp_path, "pc-1")
    bridge = Bridge(svc)
    router = Router({"pc-1.lan.invented": bridge})
    c = Coord(conn, certs, tmp_path, router)
    job = c.job()
    real_download, real_record = T.download, T.record_worker_output

    def download(*a, **k):
        out = real_download(*a, **k)
        raise Crash()

    def record(*a, **k):
        raise Crash()
    if crash_at == "download":
        monkeypatch.setattr(T, "download", download)
    else:
        monkeypatch.setattr(T, "record_worker_output", record)
    with pytest.raises(Crash):
        c.dispatcher(FakeClock()).run_job(job)
    monkeypatch.undo()
    assert T.download is real_download and T.record_worker_output is real_record
    assert lease_row(conn, job.job_id)[0] == "COLLECTING" and _staged(c) == [job.job_id]
    if crash_at == "download":                                     # staged only: the store never saw it
        assert not c.store.has(HELLO_OUT)
    else:                                                          # copied in, never indexed: journalled
        assert c.store.has(HELLO_OUT) and index.get(conn, HELLO_OUT) is None
        assert (tmp_path / "staging" / job.job_id / D.ADOPTING).exists()
    conn.close()

    conn2 = db.connect(path)
    c2 = Coord(conn2, certs, tmp_path, router)
    c2.store = c.store
    d = c2.dispatcher(FakeClock(start=3))
    assert _staged(c2) == [job.job_id]                             # a job being collected keeps its staging
    out = d.run_job(job)
    assert (out.state, out.epoch) == ("ACCEPTED", 1) and c2.store.get(out.record["stdout"]) == b"hello\n"
    assert index.get(conn2, HELLO_OUT)["origin"] == "worker:pc-1"
    assert results(conn2) == [(job.job_id, 1, out.record_hash)] and _staged(c2) == []
    honest = c2.dispatcher(FakeClock(start=5)).run_job(c2.job())   # and a later job is not poisoned
    assert honest.state == "ACCEPTED" and honest.record["stdout"] == HELLO_OUT
    svc.wait_idle(30)
    conn2.close()


def test_a_new_dispatcher_discards_staging_and_rolls_back_a_half_done_adoption(one):
    c, *_ = one
    stale = c.tmp / "staging" / D.new_job_id()                     # no lease: a crash or a rejection left it
    LocalArtifactStore(stale).put(b"invented leftover download\n")
    adopted = c.store.put(b"invented: copied in, never indexed\n")
    _mark(c, stale, adopted)                                       # the copy's owner marker (W4.F)
    indexed = c.publish(b"invented: indexed, so it stays\n")
    (stale / D.ADOPTING).write_text(json.dumps([adopted, indexed]))
    untouched = c.store.put(b"invented: a local object no journal names\n")
    foreign = c.tmp / "staging" / "not-a-job"
    foreign.mkdir()
    c.dispatcher(FakeClock())
    assert not stale.exists() and not c.store.has(adopted)
    assert c.store.has(indexed) and c.store.has(untouched) and foreign.exists()


def _mark(c, staging, h):
    """The owner marker an adoption writes after copying `h` into the store."""
    st = os.lstat(c.store.object_path(h))
    (staging / D.OWNED).mkdir(parents=True, exist_ok=True)
    (staging / D.OWNED / h).write_text(f"{st.st_dev}:{st.st_ino}")


def test_adoption_rollback_never_deletes_an_unrelated_unindexed_object(one):
    """W4.F follow-up (W4.D review): the journal names an object, but this adoption never copied it."""
    c, *_ = one
    stale = c.tmp / "staging" / D.new_job_id()
    LocalArtifactStore(stale)
    unrelated = c.store.put(b"invented: a local object nobody indexed yet\n")       # no owner marker
    replaced = c.store.put(b"invented: copied in, then replaced by another writer\n")
    _mark(c, stale, replaced)
    path = c.store.object_path(replaced)
    other = path.with_name(path.name + ".other")
    other.write_bytes(path.read_bytes())
    os.replace(other, path)                                       # same bytes, another file
    ours = c.store.put(b"invented: the copy this adoption made\n")
    _mark(c, stale, ours)
    (stale / D.ADOPTING).write_text(json.dumps([unrelated, replaced, ours]))
    c.dispatcher(FakeClock())                                     # start-up rolls the adoption back
    assert not stale.exists()
    assert c.store.has(unrelated) and c.store.has(replaced)       # not ours: never deleted
    assert not c.store.has(ours)                                  # ours, unindexed: removed
    assert index.get(c.conn, unrelated) is None and index.get(c.conn, replaced) is None


def test_an_object_that_appears_during_adoption_is_never_relabelled_or_deleted(one, monkeypatch):
    c, *_ = one
    job = c.job()
    real = c.store.put_file
    planted = []

    def put_file(path, *, expected=None):                         # while the record is copied in,
        out = real(path, expected=expected)                       # someone else stores the stdout
        if not planted:
            planted.append(c.store.put(b"hello\n"))
        return out
    monkeypatch.setattr(c.store, "put_file", put_file)
    out = c.dispatcher(FakeClock(), lease_config=ONE_TRY).run_job(job)
    assert planted == [HELLO_OUT] and out.state == "FAILED" and results(c.conn) == []
    assert c.store.has(HELLO_OUT) and index.get(c.conn, HELLO_OUT) is None   # kept, never indexed
    assert LabelStore(c.conn).get(index.label_id(HELLO_OUT)) is None
    assert "result_rejected" in kinds(c.conn) and "worker_outcome" not in kinds(c.conn)   # not the worker's fault
    assert _staged(c) == []


CARD_LIKE_NONCE = "4111111111111111" + "ab" * 24              # a digit run the card scanner reads as a card
CARD_LIKE_JOB = bytes.fromhex("3eb526731810a325dfaac84566cf43f7")  # -> 3eb52673-1810-4325-9faa-...


def test_a_lease_nonce_the_gateway_would_block_is_drawn_again(one):
    """W4.F flake: about 1 random nonce in 550 tripped the card scanner, so every request of that lease
    was refused ("restricted data finding") and a healthy job came back BLOCKED."""
    c, *_ = one
    draws = iter([CARD_LIKE_NONCE, "c" * 64])
    blocked_alone = c.dispatcher(FakeClock(), nonce=lambda: CARD_LIKE_NONCE).run_job(c.job())
    assert blocked_alone.state == "ACCEPTED"   # W4.G: a typed nonce field is scanned as a placeholder (owner-approved edit)
    out = c.dispatcher(FakeClock(), nonce=lambda: next(draws)).run_job(c.job())
    assert out.state == "ACCEPTED"
    assert c.conn.execute("SELECT lease_nonce FROM job_leases WHERE job_id=?", (out.job_id,)).fetchone()[0] == "c" * 64


def test_new_job_id_never_returns_an_id_the_scanners_would_block(monkeypatch):
    assert D._blocked_by(str(D.uuid.UUID(bytes=CARD_LIKE_JOB, version=4)), default_scanners(), BLOCKING)
    draws = iter([CARD_LIKE_JOB, b"\xab" * 16])
    monkeypatch.setattr(D.secrets, "token_bytes", lambda n: next(draws))
    assert D.new_job_id() == str(D.uuid.UUID(bytes=b"\xab" * 16, version=4))


def test_staging_is_under_hera_home_by_default(hera_home, conn, certs, tmp_path):
    assert paths.dhca_staging_dir() == paths.hera_home() / "dhca-staging"
    c = Coord(conn, certs, tmp_path, Router({}))
    assert D.Dispatcher(conn, c.gw, c.store).staging_root == paths.dhca_staging_dir()


def test_a_mismatched_result_releases_the_worker_at_once(one):
    c, svc, bridge, _ = one
    bridge.rewrite = _rewrite_result("exit")
    out = c.dispatcher(FakeClock(), lease_config=ONE_TRY).run_job(c.job())
    assert out.state == "FAILED"
    releases = [m for m in bridge.requests if m.KIND == "release"]
    assert [(r.epoch, r.reason) for r in releases] == [(1, "failed")]
    assert svc.slot.lease.state.value == "IDLE"                    # not busy until its ttl


def test_a_failed_attempt_releases_the_worker_at_once(one):
    c, svc, bridge, _ = one
    out = c.dispatcher(FakeClock(), lease_config=ONE_TRY).run_job(c.job(argv=["/nonexistent-invented/program"]))
    assert out.state == "FAILED" and "attempt_failed" in kinds(c.conn)
    assert [m.reason for m in bridge.requests if m.KIND == "release"] == ["failed"]
    assert svc.slot.lease.state.value == "IDLE"


def test_a_shared_outputs_lineage_stays_stable_over_many_jobs(one):
    """Review: the same stdout from four jobs had `derived_from` 2, 4, 6, 8."""
    c, *_ = one
    labels = LabelStore(c.conn)
    sizes, first = [], None
    for n in range(4):
        job = c.job(files={"a.txt": f"invented input {n}\n"})        # a different spec and tree each time
        out = c.dispatcher(FakeClock()).run_job(job)
        assert out.state == "ACCEPTED" and out.record["stdout"] == HELLO_OUT
        lab = labels.get(index.label_id(HELLO_OUT))
        sizes.append(len(lab.derived_from))
        if first is None:
            first = lab.derived_from
            assert set(first) == {index.label_id(job.spec_hash), index.label_id(job.uploads[-1])}
        assert lab.derived_from == first
    assert sizes == [2, 2, 2, 2]


def test_a_reused_output_is_still_raised_to_the_jobs_class(one):
    c, *_ = one
    c.dispatcher(FakeClock()).run_job(c.job())
    before = LabelStore(c.conn).get(index.label_id(HELLO_OUT)).derived_from
    job = c.job(files={"b.txt": "invented other input\n"})
    for h in (job.spec_hash, *job.uploads):
        index.record(c.conn, c.store, h, kind="dataset", label="personal", origin="local:cli")
    c.conn.execute("UPDATE workers SET allowed_labels_json='[\"public\",\"personal\"]'")
    for h in (job.spec_hash, *job.uploads):
        GrantStore(c.conn).create(content_hashes=T.grant_hashes(c.store, h), destinations=["pc-1"],
                                  purpose="invented", expires_at=NOW + 3600)
    out = c.dispatcher(FakeClock()).run_job(job)
    assert out.state == "ACCEPTED"
    assert index.get(c.conn, HELLO_OUT)["label"] == "personal"     # raised, never lowered
    assert LabelStore(c.conn).get(index.label_id(HELLO_OUT)).derived_from == before


def _forge_tree(svc, tree):
    """A result whose record (stored on the worker, so it verifies) names `tree`, which is not in `outputs`."""
    def rewrite(msg, out):
        if msg.KIND != "result":
            return out
        reply = P.unframe(out)[0]
        if reply.status != "ok":
            return out
        rec = json.loads(svc.store.get(reply.outputs[0].hash))
        rec["tree"] = tree
        data = json.dumps(rec, sort_keys=True, separators=(",", ":")).encode("ascii")
        h = svc.store.put(data)
        outputs = (P.OutputEntry(hash=h, size=len(data)),
                   *(o for o in reply.outputs[1:] if o.hash != tree))
        return P.frame(P.encode(dataclasses.replace(reply, output_manifest_hash=tree, outputs=outputs)))
    return rewrite


def test_a_record_tree_the_worker_cannot_serve_is_a_mismatch(one):
    c, svc, bridge, _ = one
    ghost = hashlib.sha256(b"invented tree the worker never had").hexdigest()
    bridge.rewrite = _forge_tree(svc, ghost)
    out = c.dispatcher(FakeClock(), lease_config=ONE_TRY).run_job(c.job())
    assert out.state == "FAILED" and results(c.conn) == [] and "result_rejected" in kinds(c.conn)
    assert any(m.KIND == "blob/has" and m.hash == ghost for m in bridge.requests)   # asked, not trusted
    assert not c.store.has(ghost)


def test_a_record_tree_not_in_outputs_is_fetched_and_verified(one):
    c, svc, bridge, _ = one
    extra = svc.store.put(b"invented: some other object the worker holds\n")
    tree = svc.store.put_tree(_tree_dir(c.tmp))
    assert tree != extra
    bridge.rewrite = _forge_tree(svc, tree)
    out = c.dispatcher(FakeClock()).run_job(c.job())
    assert out.state == "ACCEPTED" and out.record["tree"] == tree
    assert c.store.get(tree) == svc.store.get(tree)                # fetched, verified, then indexed
    assert index.get(c.conn, tree)["origin"] == "worker:pc-1"


def _tree_dir(tmp):
    d = tmp / "invented-out-tree"
    d.mkdir()
    (d / "out.txt").write_text("invented output file\n")
    return d


def test_a_record_tree_here_but_unindexed_is_a_mismatch(one):
    c, svc, bridge, _ = one
    tree = svc.store.put_tree(_tree_dir(c.tmp))
    c.store.put(svc.store.get(tree))                               # the same bytes here, never indexed
    bridge.rewrite = _forge_tree(svc, tree)
    out = c.dispatcher(FakeClock(), lease_config=ONE_TRY).run_job(c.job())
    assert out.state == "FAILED" and index.get(c.conn, tree) is None


def test_off_posix_the_key_check_is_reported_not_skipped(hera_home, certs, monkeypatch):
    _write_creds(paths.certs_dir(), certs, 0o644)
    monkeypatch.setattr(D, "_POSIX_MODES", False)
    said = []
    key = str(paths.certs_dir() / "coordinator.key")
    assert D.coordinator_credentials(warn=said.append)[1] == key
    assert len(said) == 1 and key in said[0] and "cannot check" in said[0]
    with pytest.warns(D.CredentialWarning, match="cannot check"):
        D.coordinator_credentials()


def test_off_posix_worker_probe_says_so(hera_home, certs, capsys, monkeypatch):
    assert cli.main(["init"]) == 0
    conn = db.connect(paths.db_path())
    add_worker(conn, "pc-1", URL)
    conn.close()
    _write_creds(paths.certs_dir(), certs, 0o644)
    monkeypatch.setattr(D, "_POSIX_MODES", False)

    def refuse(*a):
        raise ConnectionRefusedError("invented: nobody there")
    monkeypatch.setattr(cli, "_WORKER_SEAMS", {"resolver": lambda h, p: [LAN], "worker_connector": refuse})
    capsys.readouterr()
    cli.main(["worker", "probe", "pc-1"])
    assert "warning: this computer cannot check who may read the key" in capsys.readouterr().err


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")
def test_worker_probe_refuses_a_readable_key_like_every_coordinator_request(hera_home, certs, capsys, monkeypatch):
    assert cli.main(["init"]) == 0
    conn = db.connect(paths.db_path())
    add_worker(conn, "pc-1", URL)
    conn.close()
    _write_creds(paths.certs_dir(), certs, 0o644)
    connects = []
    monkeypatch.setattr(cli, "_WORKER_SEAMS", {"resolver": lambda h, p: [LAN],
                                               "worker_connector": lambda *a: connects.append(a)})
    capsys.readouterr()
    assert cli.main(["worker", "probe", "pc-1"]) == 2
    assert "chmod 600" in capsys.readouterr().err
    os.chmod(certs["coordinator"][1], 0o644)
    assert cli.main(["worker", "probe", "pc-1", "--client-cert", certs["coordinator"][0],
                     "--client-key", certs["coordinator"][1]]) == 2
    assert f"chmod 600 {certs['coordinator'][1]}" in capsys.readouterr().err
    assert connects == []                                          # refused before any connection


def _toy_task(conn, toy, cls="public"):
    cs = freeze(conn, task_id="toy", requirements=REQUIREMENTS, checks=tuple(CONTRACT_CHECKS),
                files=dict(CONTRACT_FILES))
    conn.execute("INSERT INTO tasks(id, repo_id, objective, status, created_at, updated_at) "
                 "VALUES ('toy', 'toy-repo', 'invented', 'new', 1, 1)")
    paths.policy_dir().mkdir(parents=True, exist_ok=True)
    (paths.policy_dir() / "policy.toml").write_text(
        f'[[repo]]\nid = "toy-repo"\nclass = "{cls}"\npath = "{toy.source.as_posix()}"\n')
    return cs


@posix_only
@pytest.mark.parametrize("broken", ["policy", "gateway", "dispatcher"])
def test_hera_verify_on_a_worker_still_verifies_when_the_worker_setup_fails(hera_home, toy, certs, capsys,
                                                                          monkeypatch, broken):
    conn = db.connect(paths.db_path())
    cs = _toy_task(conn, toy)
    conn.close()
    _write_creds(paths.certs_dir(), certs)
    assert cli.main(["worker", "add", "pc-1", "--url", URL, "--fingerprint", WORKER_PIN]) == 0

    def boom(*a, **k):
        raise RuntimeError("invented setup failure")
    target = {"policy": "hera.privacy.policy.load_policy", "gateway": "hera.privacy.gateway.Gateway",
              "dispatcher": "hera.dhca.dispatch.Dispatcher"}[broken]
    monkeypatch.setattr(target, boom)
    import hera.oracle.verify as OV
    real_verify, calls = OV.verify, []
    monkeypatch.setattr(OV, "verify", lambda *a, **k: calls.append(1) or real_verify(*a, **k))
    capsys.readouterr()
    code = cli.main(["verify", "--task", "toy", "--checkset", cs.hash, "--commit", toy.base, "--allow-unsandboxed",
                     "--worker", "pc-1"])
    out = capsys.readouterr().out
    assert "the worker part stopped: RuntimeError: invented setup failure" in out
    assert code == 3 and "verdict: FAIL" in out and calls == [1]    # the local verify still ran


@posix_only
def test_after_the_first_blocked_check_no_other_check_is_sent(hera_home, toy, certs, capsys, monkeypatch):
    conn = db.connect(paths.db_path())
    cs = _toy_task(conn, toy)
    conn.close()
    _write_creds(paths.certs_dir(), certs)
    assert cli.main(["worker", "add", "pc-1", "--url", URL, "--fingerprint", WORKER_PIN]) == 0
    jobs = []

    def blocked(self, job):
        jobs.append(job)
        return D.JobOutcome(job.job_id, "BLOCKED", None, 0, reason="invented: every candidate declined the job")
    monkeypatch.setattr(D.Dispatcher, "run_job", blocked)
    capsys.readouterr()
    code = cli.main(["verify", "--task", "toy", "--checkset", cs.hash, "--commit", toy.base, "--allow-unsandboxed",
                     "--worker", "pc-1"])
    out = capsys.readouterr().out
    assert code == 3 and "verdict: FAIL" in out
    assert len(jobs) == 1
    assert "not run on a worker: blocked (invented: every candidate declined the job)" in out
    assert out.count("not sent: an earlier check was blocked") == 2, out
