"""R9.4: a worker that misses the ready poll is skipped for that job, not scored as a fault.

The ready poll is the existing `probe` message through the gateway. Absent is an event
(`worker_absent`), never a `worker_outcome`, a lease or an epoch."""
from __future__ import annotations

import ast
import inspect
import json

from hera.dhca import dispatch as D
from hera.dhca import reliability as R
from hera.dhca import scheduler as S
from test_dhca_dispatch import (Coord, FakeClock, LocalRT, Router, _kill_after_first_poll,  # noqa: F401
                                certs, kinds, one, service)  # noqa: F401
from test_dhca_transfer import Bridge

H1, H2 = "pc-1.lan.invented", "pc-2.lan.invented"


def rows(conn, ids=("pc-1", "pc-2")):
    est = R.estimates(conn, ids)
    outs = conn.execute("SELECT count(*) FROM task_events WHERE kind=?", (R.OUTCOME_KIND,)).fetchone()[0]
    return {k: (e.a_permille, e.c_permille, e.accepted, e.faults, e.lost) for k, e in est.items()}, outs


def two(conn, certs, tmp_path):
    s1, s2 = service(tmp_path, "pc-1"), service(tmp_path, "pc-2")
    b1, b2 = Bridge(s1), Bridge(s2)
    router = Router({H1: b1, H2: b2})
    c = Coord(conn, certs, tmp_path, router, workers=("pc-1", "pc-2"))
    return c, (s1, s2), (b1, b2), router


def miss_second_probe(bridge, router, host):
    """Answers the snapshot probe, then goes quiet: the worker falls asleep before the offer."""
    seen = []

    def before(msg):
        if msg.KIND == "probe":
            seen.append(msg)
            if len(seen) >= 2:
                router.dead.add(host)
                raise ConnectionResetError("invented: asleep")
    bridge.before = before


def test_an_absent_worker_is_skipped_and_reliability_is_unchanged(conn, certs, tmp_path):
    c, svcs, (b1, b2), router = two(conn, certs, tmp_path)
    before = rows(conn)
    miss_second_probe(b1, router, H1)
    job = c.job()
    out = c.dispatcher(FakeClock()).run_job(job)
    assert (out.state, out.worker_id, out.epoch) == ("ACCEPTED", "pc-2", 1)
    assert "offer" not in b1.kinds()                       # never offered, never leased
    ev = kinds(conn)
    assert "worker_absent" in ev and "lease_expired" not in ev and "attempt_failed" not in ev
    after, outs = rows(conn)
    assert after["pc-1"] == before[0]["pc-1"]              # availability and correctness untouched
    assert outs == 1 and after["pc-2"][2] == 1             # only pc-2's accepted outcome was recorded
    assert conn.execute("SELECT count(*) FROM job_leases WHERE worker_id='pc-1'").fetchone()[0] == 0
    for s in svcs:
        s.wait_idle(30)


def test_a_worker_silent_at_the_snapshot_is_also_an_event_not_an_outcome(conn, certs, tmp_path):
    c, svcs, (b1, b2), router = two(conn, certs, tmp_path)
    router.dead.add(H1)
    before = rows(conn)
    out = c.dispatcher(FakeClock()).run_job(c.job())
    assert (out.state, out.worker_id) == ("ACCEPTED", "pc-2")
    assert "worker_absent" in kinds(conn)
    assert rows(conn)[0]["pc-1"] == before[0]["pc-1"]
    for s in svcs:
        s.wait_idle(30)


def test_a_present_worker_gets_the_job(conn, certs, tmp_path):
    c, svcs, (b1, b2), router = two(conn, certs, tmp_path)
    out = c.dispatcher(FakeClock()).run_job(c.job())
    assert (out.state, out.worker_id, out.epoch) == ("ACCEPTED", "pc-1", 1)
    assert "worker_absent" not in kinds(conn) and b1.kinds().count("probe") == 2   # snapshot + ready poll
    assert "offer" not in b2.kinds()
    for s in svcs:
        s.wait_idle(30)


def test_a_mid_job_disappearance_still_counts_as_a_fault(one):
    c, svc, bridge, router = one
    _kill_after_first_poll(router, bridge)
    job = c.job()
    out = c.dispatcher(FakeClock(), local_runtime=LocalRT(c.store)).run_job(job)
    assert out.worker_id == "local"
    est = R.estimates(c.conn, ["pc-1"])["pc-1"]
    assert est.lost >= 1 and est.a_permille < R.estimate([], "pc-1").a_permille
    assert "lease_expired" in kinds(c.conn)


def test_all_absent_falls_back_exactly_as_today(one):
    c, svc, bridge, router = one
    router.dead.add(H1)
    before = rows(c.conn, ("pc-1",))
    job = c.job()
    out = c.dispatcher(FakeClock()).run_job(job)             # no local runtime: nothing eligible
    assert out.state == "BLOCKED" and out.worker_id is None
    assert rows(c.conn, ("pc-1",)) == before and "worker_absent" in kinds(c.conn)
    local = LocalRT(c.store)
    out2 = c.dispatcher(FakeClock(), local_runtime=local).run_job(c.job())
    assert (out2.state, out2.worker_id) == ("ACCEPTED", "local") and local.calls == 1
    assert rows(c.conn, ("pc-1",)) == before


def test_all_absent_after_the_ready_poll_falls_back_to_local(one):
    c, svc, bridge, router = one
    miss_second_probe(bridge, router, H1)
    local = LocalRT(c.store)
    before = rows(c.conn, ("pc-1",))
    out = c.dispatcher(FakeClock(), local_runtime=local).run_job(c.job())
    assert (out.state, out.worker_id) == ("ACCEPTED", "local")
    assert "offer" not in bridge.kinds() and rows(c.conn, ("pc-1",)) == before


def _snapshot(conn):
    c = S.WorkerConfig
    from hera.dhca.scheduler import build_snapshot, JobRequirements, Versions
    rec = {}
    return build_snapshot(JobRequirements(job_id="j1", labels=("public",)),
                          [c("pc-1", "https://a.invented", "00" * 32, ("public",), True),
                           c("pc-2", "https://b.invented", "11" * 32, ("public",), True)], rec, {}, Versions())


def test_the_same_inputs_give_the_same_choice(conn):
    snap = _snapshot(conn)
    assert json.dumps(S.assign(snap).ranked) == json.dumps(S.assign(json.loads(json.dumps(snap))).ranked)
    assert S.assign(snap).ranked == S.assign(snap).ranked


def test_pure_functions_read_no_clock():
    for fn in (S.build_snapshot, S.assign, S.next_candidate, R.estimate, R.estimate_all,
               R.outcomes_from_records):
        tree = ast.parse(inspect.getsource(fn).lstrip())
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | \
                {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        assert not names & {"time", "monotonic", "time_ns", "clock", "clock_ms", "now", "sleep", "datetime"}, fn
