"""W4.7: DHCA v2 section 4 failure tests. Worker death, lost poll, unsure offer, duplicate result,
coordinator restart, stale fencing epoch, clock jump; then a seeded property loop over random failure
orders. Everything runs the real pure machines (`coordinator_step`, `worker_step`), the real SQLite
store half (`save_lease`, `load_lease`, `accept_result`) and the real `LeaseSlot`; only the network is a
plain function call that a test can drop. Both clocks are injected: `mono` (integer milliseconds, the
only thing lease logic reads) and `wall` (a float, written to audit columns only)."""
from __future__ import annotations

import ast
import hashlib
import json
import random
import sqlite3
import time
from collections import Counter
from pathlib import Path

import pytest

from hera.dhca import scheduler as S
from hera.dhca.leases import (TERMINAL, Ev, Event, Lease, LeaseConfig, LeaseError, State, WEv, WorkerEvent,
                              WorkerLease, WState, coordinator_step, worker_step)
from hera.store import db
from hera.worker.runtime import LeaseSlot

CFG = LeaseConfig()
JOB = "job-1"
WORKERS = ("pc-1", "mac-1", "local")


def sha(*parts) -> str:
    return hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()


def result_hash(job, epoch, wid) -> str:
    return sha("result", job, epoch, wid)


class World:
    """One coordinator (SQLite file, in-memory leases) and a few single-slot workers."""

    def __init__(self, path: Path, jobs=(JOB,), workers=WORKERS, wall=1_700_000_000.0):
        self.path = path
        self.conn = db.connect(path)
        self.mono = 0                                    # shared true time, ms
        self.coffset = 1_000                             # the coordinator process's monotonic base
        self.wall = wall                                 # injected wall clock (audit columns only)
        self.names = tuple(workers)
        self.woff = {w: 500 * (i + 1) for i, w in enumerate(workers)}   # each worker has its own base
        self.w = {x: WorkerLease() for x in workers}
        self.alive = {x: True for x in workers}
        self.jobs = list(jobs)
        self.leases = {j: Lease(j) for j in jobs}
        self.persisted: dict[str, tuple] = {}
        self.starts: Counter = Counter()                 # (worker, job, epoch) -> start_job count
        self.log: list[tuple] = []                       # (job, event kind, state, epoch) transitions
        self.events: list[tuple[str, tuple[str, ...]]] = []
        self.n = 0
        self.snap = {j: S.record_snapshot(self.conn, {"v": 1, "job": j}, self._at()) for j in jobs}

    # ---- clocks
    def now(self) -> int:
        return self.mono + self.coffset

    def wnow(self, wid) -> int:
        return self.mono + self.woff[wid]

    def _at(self) -> float:
        self.wall += 1.0
        return self.wall

    def advance(self, ms: int) -> None:
        self.mono += ms

    # ---- coordinator side
    def lease(self, job) -> Lease:
        return self.leases[job]

    def _persist(self, job, lease, polled):
        if lease.epoch == 0 or lease.state is State.ACCEPTED:
            return
        key = (lease.state, lease.epoch, lease.attempt_no, lease.worker_id, lease.lease_nonce)
        if self.persisted.get(job) == key and (not polled or lease.state in TERMINAL):
            return
        S.save_lease(self.conn, lease, task_id=f"task-{job}", at=self._at(), snapshot_hash=self.snap[job],
                     polled=polled)
        self.persisted[job] = key

    def apply(self, job, ev, polled=False):
        step = coordinator_step(self.leases[job], ev, CFG)
        self.leases[job] = step.lease
        self._persist(job, step.lease, polled)
        self.log.append((job, ev.kind.value, step.lease.state.value, step.lease.epoch))
        self.events.append((job, step.log))
        if "send_release" in step.actions:
            self.release(job)
        return step

    def offer(self, job, wid, drop="none"):
        """PICK (epoch persisted first), then send. drop: none | request | reply | refused. `request` and
        `reply` both end in a timeout the coordinator cannot tell apart; `refused` is a clean failure."""
        self.n += 1
        self.apply(job, Event(Ev.PICK, self.now(), worker_id=wid, lease_nonce=sha("nonce", self.n)))
        L = self.leases[job]
        if drop in ("request", "refused") or not self.alive[wid]:
            self.apply(job, Event(Ev.TRANSPORT_ERROR, self.now(), epoch=L.epoch,
                                  may_have_arrived=drop != "refused"))
            return
        ws = worker_step(self.w[wid], WorkerEvent(WEv.OFFER, self.wnow(wid), job_id=job, epoch=L.epoch,
                                                  lease_nonce=L.lease_nonce, ttl_ms=CFG.ttl_ms))
        self.w[wid] = ws.lease
        if "start_job" in ws.actions:
            self.starts[(wid, job, L.epoch)] += 1
        if drop == "reply":
            self.apply(job, Event(Ev.TRANSPORT_ERROR, self.now(), epoch=L.epoch, may_have_arrived=True))
        else:
            self.apply(job, Event(Ev.OFFER_REPLY, self.now(), status=ws.reply, epoch=L.epoch))

    def poll(self, job, drop=False):
        L = self.leases[job]
        if L.state not in (State.RUNNING, State.OFFERED_UNSURE):
            return None
        if drop or not self.alive[L.worker_id]:
            self.apply(job, Event(Ev.TRANSPORT_ERROR, self.now(), epoch=L.epoch, may_have_arrived=True))
            return "lost"
        ws = worker_step(self.w[L.worker_id], WorkerEvent(WEv.POLL, self.wnow(L.worker_id), job_id=job,
                                                          epoch=L.epoch, lease_nonce=L.lease_nonce))
        self.w[L.worker_id] = ws.lease
        self.apply(job, Event(Ev.POLL_REPLY, self.now(), status=ws.reply, epoch=L.epoch), polled=True)
        return ws.reply

    def collect(self, job, drop=False):
        """Fetch the result of a COLLECTING job and run integrity acceptance."""
        L = self.leases[job]
        if L.state is not State.COLLECTING:
            return None
        wid = L.worker_id
        if drop or not self.alive[wid]:
            self.apply(job, Event(Ev.TRANSPORT_ERROR, self.now(), epoch=L.epoch, may_have_arrived=True))
            return "lost"
        ws = worker_step(self.w[wid], WorkerEvent(WEv.RESULT, self.wnow(wid), job_id=job, epoch=L.epoch,
                                                  lease_nonce=L.lease_nonce))
        self.w[wid] = ws.lease
        self.apply(job, Event(Ev.RESULT_REPLY, self.now(), status=ws.reply, epoch=L.epoch))
        if ws.reply != "ok":
            return ws.reply
        ok = self.accept(job, L.epoch, result_hash(job, L.epoch, wid))
        self.apply(job, Event(Ev.VERIFIED, self.now(), status="accepted" if ok else "stale"))
        return "accepted" if ok else "stale"

    def accept(self, job, epoch, h) -> bool:
        if self.conn.execute("SELECT 1 FROM artifacts WHERE hash=?", (h,)).fetchone() is None:
            self.conn.execute("INSERT INTO artifacts(hash,kind,size,created,label,origin) VALUES(?,?,?,?,?,?)",
                              (h, "manifest", 3, 1.0, "proprietary", "worker:pc-1"))
        return S.accept_result(self.conn, job_id=job, epoch=epoch, output_manifest_hash=h, at=self._at())

    def tick(self, job):
        return self.apply(job, Event(Ev.TICK, self.now()))

    def release(self, job):
        L = self.leases[job]
        wid = L.worker_id
        if wid and self.alive[wid]:
            ws = worker_step(self.w[wid], WorkerEvent(WEv.RELEASE, self.wnow(wid), job_id=job, epoch=L.epoch,
                                                      lease_nonce=L.lease_nonce))
            self.w[wid] = ws.lease

    # ---- worker side
    def finish(self, wid, ok=True):
        if not self.alive[wid]:
            return None
        ws = worker_step(self.w[wid], WorkerEvent(WEv.FINISHED, self.wnow(wid), ok=ok))
        self.w[wid] = ws.lease
        return ws

    def kill(self, wid):
        self.alive[wid] = False

    def revive(self, wid):
        """The worker program starts again: no lease held, disposable workspace deleted."""
        self.alive[wid] = True
        self.w[wid] = worker_step(self.w[wid], WorkerEvent(WEv.RESTART, self.wnow(wid))).lease

    # ---- coordinator restart: state comes back from SQLite only
    def restart_coordinator(self, new_base=0):
        self.conn.close()
        self.conn = db.connect(self.path)
        self.coffset = new_base                          # a new process: its monotonic base is unrelated
        self.persisted = {}
        for j in self.jobs:
            back = S.load_lease(self.conn, j)
            if back is None:
                self.leases[j] = Lease(j)
                continue
            self.leases[j] = back
            self.persisted[j] = (back.state, back.epoch, back.attempt_no, back.worker_id, back.lease_nonce)
            self.apply(j, Event(Ev.RESTART, self.now()))

    def drive_to_running(self, job=JOB, wid="pc-1"):
        self.offer(job, wid)
        assert self.leases[job].state is State.RUNNING


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path / "state.sqlite")
    yield w
    w.conn.close()


# ---------------------------------------------------------------- DB-level facts

def rows(conn, sql, *args):
    return [tuple(r) for r in conn.execute(sql, args)]


def accepted_results(conn, job=None):
    if job is None:
        return rows(conn, "SELECT job_id, epoch, output_manifest_hash FROM job_results ORDER BY job_id")
    return rows(conn, "SELECT job_id, epoch, output_manifest_hash FROM job_results WHERE job_id=?", job)


def event_kinds(conn, job):
    return [r[0] for r in conn.execute("SELECT kind FROM task_events WHERE task_id=? ORDER BY seq",
                                       (f"task-{job}",))]


def lease_row(conn, job):
    return tuple(conn.execute("SELECT state, epoch, worker_id, attempt_no FROM job_leases WHERE job_id=?",
                              (job,)).fetchone())


def assert_exactly_one_accepted(conn, job, epoch, wid):
    """Exactly one `job_results` row, one `result_accepted` event, and the lease row agrees."""
    assert accepted_results(conn, job) == [(job, epoch, result_hash(job, epoch, wid))]
    assert event_kinds(conn, job).count("result_accepted") == 1
    assert lease_row(conn, job)[:2] == ("ACCEPTED", epoch)


def run_to_done(w, job=JOB):
    """Poll, let the worker finish, poll again to see `done`, collect."""
    w.poll(job)
    L = w.lease(job)
    w.finish(L.worker_id)
    assert w.poll(job) == "done"
    assert w.collect(job) == "accepted"


# ---------------------------------------------------------------- 1. the worker dies mid-job

def _kill_and_expire(w, job=JOB):
    wid = w.lease(job).worker_id
    w.advance(10_000)
    assert w.poll(job) == "running"
    w.kill(wid)
    last_ok = w.mono
    for _ in range(2):                                   # polls to a dead worker are just lost
        w.advance(CFG.poll_interval_ms)
        assert w.poll(job) == "lost"
        assert w.lease(job).state is State.RUNNING
    w.advance(last_ok + CFG.ttl_ms - w.mono - 1)
    assert w.tick(job).lease.state is State.RUNNING     # one ms short of the renewed deadline
    w.advance(1)
    step = w.tick(job)
    assert step.lease.state is State.EXPIRED and "lease_expired" in step.log
    assert "send_release" in step.actions
    w.advance(CFG.backoff_ms + CFG.poll_interval_ms)
    step = w.tick(job)
    assert step.lease.state is State.QUEUED and step.lease.attempt_no == 2 and "job_requeued" in step.log


def test_worker_dies_mid_job_and_the_job_completes_elsewhere(world):
    w = world
    w.drive_to_running(wid="pc-1")
    _kill_and_expire(w)
    assert lease_row(w.conn, JOB)[:2] == ("QUEUED", 1)
    w.offer(JOB, "mac-1")
    assert w.lease(JOB).epoch == 2 and w.lease(JOB).state is State.RUNNING
    run_to_done(w)
    assert_exactly_one_accepted(w.conn, JOB, 2, "mac-1")
    assert w.starts == Counter({("pc-1", JOB, 1): 1, ("mac-1", JOB, 2): 1})
    # the dead worker comes back later and offers its old result: refused, the first stays
    w.revive("pc-1")
    assert w.accept(JOB, 1, result_hash(JOB, 1, "pc-1")) is False
    assert_exactly_one_accepted(w.conn, JOB, 2, "mac-1")


def test_worker_dies_mid_job_and_the_job_completes_locally(world):
    w = world
    w.drive_to_running(wid="pc-1")
    _kill_and_expire(w)
    w.offer(JOB, "local")
    run_to_done(w)
    assert_exactly_one_accepted(w.conn, JOB, 2, "local")
    assert lease_row(w.conn, JOB) == ("ACCEPTED", 2, "local", 2)


def test_worker_restart_answers_unknown_job_and_the_lease_expires_at_once(world):
    w = world
    w.drive_to_running()
    w.advance(5_000)
    w.kill("pc-1")
    w.revive("pc-1")                                     # program restarted: no lease held
    assert w.poll(JOB) == "unknown_job"
    assert w.lease(JOB).state is State.EXPIRED           # no waiting for the ttl
    assert accepted_results(w.conn) == []
    w.advance(CFG.backoff_ms + CFG.poll_interval_ms)
    assert w.tick(JOB).lease.state is State.QUEUED
    w.offer(JOB, "mac-1")
    run_to_done(w)
    assert_exactly_one_accepted(w.conn, JOB, 2, "mac-1")


def test_worker_dies_after_done_before_the_result_is_fetched(world):
    w = world
    w.drive_to_running()
    w.poll(JOB)
    w.finish("pc-1")
    assert w.poll(JOB) == "done" and w.lease(JOB).state is State.COLLECTING
    w.kill("pc-1")
    assert w.collect(JOB) == "lost"
    w.advance(CFG.ttl_ms)                                # COLLECTING has its own deadline
    assert w.tick(JOB).lease.state is State.EXPIRED
    assert accepted_results(w.conn) == []
    w.advance(CFG.backoff_ms + CFG.poll_interval_ms)
    w.tick(JOB)
    w.offer(JOB, "mac-1")
    run_to_done(w)
    assert_exactly_one_accepted(w.conn, JOB, 2, "mac-1")


def test_attempts_run_out_in_a_terminal_failure_with_no_result(world):
    w = world
    for attempt in range(1, CFG.max_attempts + 1):
        w.offer(JOB, "pc-1", drop="refused")             # never delivered
        assert w.lease(JOB).state is State.EXPIRED and w.lease(JOB).attempt_no == attempt
        w.advance(CFG.backoff_ms * 2 ** attempt + CFG.poll_interval_ms)
        w.tick(JOB)
    assert w.lease(JOB).state is State.FAILED
    assert lease_row(w.conn, JOB)[:2] == ("FAILED", CFG.max_attempts)
    assert accepted_results(w.conn) == []
    assert w.tick(JOB).lease.state is State.FAILED


# ---------------------------------------------------------------- 2. a poll is lost

def test_lost_polls_are_only_missed_renewals(world):
    w = world
    w.drive_to_running()
    w.advance(CFG.poll_interval_ms)
    assert w.poll(JOB, drop=True) == "lost"              # request or reply lost: indistinguishable
    w.advance(CFG.poll_interval_ms)
    assert w.poll(JOB, drop=True) == "lost"
    assert w.lease(JOB).state is State.RUNNING
    w.advance(CFG.poll_interval_ms - 1)                  # 89.999 s after the offer's renewal: still inside
    assert w.tick(JOB).lease.state is State.RUNNING
    w.advance(0)
    assert w.poll(JOB) == "running"                      # the next poll renews both sides
    assert w.lease(JOB).deadline_ms == w.now() + CFG.ttl_ms
    assert w.w["pc-1"].deadline_ms == w.wnow("pc-1") + CFG.ttl_ms
    run_to_done(w)
    assert_exactly_one_accepted(w.conn, JOB, 1, "pc-1")
    assert w.starts == Counter({("pc-1", JOB, 1): 1})


def test_every_poll_lost_worker_fences_and_coordinator_expires_together(world):
    w = world
    w.drive_to_running()
    w.advance(CFG.poll_interval_ms)
    assert w.poll(JOB) == "running"
    renewed = w.mono
    w.advance(CFG.ttl_ms - 1)                            # partition: nothing arrives
    assert w.tick(JOB).lease.state is State.RUNNING
    w.finish("pc-1")                                     # finishes just inside its lease
    assert w.w["pc-1"].state is WState.DONE
    w.advance(1)
    assert w.mono == renewed + CFG.ttl_ms
    # the worker fences on its own clock at that instant (before any release reaches it): no result emitted
    ws = worker_step(w.w["pc-1"], WorkerEvent(WEv.RESULT, w.wnow("pc-1"), job_id=JOB, epoch=1,
                                              lease_nonce=w.lease(JOB).lease_nonce))
    assert ws.reply == "fenced" and "send_result" not in ws.actions and ws.lease.state is WState.FENCED
    assert w.tick(JOB).lease.state is State.EXPIRED
    assert accepted_results(w.conn) == []
    assert lease_row(w.conn, JOB)[:2] == ("EXPIRED", 1)


def test_a_lost_result_fetch_is_retried_inside_the_collecting_deadline(world):
    w = world
    w.drive_to_running()
    w.poll(JOB)
    w.finish("pc-1")
    assert w.poll(JOB) == "done"
    assert w.collect(JOB, drop=True) == "lost"
    assert w.lease(JOB).state is State.COLLECTING        # a lost fetch changes nothing
    w.advance(CFG.poll_interval_ms)
    assert w.collect(JOB) == "accepted"
    assert_exactly_one_accepted(w.conn, JOB, 1, "pc-1")


# ---------------------------------------------------------------- 3. an offer whose outcome is unknown

def test_unsure_offer_reply_lost_the_worker_runs_once_and_is_accepted_once(world):
    w = world
    w.offer(JOB, "pc-1", drop="reply")                   # worker started; the coordinator cannot know
    assert w.lease(JOB).state is State.OFFERED_UNSURE and w.starts[("pc-1", JOB, 1)] == 1
    assert lease_row(w.conn, JOB)[:2] == ("OFFERED_UNSURE", 1)
    assert w.poll(JOB) == "running"                      # same epoch, so the unsure offer resolves
    assert w.lease(JOB).state is State.RUNNING and w.lease(JOB).epoch == 1
    run_to_done(w)
    assert_exactly_one_accepted(w.conn, JOB, 1, "pc-1")
    assert w.starts == Counter({("pc-1", JOB, 1): 1})    # never started twice


def test_unsure_offer_request_lost_poll_says_unknown_and_it_is_requeued(world):
    w = world
    w.offer(JOB, "pc-1", drop="request")                 # nothing arrived
    assert w.lease(JOB).state is State.OFFERED_UNSURE and w.starts == Counter()
    assert w.poll(JOB) == "unknown_job"
    assert w.lease(JOB).state is State.QUEUED and w.lease(JOB).epoch == 1
    w.offer(JOB, "pc-1")                                 # same worker, fresh epoch
    assert w.lease(JOB).epoch == 2
    run_to_done(w)
    assert_exactly_one_accepted(w.conn, JOB, 2, "pc-1")
    assert w.starts == Counter({("pc-1", JOB, 2): 1})


def test_unsure_offer_retry_is_idempotent_on_the_worker():
    wl = WorkerLease()
    first = worker_step(wl, WorkerEvent(WEv.OFFER, 100, job_id=JOB, epoch=1, lease_nonce="aa", ttl_ms=CFG.ttl_ms))
    assert first.reply == "accepted" and "start_job" in first.actions
    again = worker_step(first.lease, WorkerEvent(WEv.OFFER, 200, job_id=JOB, epoch=1, lease_nonce="aa",
                                                 ttl_ms=CFG.ttl_ms))
    assert again.reply == "accepted" and "start_job" not in again.actions     # not a second run
    forged = worker_step(first.lease, WorkerEvent(WEv.OFFER, 200, job_id=JOB, epoch=1, lease_nonce="bb",
                                                  ttl_ms=CFG.ttl_ms))
    assert forged.reply == "refused" and "start_job" not in forged.actions    # same epoch, other nonce
    other = worker_step(first.lease, WorkerEvent(WEv.OFFER, 200, job_id="job-2", epoch=1, lease_nonce="cc",
                                                 ttl_ms=CFG.ttl_ms))
    assert other.reply == "busy" and "start_job" not in other.actions


def test_unsure_offer_never_resolved_expires_and_a_double_run_is_not_accepted(world):
    """The offer reached pc-1 (it runs), but every poll is lost. The coordinator expires the unsure offer
    and gives the job to mac-1. Both ran; only the newer epoch is accepted."""
    w = world
    w.offer(JOB, "pc-1", drop="reply")
    assert w.poll(JOB, drop=True) == "lost"
    w.advance(CFG.ack_window_ms)
    step = w.tick(JOB)
    assert step.lease.state is State.EXPIRED and "lease_expired" in step.log
    w.advance(CFG.backoff_ms + CFG.poll_interval_ms)
    assert w.tick(JOB).lease.state is State.QUEUED
    w.offer(JOB, "mac-1")
    w.finish("pc-1")                                     # the first run finishes too (or has fenced)
    run_to_done(w)
    assert_exactly_one_accepted(w.conn, JOB, 2, "mac-1")
    assert w.accept(JOB, 1, result_hash(JOB, 1, "pc-1")) is False
    assert_exactly_one_accepted(w.conn, JOB, 2, "mac-1")
    assert accepted_results(w.conn) == [(JOB, 2, result_hash(JOB, 2, "mac-1"))]


def test_clean_refusal_to_connect_is_not_unsure(world):
    w = world
    w.offer(JOB, "pc-1", drop="refused")
    assert w.lease(JOB).state is State.EXPIRED           # surely not delivered: no poll needed
    w.advance(CFG.backoff_ms + CFG.poll_interval_ms)
    w.tick(JOB)
    w.offer(JOB, "mac-1")
    run_to_done(w)
    assert_exactly_one_accepted(w.conn, JOB, 2, "mac-1")


# ---------------------------------------------------------------- 4. a duplicate result

def test_duplicate_result_is_refused_and_the_first_stays(world):
    w = world
    w.drive_to_running()
    w.poll(JOB)
    w.finish("pc-1")
    w.poll(JOB)
    assert w.collect(JOB) == "accepted"
    first = result_hash(JOB, 1, "pc-1")
    assert w.accept(JOB, 1, first) is False              # the same payload again
    assert w.accept(JOB, 1, "e" * 64) is False           # another payload for the same epoch
    assert w.accept(JOB, 2, "f" * 64) is False           # and for a newer one
    assert accepted_results(w.conn, JOB)[0][2] == first
    assert_exactly_one_accepted(w.conn, JOB, 1, "pc-1")
    kinds = event_kinds(w.conn, JOB)
    assert kinds.count("result_rejected_stale") == 3
    stale = [json.loads(r[0]) for r in w.conn.execute(
        "SELECT detail_json FROM task_events WHERE task_id=? AND kind='result_rejected_stale' ORDER BY seq",
        (f"task-{JOB}",))]
    assert [d["payload_hash"] for d in stale] == [first, "e" * 64, "f" * 64]   # the hash only, no payload
    # the pure machine acknowledges the repeat and stays ACCEPTED
    for kind, status in ((Ev.VERIFIED, "accepted"), (Ev.RESULT_REPLY, "ok"), (Ev.POLL_REPLY, "done")):
        step = coordinator_step(w.lease(JOB), Event(kind, w.now(), status=status, epoch=1), CFG)
        assert step.lease.state is State.ACCEPTED and step.actions == ("ack",)


def test_second_fetch_after_release_gets_nothing(world):
    w = world
    w.drive_to_running()
    w.poll(JOB)
    w.finish("pc-1")
    w.poll(JOB)
    assert w.collect(JOB) == "accepted"
    assert w.w["pc-1"].state is WState.IDLE              # release was sent on acceptance
    ws = worker_step(w.w["pc-1"], WorkerEvent(WEv.RESULT, w.wnow("pc-1"), job_id=JOB, epoch=1,
                                              lease_nonce=w.lease(JOB).lease_nonce))
    assert ws.reply in ("unknown_job", "fenced") and "send_result" not in ws.actions
    assert w.collect(JOB) is None                        # not COLLECTING any more
    assert_exactly_one_accepted(w.conn, JOB, 1, "pc-1")


def test_sql_itself_refuses_a_second_accepted_result(world):
    """Not through accept_result: raw statements cannot make two results or reopen a terminal lease."""
    w = world
    w.drive_to_running()
    w.poll(JOB)
    w.finish("pc-1")
    w.poll(JOB)
    w.collect(JOB)
    h2 = "9" * 64
    w.conn.execute("INSERT INTO artifacts(hash,kind,size,created,label,origin) VALUES(?,?,?,?,?,?)",
                   (h2, "manifest", 3, 1.0, "proprietary", "worker:pc-1"))
    with pytest.raises(sqlite3.DatabaseError):
        w.conn.execute("INSERT INTO job_results(job_id, epoch, output_manifest_hash, accepted_at) "
                       "VALUES(?,?,?,?)", (JOB, 1, h2, 1.0))
    with pytest.raises(sqlite3.DatabaseError):
        w.conn.execute("INSERT OR REPLACE INTO job_results(job_id, epoch, output_manifest_hash, accepted_at) "
                       "VALUES(?,?,?,?)", (JOB, 1, h2, 1.0))
    with pytest.raises(sqlite3.DatabaseError):
        w.conn.execute("UPDATE job_results SET output_manifest_hash=? WHERE job_id=?", (h2, JOB))
    with pytest.raises(sqlite3.DatabaseError):
        w.conn.execute("UPDATE job_leases SET state='COLLECTING' WHERE job_id=?", (JOB,))
    with pytest.raises(sqlite3.DatabaseError):
        w.conn.execute("DELETE FROM job_results WHERE job_id=?", (JOB,))
    assert_exactly_one_accepted(w.conn, JOB, 1, "pc-1")


def test_no_result_row_without_an_accepted_lease_at_that_epoch(world):
    w = world
    w.drive_to_running()                                 # RUNNING, not accepted
    h = "8" * 64
    w.conn.execute("INSERT INTO artifacts(hash,kind,size,created,label,origin) VALUES(?,?,?,?,?,?)",
                   (h, "manifest", 3, 1.0, "proprietary", "worker:pc-1"))
    with pytest.raises(sqlite3.DatabaseError):
        w.conn.execute("INSERT INTO job_results(job_id, epoch, output_manifest_hash, accepted_at) "
                       "VALUES(?,?,?,?)", (JOB, 1, h, 1.0))
    with pytest.raises(sqlite3.DatabaseError):
        w.conn.execute("UPDATE job_leases SET state='ACCEPTED' WHERE job_id=?", (JOB,))   # not from RUNNING
    assert accepted_results(w.conn) == []


# ---------------------------------------------------------------- 5. coordinator restart

def test_restart_while_running_resumes_the_same_lease(world):
    w = world
    w.drive_to_running(wid="pc-1")
    w.advance(40_000)
    w.poll(JOB)
    before = w.lease(JOB)
    w.restart_coordinator(new_base=17)                   # a new process, an unrelated monotonic base
    after = w.lease(JOB)
    assert (after.state, after.epoch, after.worker_id, after.lease_nonce, after.attempt_no) == (
        before.state, before.epoch, before.worker_id, before.lease_nonce, before.attempt_no)
    assert after.deadline_ms == w.now() + CFG.ttl_ms     # a fresh ttl: the old deadline was memory only
    assert lease_row(w.conn, JOB) == ("RUNNING", 1, "pc-1", 1)
    w.advance(CFG.poll_interval_ms)
    assert w.poll(JOB) == "running"                      # the worker never noticed: same epoch continues
    run_to_done(w)
    assert_exactly_one_accepted(w.conn, JOB, 1, "pc-1")
    assert w.starts == Counter({("pc-1", JOB, 1): 1})


def test_restart_does_not_reuse_or_lower_an_epoch(world):
    w = world
    w.offer(JOB, "pc-1", drop="refused")                 # epoch 1 persisted before the send, then expired
    assert lease_row(w.conn, JOB)[:2] == ("EXPIRED", 1)
    w.restart_coordinator(new_base=3)
    assert w.lease(JOB).epoch == 1 and w.lease(JOB).state is State.EXPIRED
    w.advance(CFG.backoff_ms + CFG.poll_interval_ms)
    assert w.tick(JOB).lease.state is State.QUEUED
    w.offer(JOB, "mac-1")
    assert w.lease(JOB).epoch == 2
    with pytest.raises(sqlite3.DatabaseError):           # and the trigger backs it
        w.conn.execute("UPDATE job_leases SET epoch=1 WHERE job_id=?", (JOB,))


def test_crash_after_the_epoch_was_persisted_but_before_the_offer_was_sent(world):
    w = world
    w.n += 1
    w.apply(JOB, Event(Ev.PICK, w.now(), worker_id="pc-1", lease_nonce=sha("nonce", w.n)))
    assert lease_row(w.conn, JOB)[:2] == ("OFFERED", 1)  # persist_epoch ran first; nothing was sent
    w.restart_coordinator(new_base=5)
    assert w.lease(JOB).state is State.OFFERED_UNSURE    # every OFFERED row is suspect
    assert w.poll(JOB) == "unknown_job"                  # the worker never heard of it
    assert w.lease(JOB).state is State.QUEUED
    w.offer(JOB, "pc-1")
    assert w.lease(JOB).epoch == 2
    run_to_done(w)
    assert_exactly_one_accepted(w.conn, JOB, 2, "pc-1")
    assert w.starts == Counter({("pc-1", JOB, 2): 1})


def test_restart_while_collecting_fetches_and_accepts_once(world):
    w = world
    w.drive_to_running()
    w.poll(JOB)
    w.finish("pc-1")
    assert w.poll(JOB) == "done"
    w.restart_coordinator(new_base=999_999)
    assert w.lease(JOB).state is State.COLLECTING
    assert w.collect(JOB) == "accepted"
    assert_exactly_one_accepted(w.conn, JOB, 1, "pc-1")


def test_restart_after_acceptance_keeps_one_result_and_ignores_replays(world):
    w = world
    w.drive_to_running()
    run_to_done(w)
    w.restart_coordinator(new_base=0)
    assert w.lease(JOB).state is State.ACCEPTED
    step = w.apply(JOB, Event(Ev.RESULT_REPLY, w.now(), status="ok", epoch=1))
    assert step.actions == ("ack",)
    assert w.accept(JOB, 1, result_hash(JOB, 1, "pc-1")) is False
    assert_exactly_one_accepted(w.conn, JOB, 1, "pc-1")


def test_restart_while_the_worker_changed_underneath_expires_and_reruns(world):
    w = world
    w.drive_to_running()
    w.restart_coordinator(new_base=50)
    w.kill("pc-1")
    w.revive("pc-1")                                     # the worker restarted while the coordinator was down
    assert w.poll(JOB) == "unknown_job"
    assert w.lease(JOB).state is State.EXPIRED
    w.advance(CFG.backoff_ms + CFG.poll_interval_ms)
    w.tick(JOB)
    w.offer(JOB, "pc-1")
    run_to_done(w)
    assert_exactly_one_accepted(w.conn, JOB, 2, "pc-1")


def test_restart_with_a_worker_that_fenced_the_lease_expires_it(world):
    w = world
    w.drive_to_running()
    w.restart_coordinator(new_base=0)
    w.advance(CFG.ttl_ms + 1)                            # nobody polled: the worker self-fenced
    assert worker_step(w.w["pc-1"], WorkerEvent(WEv.TICK, w.wnow("pc-1"))).lease.state is WState.FENCED
    assert w.tick(JOB).lease.state is State.EXPIRED


def test_restart_with_a_queued_and_an_unoffered_job(tmp_path):
    w = World(tmp_path / "s.sqlite", jobs=("a", "b"))
    w.offer("a", "pc-1", drop="refused")
    w.advance(CFG.backoff_ms + CFG.poll_interval_ms)
    w.tick("a")
    assert lease_row(w.conn, "a")[:2] == ("QUEUED", 1)
    w.restart_coordinator(new_base=9)
    assert w.lease("a").state is State.QUEUED and w.lease("a").attempt_no == 2
    assert w.lease("b") == Lease("b")                    # never offered: no row, nothing lost, still queued
    for j, wid in (("a", "pc-1"), ("b", "mac-1")):
        w.offer(j, wid)
        run_to_done(w, j)
    assert accepted_results(w.conn) == [("a", 2, result_hash("a", 2, "pc-1")),
                                        ("b", 1, result_hash("b", 1, "mac-1"))]
    w.conn.close()


# ---------------------------------------------------------------- 6. a stale fencing epoch

def _expire_and_reoffer(w, first="pc-1", second="mac-1"):
    w.drive_to_running(wid=first)
    w.poll(JOB)
    w.finish(first)                                      # the old run finished, holds a result at epoch 1
    w.advance(CFG.ttl_ms)
    assert w.tick(JOB).lease.state is State.EXPIRED      # nobody collected it in time
    w.advance(CFG.backoff_ms + CFG.poll_interval_ms)
    w.tick(JOB)
    w.offer(JOB, second)
    assert w.lease(JOB).epoch == 2


def test_result_from_an_older_epoch_is_refused_and_the_newer_one_wins(world):
    w = world
    _expire_and_reoffer(w)
    stale = result_hash(JOB, 1, "pc-1")
    assert w.accept(JOB, 1, stale) is False              # arrives while epoch 2 runs
    assert accepted_results(w.conn) == []
    w.poll(JOB)
    w.finish("mac-1")
    w.poll(JOB)
    assert w.accept(JOB, 1, stale) is False              # and while epoch 2 is COLLECTING
    assert w.collect(JOB) == "accepted"
    assert w.accept(JOB, 1, stale) is False              # and after
    assert w.accept(JOB, 3, "d" * 64) is False           # a future epoch is no better
    assert_exactly_one_accepted(w.conn, JOB, 2, "mac-1")
    assert event_kinds(w.conn, JOB).count("result_rejected_stale") == 4


def test_old_epoch_replies_do_not_move_the_coordinator(world):
    w = world
    _expire_and_reoffer(w)
    before = w.lease(JOB)
    for kind, status in ((Ev.POLL_REPLY, "done"), (Ev.POLL_REPLY, "failed"), (Ev.POLL_REPLY, "fenced"),
                         (Ev.OFFER_REPLY, "accepted"), (Ev.OFFER_REPLY, "busy"), (Ev.RESULT_REPLY, "ok"),
                         (Ev.TRANSPORT_ERROR, "")):
        step = coordinator_step(before, Event(kind, w.now(), status=status, epoch=1), CFG)
        assert step.lease.state is before.state and step.lease.epoch == 2
        assert step.lease.deadline_ms == before.deadline_ms and step.actions == ()
    # a forged VERIFIED can only come from the coordinator itself; replies for epoch 3 are ignored too
    assert coordinator_step(before, Event(Ev.POLL_REPLY, w.now(), status="done", epoch=3), CFG).lease.state \
        is State.RUNNING


def test_worker_refuses_every_message_below_the_highest_epoch_it_saw(world):
    w = world
    w.drive_to_running(wid="pc-1")
    w.advance(CFG.ttl_ms)                                # pc-1 self-fences; the coordinator moves on
    w.tick(JOB)
    w.advance(CFG.backoff_ms + CFG.poll_interval_ms)
    w.tick(JOB)
    w.offer(JOB, "pc-1")                                 # the same worker, now at epoch 2
    assert w.lease(JOB).epoch == 2 and w.w["pc-1"].highest(JOB) == 2
    nonce1 = sha("nonce", 1)
    now = w.wnow("pc-1")
    for kind, reply in ((WEv.OFFER, "refused"), (WEv.POLL, "fenced"), (WEv.RESULT, "fenced"),
                        (WEv.RELEASE, "not_released")):
        ws = worker_step(w.w["pc-1"], WorkerEvent(kind, now, job_id=JOB, epoch=1, lease_nonce=nonce1,
                                                  ttl_ms=CFG.ttl_ms))
        assert ws.reply == reply and ws.lease.state is WState.RUNNING
        assert "start_job" not in ws.actions and "send_result" not in ws.actions
        assert ws.lease.epoch == 2 and ws.lease.lease_nonce == w.lease(JOB).lease_nonce
    assert w.starts == Counter({("pc-1", JOB, 1): 1, ("pc-1", JOB, 2): 1})


def test_worker_nonce_must_match_even_at_the_current_epoch(world):
    w = world
    w.drive_to_running()
    ws = worker_step(w.w["pc-1"], WorkerEvent(WEv.POLL, w.wnow("pc-1"), job_id=JOB, epoch=1,
                                              lease_nonce="00" * 32))
    assert ws.reply == "unknown_job" and ws.lease.deadline_ms == w.w["pc-1"].deadline_ms   # no renewal
    ws = worker_step(w.w["pc-1"], WorkerEvent(WEv.RESULT, w.wnow("pc-1"), job_id=JOB, epoch=1,
                                              lease_nonce="00" * 32))
    assert ws.reply == "unknown_job" and "send_result" not in ws.actions


def test_superseding_offer_stops_the_old_run_and_only_the_new_epoch_can_win(world):
    w = world
    w.drive_to_running(wid="pc-1")
    w.finish("pc-1")                                     # DONE at epoch 1
    # the coordinator unsure-offers again to the same worker at epoch 2 (e.g. after a restart race)
    L = w.lease(JOB)
    ws = worker_step(w.w["pc-1"], WorkerEvent(WEv.OFFER, w.wnow("pc-1"), job_id=JOB, epoch=2,
                                              lease_nonce=sha("nonce", 99), ttl_ms=CFG.ttl_ms))
    assert ws.reply == "accepted" and "stop_job" in ws.actions and "start_job" in ws.actions
    assert ws.lease.epoch == 2 and ws.lease.state is WState.RUNNING
    old = worker_step(ws.lease, WorkerEvent(WEv.RESULT, w.wnow("pc-1"), job_id=JOB, epoch=L.epoch,
                                            lease_nonce=L.lease_nonce))
    assert old.reply == "fenced" and "send_result" not in old.actions


# ---------------------------------------------------------------- 7. clock jumps (monotonic only)

def test_wall_clock_jumps_never_move_a_lease(world):
    w = world
    w.drive_to_running()
    w.advance(CFG.poll_interval_ms)
    w.poll(JOB)
    renewed = w.mono
    deadline = w.lease(JOB).deadline_ms
    w.wall -= 30 * 86_400                                # wall clock jumps back a month
    w.advance(CFG.ttl_ms - 1)
    assert w.tick(JOB).lease.state is State.RUNNING and w.lease(JOB).deadline_ms == deadline
    w.wall += 365 * 86_400                               # and forward a year, one ms before the deadline
    assert w.tick(JOB).lease.state is State.RUNNING
    w.advance(1)
    assert w.mono == renewed + CFG.ttl_ms
    w.wall -= 99 * 86_400
    assert w.tick(JOB).lease.state is State.EXPIRED      # expiry is exactly the monotonic deadline
    # wall values only reached the audit columns
    granted, last_poll = w.conn.execute("SELECT granted_at, last_poll_at FROM job_leases").fetchone()
    assert granted > 0 and last_poll > 0


def test_a_year_of_wall_time_in_a_second_of_monotonic_time_changes_nothing(world):
    w = world
    w.drive_to_running()
    w.wall += 365 * 86_400
    w.advance(1_000)
    assert w.poll(JOB) == "running"
    w.wall -= 2 * 365 * 86_400
    run_to_done(w)
    assert_exactly_one_accepted(w.conn, JOB, 1, "pc-1")
    ats = [r[0] for r in w.conn.execute("SELECT accepted_at FROM job_results")]
    assert len(ats) == 1                                 # accepted_at is just a wall value, whatever it is


def test_lease_logic_reads_no_clock_at_all(world, monkeypatch):
    """Both machines, the scheduler's store half and the worker slot, with every clock function booby-trapped."""
    w = world
    slot_mono = [0]

    def boom(*a, **k):
        raise AssertionError("a lease function read a real clock")

    with monkeypatch.context() as m:
        for name in ("time", "time_ns", "monotonic", "monotonic_ns", "perf_counter", "perf_counter_ns",
                     "process_time"):
            m.setattr(time, name, boom)
        w.drive_to_running()
        w.advance(CFG.poll_interval_ms)
        w.poll(JOB)
        w.finish("pc-1")
        w.poll(JOB)
        assert w.collect(JOB) == "accepted"
        slot = LeaseSlot(clock_ms=lambda: slot_mono[0])
        assert slot.apply(WEv.OFFER, job_id=JOB, epoch=1, lease_nonce="aa", ttl_ms=1_000).reply == "accepted"
        slot_mono[0] = 999
        assert slot.current() == (JOB, 1, "aa")
        slot_mono[0] = 1_999
        assert slot.current() is None                    # fenced by the injected clock alone
    assert_exactly_one_accepted(w.conn, JOB, 1, "pc-1")


@pytest.mark.parametrize("module", ["leases.py", "scheduler.py", "protocol.py"])
def test_lease_modules_do_not_import_a_clock(module):
    import hera.dhca
    tree = ast.parse((Path(hera.dhca.__file__).parent / module).read_text())
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            imported.add((node.module or "").split(".")[0])
    assert not imported & {"time", "datetime", "sched", "calendar"}


def test_monotonic_time_going_backward_is_refused_not_absorbed(world):
    w = world
    w.drive_to_running()
    w.advance(10_000)
    w.poll(JOB)
    L = w.lease(JOB)
    with pytest.raises(LeaseError):
        coordinator_step(L, Event(Ev.TICK, L.last_now_ms - 1), CFG)
    with pytest.raises(LeaseError):
        coordinator_step(L, Event(Ev.POLL_REPLY, L.last_now_ms - 1, status="running", epoch=1), CFG)
    wl = w.w["pc-1"]
    with pytest.raises(LeaseError):
        worker_step(wl, WorkerEvent(WEv.TICK, wl.last_now_ms - 1))
    assert w.lease(JOB) is L and w.w["pc-1"] is wl       # nothing changed
    ticks = [0]
    slot = LeaseSlot(clock_ms=lambda: ticks[0])
    ticks[0] = 5_000
    slot.apply(WEv.OFFER, job_id=JOB, epoch=1, lease_nonce="aa", ttl_ms=1_000)
    ticks[0] = 100                                       # a broken injected clock going backward
    with pytest.raises(LeaseError):
        slot.current()
    ticks[0] = 5_500
    assert slot.current() == (JOB, 1, "aa")              # the slot is intact and carries on
    with pytest.raises(LeaseError):
        coordinator_step(L, Event(Ev.TICK, 1.5), CFG)    # type(now) is int only: no float times


def test_worker_slot_fences_on_its_own_monotonic_clock_whatever_the_wall_does():
    mono, wall = [10_000], [1_700_000_000.0]
    slot = LeaseSlot(clock_ms=lambda: mono[0])
    assert slot.apply(WEv.OFFER, job_id=JOB, epoch=1, lease_nonce="aa", ttl_ms=90_000).reply == "accepted"
    token = (JOB, 1, "aa")
    wall[0] -= 10 * 86_400                               # wall jumps back: irrelevant
    mono[0] += 89_999
    assert slot.holds(token)
    wall[0] += 10 * 86_400
    wall[0] += 5 * 86_400                                # wall jumps forward: irrelevant
    assert slot.holds(token)
    assert slot.apply(WEv.POLL, job_id=JOB, epoch=1, lease_nonce="aa").reply == "running"   # renewed
    mono[0] += 89_999
    assert slot.finish(token, True) is True              # finished inside the renewed lease
    mono[0] += 1
    wall[0] -= 400 * 86_400
    assert slot.apply(WEv.RESULT, job_id=JOB, epoch=1, lease_nonce="aa").reply == "fenced"
    assert slot.lease.state is WState.FENCED


# ---------------------------------------------------------------- 8/9. property loop: nothing lost, never two

N_JOBS, N_CHAOS, N_HEAL = 5, 220, 600
OUTCOME_FAILED = "FAILED"


def progress(w, rng, job, chaos):
    """The natural next move for one job; in chaos the network drops things."""
    s = w.lease(job).state
    drop = lambda p: chaos and rng.random() < p                                   # noqa: E731
    if s is State.QUEUED:
        kind = rng.choices(["none", "request", "reply", "refused"], [70, 10, 10, 10])[0] if chaos else "none"
        w.offer(job, rng.choice(w.names), drop=kind)
    elif s in (State.RUNNING, State.OFFERED_UNSURE):
        w.poll(job, drop=drop(0.25))
    elif s is State.COLLECTING:
        w.collect(job, drop=drop(0.25))
    elif s not in TERMINAL:
        w.tick(job)


def chaos_step(w, rng, wrng, wall_jumps):
    if wall_jumps and wrng.random() < 0.15:              # separate stream: never changes the main draws
        w.wall += wrng.choice((-1, 1)) * wrng.randrange(1, 10 * 86_400)
    job = rng.choice(w.jobs)
    r = rng.random()
    if r < 0.45:
        progress(w, rng, job, chaos=True)
    elif r < 0.55:
        w.finish(rng.choice(w.names), ok=rng.random() < 0.9)
    elif r < 0.65:
        w.advance(rng.choice((1_000, 10_000, 31_000, 91_000, 300_000)))
    elif r < 0.72:
        w.tick(job)
    elif r < 0.78:
        w.kill(rng.choice(w.names))
    elif r < 0.84:
        dead = [x for x in w.names if not w.alive[x]]
        if dead:
            w.revive(rng.choice(dead))
    elif r < 0.88:
        w.restart_coordinator(new_base=rng.randrange(0, 10 ** 7))
    elif r < 0.94:                                       # a replayed result from an older epoch
        L = w.lease(job)
        if L.epoch > 1:
            old = rng.randrange(1, L.epoch)
            assert w.accept(job, old, result_hash(job, old, rng.choice(w.names))) is False
    else:                                                # a duplicate result for an accepted job
        L = w.lease(job)
        if L.state is State.ACCEPTED:
            assert w.accept(job, L.epoch, sha("dup", rng.random())) is False


def heal(w, rng):
    for x in w.names:
        if not w.alive[x]:
            w.revive(x)
    for _ in range(N_HEAL):
        if all(w.lease(j).state in TERMINAL for j in w.jobs):
            return
        for j in w.jobs:
            progress(w, rng, j, chaos=False)
        for x in w.names:
            if w.w[x].state is WState.RUNNING:
                w.finish(x)
        w.advance(31_000)
    raise AssertionError("jobs still not terminal after healing: "
                         + str({j: w.lease(j).state.value for j in w.jobs}))


def run_trial(seed, path, wall_jumps):
    rng, wrng = random.Random(seed), random.Random(seed * 7919 + 1)
    w = World(path, jobs=[f"j{seed}-{i}" for i in range(N_JOBS)])
    for _ in range(N_CHAOS):
        chaos_step(w, rng, wrng, wall_jumps)
    heal(w, rng)
    return w


def check_db(w):
    """DB-level: every job has exactly one accepted result or a terminal failure, never two."""
    c = w.conn
    assert rows(c, "SELECT job_id, count(*) FROM job_results GROUP BY job_id HAVING count(*) > 1") == []
    accepted_events = Counter()
    for (detail,) in c.execute("SELECT detail_json FROM task_events WHERE kind='result_accepted'"):
        accepted_events[json.loads(detail)["job_id"]] += 1
    assert all(n == 1 for n in accepted_events.values())
    for j in w.jobs:
        row = c.execute("SELECT state, epoch, worker_id, attempt_no FROM job_leases WHERE job_id=?", (j,)).fetchone()
        assert row is not None, f"{j}: lost, no lease row"
        state, epoch, wid, attempt = row
        res = accepted_results(c, j)
        if state == "ACCEPTED":
            assert res == [(j, epoch, result_hash(j, epoch, wid))] and accepted_events[j] == 1
        else:
            assert state == OUTCOME_FAILED and attempt == CFG.max_attempts, f"{j}: {state} attempt {attempt}"
            assert res == [] and accepted_events[j] == 0
    # nothing accepted for a job the coordinator does not call ACCEPTED, and nothing orphaned
    assert rows(c, "SELECT r.job_id FROM job_results r JOIN job_leases l USING(job_id) "
                   "WHERE l.state <> 'ACCEPTED' OR l.epoch <> r.epoch") == []
    assert rows(c, "SELECT job_id FROM job_results WHERE job_id NOT IN (SELECT job_id FROM job_leases)") == []
    # a run that was accepted ran at most once per (worker, epoch)
    assert all(n == 1 for n in w.starts.values())


@pytest.mark.parametrize("seed", range(24))
def test_seeded_failure_orders_lose_no_job_and_never_accept_twice(seed, tmp_path):
    w = run_trial(seed, tmp_path / f"t{seed}.sqlite", wall_jumps=False)
    check_db(w)
    w.conn.close()


def test_the_seeded_loop_reaches_both_outcomes_and_real_failures(tmp_path):
    accepted = failed = restarts = 0
    for seed in range(24):
        w = run_trial(seed, tmp_path / f"o{seed}.sqlite", wall_jumps=False)
        states = [w.lease(j).state for j in w.jobs]
        accepted += states.count(State.ACCEPTED)
        failed += states.count(State.FAILED)
        restarts += sum(1 for _, kind, _, _ in w.log if kind == "restart")
        w.conn.close()
    assert accepted > 0 and failed > 0 and restarts > 0   # the loop is not vacuous


@pytest.mark.parametrize("seed", [0, 5, 11, 17])
def test_outcomes_do_not_depend_on_the_wall_clock(seed, tmp_path):
    """Same seed, same failures, the wall clock jumping around in one run only: identical transitions."""
    a = run_trial(seed, tmp_path / "a.sqlite", wall_jumps=False)
    b = run_trial(seed, tmp_path / "b.sqlite", wall_jumps=True)
    assert a.wall != b.wall                              # the wall clocks really did diverge
    assert a.log == b.log and a.events == b.events and a.starts == b.starts
    assert accepted_results(a.conn) == accepted_results(b.conn)
    check_db(b)
    a.conn.close()
    b.conn.close()
