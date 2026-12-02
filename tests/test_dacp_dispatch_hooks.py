"""Ticket T17: dispatcher hooks (pinned worker, start/advance stepping, `train` specs, size caps, censor).
Invented data only. A test double uses fixed output bytes to exercise exact size expectations. T15's actual
worker training entry point is covered in test_dacp_worker.py."""
from __future__ import annotations

import dataclasses
import hashlib
import json

import pytest

from hera.artifacts import index, manifest
from hera.dhca import dispatch as D
from hera.dhca import protocol as P
from hera.dhca import scheduler as S
from hera.dhca.leases import State
from hera.inference import encode_job_spec, train_spec

from hera.dhca import reliability as R
from test_dhca_dispatch import (FAST, HELLO, ONE_TRY, Coord, FakeClock, Router, kinds, lease_row, one,  # noqa: F401
                                service)
from test_dhca_transfer import Bridge
from test_gateway_worker import certs  # noqa: F401

DELTA = b"invented delta bytes, pretend HDT1\n"
WRITE_DELTA = ["{python}", "-c",
               "import os, sys; print('out'); sys.stderr.write('err'); os.makedirs('out', exist_ok=True); open('out/delta.hdt','wb').write(%r)" % DELTA]


class Two:
    def __init__(self, conn, certs, tmp_path):
        self.s1, self.s2 = service(tmp_path, "pc-1"), service(tmp_path, "pc-2")
        self.b1, self.b2 = Bridge(self.s1), Bridge(self.s2)
        self.c = Coord(conn, certs, tmp_path, Router({"pc-1.lan.invented": self.b1, "pc-2.lan.invented": self.b2}),
                       workers=("pc-1", "pc-2"))


@pytest.fixture
def two(conn, certs, tmp_path):
    t = Two(conn, certs, tmp_path)
    yield t
    t.s1.wait_idle(30)
    t.s2.wait_idle(30)


def pinned(c, worker, argv=HELLO, **kw):
    return dataclasses.replace(c.job(argv=argv), pin_worker=worker, **kw)


def dispatcher(c, clock, sleep=None, **kw):
    kw.setdefault("lease_config", FAST)
    return D.Dispatcher(c.conn, c.gw, c.store, clock_ms=clock, sleep=sleep or clock.sleep, wall=lambda: 1000.0,
                        staging_dir=c.tmp / "staging", **kw)


def boom(_seconds):
    raise AssertionError("sleep called")


def train_job(c, worker, svc, expect_sizes=(), argv=WRITE_DELTA):
    """A pinned `train` job; the worker `svc` plans it as `argv` (stand-in for T15)."""
    base = c.publish(b"invented base model bytes\n", kind="dataset")
    job = c.job(argv=argv)
    tree = job.uploads[-1]
    spec = train_spec(base_model=base, tree=tree, entry="train", backend="fake", wall_s=30)
    spec_h = c.publish(encode_job_spec(spec), kind="config")
    real = svc._plan
    svc._plan = lambda h: (argv, tree, {"wall_s": 30}, None, (), None) if h == spec_h else real(h)
    return dataclasses.replace(job, spec_hash=spec_h, pin_worker=worker, expect_sizes=tuple(expect_sizes))


def with_delta_output(svc):
    """A worker reply that lists the tree's `out/delta.hdt` as a fourth output."""
    def rewrite(msg, out):
        if msg.KIND != "result":
            return out
        reply = P.unframe(out)[0]
        if reply.status != "ok":
            return out
        entries = manifest.load_tree(svc.store, reply.output_manifest_hash)
        delta = next(e for e in entries if e["path"] == "out/delta.hdt")
        extra = P.OutputEntry(hash=delta["sha256"], size=len(DELTA))
        return P.frame(P.encode(dataclasses.replace(reply, outputs=(*reply.outputs, extra))))
    return rewrite


# ---------------------------------------------------------------- the Job fields

def test_local_cannot_be_pinned(one):
    c, *_ = one
    with pytest.raises(ValueError):
        dataclasses.replace(c.job(), pin_worker="local")
    with pytest.raises(Exception):
        dataclasses.replace(c.job(), pin_worker="Not A Worker!")
    assert dataclasses.replace(c.job(), pin_worker="pc-1").pin_worker == "pc-1"


def test_train_job_needs_a_pin(one):
    c, _svc, bridge, _ = one
    job = dataclasses.replace(train_job(c, "pc-1", _svc), pin_worker="")
    with pytest.raises(D.DispatchError):
        c.dispatcher(FakeClock()).run_job(job)
    assert [m.KIND for m in bridge.requests] == []


# ---------------------------------------------------------------- pinning

def test_pinned_job_goes_only_to_that_worker(two):
    c = two.c
    out = c.dispatcher(FakeClock()).run_job(pinned(c, "pc-2"))
    assert (out.state, out.worker_id) == ("ACCEPTED", "pc-2")
    assert "offer" not in two.b1.kinds() and "offer" in two.b2.kinds()


def test_pinned_job_is_blocked_not_rerouted(two):
    c = two.c
    two.b2.rewrite = lambda msg, out: (P.frame(P.encode(P.OfferReply(job_id=msg.job_id, epoch=msg.epoch,
                                                                     status="busy", reason="none")))
                                       if msg.KIND == "offer" else out)
    sleeps = []
    clock = FakeClock()
    out = dispatcher(c, clock, sleep=sleeps.append, local_runtime=None).run_job(pinned(c, "pc-2"))
    assert out.state == "BLOCKED" and sleeps == []
    assert "offer" not in two.b1.kinds() and two.b2.kinds().count("offer") == 1


def test_pinned_job_with_an_absent_worker_is_blocked_without_local(one):
    c, _svc, bridge, _ = one
    out = c.dispatcher(FakeClock()).run_job(dataclasses.replace(c.job(), pin_worker="pc-9"))
    assert out.state == "BLOCKED" and "offer" not in bridge.kinds()


# ---------------------------------------------------------------- start / advance

def test_run_job_behaviour_unchanged_accepted(one):
    c, *_ = one
    job = c.job()
    out = c.dispatcher(FakeClock()).run_job(job)
    assert out.state == "ACCEPTED" and lease_row(c.conn, job.job_id) == ("ACCEPTED", 1, "pc-1", 1)
    ev = kinds(c.conn)
    assert ev.index("lease_offered") < ev.index("lease_started") < ev.index("result_accepted")


def drive(d, runs, clock):
    """Alternate `advance` over `runs` until all are terminal; only the test moves the clock."""
    done = {}
    for _ in range(2000):
        for i, r in enumerate(runs):
            if i in done:
                continue
            res = d.advance(r)
            if isinstance(res, int):
                clock.t += res
            else:
                done[i] = res
        if len(done) == len(runs):
            return [done[i] for i in range(len(runs))]
    raise AssertionError("did not finish")


def test_advance_never_sleeps(one):
    c, _svc, _b, _ = one
    clock = FakeClock()
    d = dispatcher(c, clock, sleep=boom)
    run = d.start(c.job())
    [out] = drive(d, [run], clock)
    assert out.state == "ACCEPTED"


def test_two_runs_interleave(two):
    c = two.c
    clock = FakeClock()
    d = dispatcher(c, clock, sleep=boom)
    runs = [d.start(pinned(c, "pc-1")), d.start(pinned(c, "pc-2"))]
    outs = drive(d, runs, clock)
    assert [(o.state, o.worker_id) for o in outs] == [("ACCEPTED", "pc-1"), ("ACCEPTED", "pc-2")]


# ---------------------------------------------------------------- train results

def test_train_output_sizes_are_checked_before_download(one):
    c, svc, bridge, _ = one
    bridge.rewrite = with_delta_output(svc)
    job = train_job(c, "pc-1", svc, expect_sizes=(len(DELTA) + 1,))
    out = c.dispatcher(FakeClock(), lease_config=ONE_TRY).run_job(job)
    assert out.state == "FAILED" and "result_rejected" in kinds(c.conn)
    assert not [m for m in bridge.requests if m.KIND == "blob/get" and m.hash == hashlib.sha256(DELTA).hexdigest()]


def test_too_many_train_outputs_are_a_mismatch(one):
    c, svc, bridge, _ = one
    bridge.rewrite = with_delta_output(svc)
    job = train_job(c, "pc-1", svc, expect_sizes=())
    out = c.dispatcher(FakeClock(), lease_config=ONE_TRY).run_job(job)
    assert out.state == "FAILED" and not [m for m in bridge.requests if m.KIND == "blob/get"]


@pytest.mark.parametrize("expect", [(len(DELTA),), (-1000,), (-1000, 7), (7, -len(DELTA))])
def test_train_sizes_exact_or_up_to_are_accepted(one, expect):
    c, svc, bridge, _ = one
    bridge.rewrite = with_delta_output(svc)
    out = c.dispatcher(FakeClock()).run_job(train_job(c, "pc-1", svc, expect_sizes=expect))
    assert out.state == "ACCEPTED"


def test_up_to_size_is_a_cap_not_a_floor_or_exact(one):
    c, svc, bridge, _ = one
    bridge.rewrite = with_delta_output(svc)
    out = c.dispatcher(FakeClock(), lease_config=ONE_TRY).run_job(train_job(c, "pc-1", svc, expect_sizes=(-5,)))
    assert out.state == "FAILED"


def test_accepted_train_job_tree_names_the_delta(one):
    c, svc, bridge, _ = one
    bridge.rewrite = with_delta_output(svc)
    out = c.dispatcher(FakeClock()).run_job(train_job(c, "pc-1", svc, expect_sizes=(len(DELTA),)))
    assert out.state == "ACCEPTED" and out.worker_id == "pc-1"
    entries = {e["path"]: e["sha256"] for e in manifest.load_tree(c.store, out.record["tree"])}
    h = entries["out/delta.hdt"]
    assert h == hashlib.sha256(DELTA).hexdigest() and c.store.get(h) == DELTA
    assert index.get(c.conn, h)["origin"] == "worker:pc-1"


# ---------------------------------------------------------------- censor

def test_censor_ends_a_running_lease_and_releases_the_worker(one):
    c, svc, bridge, _ = one
    clock = FakeClock()
    d = dispatcher(c, clock, sleep=boom)
    job = c.job()
    run = d.start(job)
    res = d.advance(run)
    assert isinstance(res, int) and run.lease.state is State.RUNNING
    d.censor(run)
    assert run.lease.state is State.BUDGET_CENSORED
    assert lease_row(c.conn, job.job_id)[0] == "BUDGET_CENSORED"
    assert [m.KIND for m in bridge.requests].count("release") == 1
    assert R.OUTCOME_KIND not in kinds(c.conn)
    svc.wait_idle(30)


def test_a_train_result_must_list_the_three_leading_slots(one):
    """Architect answer 2026-12-02: for a `train` job the first three outputs are always record, stdout,
    stderr (T15 lists all three even when two hashes are equal), so `outputs[3:]` can never start one place
    early and let an unsized object through. A shorter list is a mismatch before any download."""
    c, svc, bridge, _ = one

    def drop_one(msg, out):
        if msg.KIND != "result":
            return out
        reply = P.unframe(out)[0]
        if reply.status != "ok":
            return out
        return P.frame(P.encode(dataclasses.replace(reply, outputs=reply.outputs[:2])))
    bridge.rewrite = drop_one
    out = c.dispatcher(FakeClock(), lease_config=ONE_TRY).run_job(train_job(c, "pc-1", svc, expect_sizes=(-1000,)))
    assert out.state == "FAILED" and "result_rejected" in kinds(c.conn)
    assert not [m for m in bridge.requests if m.KIND == "blob/get"]


def test_equal_stdout_and_stderr_listed_twice_are_accepted(one):
    # what the T15 worker sends when stdout and stderr are both empty: the same hash in slots 2 and 3
    c, svc, bridge, _ = one
    inner = with_delta_output(svc)

    def same_streams(msg, out):
        out = inner(msg, out)
        if msg.KIND != "result":
            return out
        reply = P.unframe(out)[0]
        if reply.status != "ok":
            return out
        o = reply.outputs                                 # today's worker drops the duplicate: record, "", delta
        assert len(o) == 3 and o[1].size == 0
        return P.frame(P.encode(dataclasses.replace(reply, outputs=(o[0], o[1], o[1], o[2]))))
    bridge.rewrite = same_streams
    quiet = ["{python}", "-c", "import os; os.makedirs('out', exist_ok=True); open('out/delta.hdt','wb').write(%r)" % DELTA]
    out = c.dispatcher(FakeClock()).run_job(train_job(c, "pc-1", svc, expect_sizes=(len(DELTA),), argv=quiet))
    assert out.state == "ACCEPTED"
