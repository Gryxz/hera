"""Open bugs found in src/hera/dhca/ (pairing, dispatch, protocol, leases, scheduler, policies,
reliability, transfer). Each test is marked xfail(strict=True) until the bug is fixed. Hashes, ids and
bytes are invented."""
from __future__ import annotations

import hashlib

import pytest

from hera.artifacts import index
from hera.artifacts.store import LocalArtifactStore
from hera.dhca import dispatch as D
from hera.dhca import protocol as P
from hera.dhca import transfer as T
from hera.dhca.leases import Ev, Event, Lease, LeaseConfig, State, coordinator_step

from test_dhca_dispatch import FakeClock, one  # noqa: F401  (an in-process worker, pc-1)
from test_dhca_transfer import NOW, env, no_bytes_left  # noqa: F401  (a coordinator and worker "w")
from test_gateway_worker import certs  # noqa: F401

JOB = "11111111-2222-4333-8444-555555555555"
NONCE = "ab" * 32
CFG = LeaseConfig()


def _h(tag: str) -> str:
    return hashlib.sha256(tag.encode()).hexdigest()


def _dispatcher(reply, tmp_path=None):
    """A Dispatcher with only what _poll / _fetch / _verify read; `_call` answers `reply`, `_feed`
    applies the pure lease machine directly (no store)."""
    d = object.__new__(D.Dispatcher)
    d.cfg = CFG
    d.clock_ms = lambda: 50_000
    d._call = lambda *a, **k: reply
    d.destinations = {}

    def feed(run, ev, *, polled=False):
        run.lease = coordinator_step(run.lease, ev, CFG).lease
    d._feed = feed
    if tmp_path is not None:
        d.artifacts = LocalArtifactStore(tmp_path / "store")
        d.staging_root = tmp_path / "staging"
    return d


def _run(state: State, epoch: int = 2) -> D._Run:
    job = D.Job(JOB, "task-x", _h("spec"))
    lease = Lease(JOB, state=state, epoch=epoch, worker_id="pc-1", lease_nonce=NONCE,
                  deadline_ms=90_000, started_ms=10_000, last_now_ms=10_000)
    return D._Run(job, None, (), (), lease)


# ---------------------------------------------------------------- DHCA-1

def test_unknown_job_poll_reply_requeues_unsure_offer():
    # hera/worker/server.py _on_poll always answers unknown_job with epoch=0 (PollReply doc:
    # "0 when the worker knows no epoch for the job").
    reply = P.PollReply(job_id=JOB, epoch=0, status="unknown_job", reason="none")
    d = _dispatcher(reply)
    run = _run(State.OFFERED_UNSURE)
    d._poll(run)
    # the offer never arrived: back to QUEUED for the next worker, not left to expire
    assert run.lease.state is State.QUEUED


def test_unknown_job_poll_reply_expires_running_lease():
    reply = P.PollReply(job_id=JOB, epoch=0, status="unknown_job", reason="none")
    d = _dispatcher(reply)
    run = _run(State.RUNNING)
    d._poll(run)
    assert run.lease.state is State.EXPIRED


def test_unknown_job_result_reply_expires_collecting_lease():
    reply = P.ResultReply(job_id=JOB, epoch=0, status="unknown_job", exit_code=0)
    d = _dispatcher(reply)
    run = _run(State.COLLECTING)
    d._fetch(run)
    assert run.lease.state is State.EXPIRED


# ---------------------------------------------------------------- DHCA-2

def test_oversize_record_is_refused_before_download(tmp_path, monkeypatch):
    record, out, err, tree = _h("record"), _h("stdout"), _h("stderr"), _h("tree")
    huge = 50 * 2 ** 30                                   # 50 GiB claimed for a <= 64 KiB record
    reply = P.ResultReply(job_id=JOB, epoch=2, status="ok", exit_code=0, output_manifest_hash=tree,
                          outputs=(P.OutputEntry(hash=record, size=huge), P.OutputEntry(hash=out, size=1),
                                   P.OutputEntry(hash=err, size=1), P.OutputEntry(hash=tree, size=10)))
    d = _dispatcher(reply, tmp_path)
    d._allowed = lambda wid, reported=(): frozenset({record, out, err, tree})
    asked = []

    def fake_download(gateway, store, h, size, **kw):
        asked.append((h, size))
        raise D.T.TransferError("stop here")
    monkeypatch.setattr(D.T, "download", fake_download)
    d.gateway = None
    run = _run(State.COLLECTING)
    assert d._verify(run, reply) == "mismatch"
    assert all(size <= D.RECORD_CAP_BYTES for h, size in asked if h == record), asked


def test_oversize_second_output_is_refused_before_download(tmp_path, monkeypatch):
    record, out, err, tree = _h("record"), _h("stdout"), _h("stderr"), _h("tree")
    reply = P.ResultReply(job_id=JOB, epoch=2, status="ok", exit_code=0, output_manifest_hash=tree,
                          outputs=(P.OutputEntry(hash=record, size=100),
                                   P.OutputEntry(hash=out, size=D.MAX_RESULT_OBJECT_BYTES + 1),
                                   P.OutputEntry(hash=err, size=1), P.OutputEntry(hash=tree, size=10)))
    d = _dispatcher(reply, tmp_path)
    d._allowed = lambda wid, reported=(): frozenset({record, out, err, tree})
    asked = []
    monkeypatch.setattr(D.T, "download", lambda *a, **kw: asked.append(a))
    d.gateway = None
    assert d._verify(_run(State.COLLECTING), reply) == "mismatch"
    assert asked == []


# ---------------------------------------------------------------- DHCA-3

def test_orphaned_lease_does_not_block_worker_forever(conn):
    import dataclasses
    from hera.dhca import scheduler as S

    conn.execute("INSERT INTO workers(worker_id, name, endpoint_url, cert_fingerprint, allowed_labels_json, "
                 "enabled, added_by, added_at) VALUES ('pc-1', 'pc-1', 'https://pc-1.lan.invented:8443/v1/dhca', "
                 "?, '[\"public\"]', 1, 'human:owner', 1.0)", (_h("pin"),))
    # A previous `hera verify --worker` process offered job OLD to pc-1 and died while it ran.
    # run_visible_checks draws a fresh job id per run, so nothing ever drives OLD again, and lease rows
    # can be neither deleted nor moved out of a terminal state by anything else.
    snap = S.build_snapshot(S.JobRequirements("old", ("public",)), [], {}, {})
    sh = S.record_snapshot(conn, snap, 1.0)
    old = Lease("99999999-2222-4333-8444-555555555555", state=State.OFFERED, epoch=1, worker_id="pc-1",
                lease_nonce=NONCE)
    S.save_lease(conn, old, task_id="task-old", at=1.0, snapshot_hash=sh)
    S.save_lease(conn, dataclasses.replace(old, state=State.RUNNING), task_id="task-old", at=2.0)

    probe = P.ProbeReply(worker_id="pc-1", schema_version=1, protocol_version=P.PROTOCOL_VERSION,
                         worker_program_version="1", probe_time_ms=1, probe_hash=_h("probe"), os="linux",
                         arch="x86_64", sandbox_mechanism="bwrap", sandbox_ok=True, cpu_cores=4,
                         total_ram_bytes=16 * 2 ** 30, free_ram_bytes_at_probe=8 * 2 ** 30,
                         backends=("cpu",), gpus=(), runtimes=(), mode="jobs")
    record = {k: v for k, v in dataclasses.asdict(probe).items() if v is not None}

    class _GW:
        destinations = {"pc-1": object()}

    d = object.__new__(D.Dispatcher)                      # a fresh coordinator process, days later
    d.conn, d.gateway, d.destinations, d.local_runtime = conn, _GW(), {}, None
    d.versions, d.wall = D.DEFAULT_VERSIONS, lambda: 10 ** 6
    d._probe = lambda wid: record
    run = _run(State.QUEUED, epoch=0)
    run.labels = ("public",)
    d._snapshot(run)
    assert run.order == ("pc-1",), run.blocked_reason


# ---------------------------------------------------------------- DHCA-4

EMPTY = hashlib.sha256(b"").hexdigest()


def test_a_job_whose_input_tree_holds_an_empty_file_runs_on_the_worker(one):
    c, _svc, bridge, _ = one
    # An empty __init__.py, as in most Python packages. The job's uploads are every tree member and then
    # the tree, as run_visible_checks (`hera verify --worker`) builds them, so sha256(b"") is one of them.
    job = c.job(argv=["{python}", "-c", "import os; print(os.path.getsize('__init__.py'))"],
                files={"a.txt": "invented input\n", "__init__.py": ""})
    assert EMPTY in job.uploads
    out = c.dispatcher(FakeClock()).run_job(job)
    assert (out.state, out.worker_id) == ("ACCEPTED", "pc-1"), (out.state, out.reason,
                                                               [m.KIND for m in bridge.requests])
    assert c.store.get(out.record["stdout"]) == b"0\n"            # the job saw the empty file, empty


def test_an_empty_artifact_goes_by_blob_has_alone_and_the_worker_stores_it(env):
    h = env.artifact(b"")
    assert h == EMPTY and not env.svc.store.has(h)
    assert env.upload(h) == T.UploadResult(h, 0, True, 0, 0)
    assert env.bridge.kinds() == ["blob/has"] and env.svc.store.get(h) == b""     # no blob/put, ever
    assert [d[:2] for d in env.decisions()] == [("sent", "dhca:blob/has")]
    assert env.upload(h) == T.UploadResult(h, 0, True, 0, 0)
    assert env.bridge.kinds() == ["blob/has", "blob/has"]


def test_an_empty_artifact_passes_every_upload_check_before_blob_has(env):
    h = env.artifact(b"", scan=False)
    with pytest.raises(T.TransferRefused, match="not scanned"):
        env.upload(h, allowed={h})
    T.scan_artifact(env.conn, env.store, h, scanners=env.gw.scanners, blocking=env.gw.blocking, clock=lambda: NOW)
    with pytest.raises(T.TransferRefused, match="not allowed"):
        env.upload(h, allowed=frozenset())
    index.record(env.conn, env.store, h, kind="dataset", label="proprietary", origin="local:cli")
    assert h not in env.allowed()                                   # no grant names it for this worker
    with pytest.raises(T.TransferRefused, match="destination not permitted"):
        env.upload(h, allowed={h})
    index.record(env.conn, env.store, h, kind="dataset", label="sensitive", origin="local:cli")
    with pytest.raises(T.TransferRefused, match="sensitive"):
        env.upload(h, allowed={h})
    no_bytes_left(env)
    assert not env.svc.store.has(h)


def test_a_worker_that_cannot_store_the_empty_object_is_told_so_and_sent_nothing(env, monkeypatch):
    h = env.artifact(b"")

    def full(data):
        raise OSError(28, "invented: no space left on the worker")
    monkeypatch.setattr(env.svc.store, "put", full)
    with pytest.raises(T.TransferError, match="does not hold the empty object") as e:
        env.upload(h)
    assert e.type is T.TransferError                               # neither a privacy refusal nor corrupt bytes
    assert env.bridge.kinds() == ["blob/has"] and not env.svc.store.has(h)
