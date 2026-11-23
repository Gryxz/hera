"""W4.1: the DHCA v2 section 4 lease table, coordinator side and worker self-fence side, table-driven."""
from __future__ import annotations

import random
from dataclasses import replace

import pytest

from hera.dhca.leases import (Ev, Event, Lease, LeaseConfig, LeaseError, State, WEv, WorkerEvent,
                              WorkerLease, WState, coordinator_step, worker_step)

CFG = LeaseConfig()
JOB = "0f8e2a1c-3b4d-4e5f-8a9b-0c1d2e3f4a5b"
OTHER = "9e8d7c6b-5a4f-4e3d-8c2b-1a0f9e8d7c6b"
N1, N2 = "11" * 32, "22" * 32
T0 = 1_000

QUEUED = Lease(JOB, epoch=1, last_now_ms=T0)
OFFERED = Lease(JOB, State.OFFERED, epoch=2, worker_id="pc-1", lease_nonce=N1,
                deadline_ms=T0 + CFG.ack_window_ms, last_now_ms=T0)
UNSURE = replace(OFFERED, state=State.OFFERED_UNSURE)
RUNNING = Lease(JOB, State.RUNNING, epoch=2, worker_id="pc-1", lease_nonce=N1,
                deadline_ms=T0 + CFG.ttl_ms, started_ms=T0, last_now_ms=T0)
COLLECTING = replace(RUNNING, state=State.COLLECTING)
RETRY_AT = T0 + CFG.backoff_ms + CFG.poll_interval_ms
FAILED_ATT = Lease(JOB, State.FAILED_ATTEMPT, epoch=2, worker_id="pc-1", lease_nonce=N1,
                   retry_at_ms=RETRY_AT, last_now_ms=T0)
EXPIRED = replace(FAILED_ATT, state=State.EXPIRED)
ACCEPTED = replace(RUNNING, state=State.ACCEPTED, deadline_ms=None)


def ev(kind, dt=0, **kw):
    return Event(kind, T0 + dt, **kw)


def reply(kind, status, dt=0, epoch=2):
    return Event(kind, T0 + dt, status=status, epoch=epoch)


# (spec row, name, start, event, next state, actions, log, field checks)
# Spec rows number the section 4 table top to bottom: 1 QUEUED/pick … 17 ACCEPTED/repeat.
COORD = [
    (1, "pick", QUEUED, ev(Ev.PICK, worker_id="pc-1", lease_nonce=N1), State.OFFERED,
     ("persist_epoch", "send_offer"), ("lease_offered",),
     {"epoch": 2, "worker_id": "pc-1", "lease_nonce": N1, "deadline_ms": T0 + CFG.ack_window_ms}),
    (2, "offer accepted", OFFERED, reply(Ev.OFFER_REPLY, "accepted", 5), State.RUNNING, (), ("lease_started",),
     {"deadline_ms": T0 + 5 + CFG.ttl_ms, "started_ms": T0 + 5}),
    (3, "offer busy", OFFERED, reply(Ev.OFFER_REPLY, "busy"), State.QUEUED, ("next_worker",),
     ("lease_declined",), {"epoch": 2, "worker_id": ""}),
    (3, "offer refused", OFFERED, reply(Ev.OFFER_REPLY, "refused"), State.QUEUED, ("next_worker",),
     ("lease_declined",), {}),
    (4, "offer may have arrived", OFFERED, ev(Ev.TRANSPORT_ERROR, 3, may_have_arrived=True),
     State.OFFERED_UNSURE, ("poll",), (), {"epoch": 2, "deadline_ms": T0 + 3 + CFG.ack_window_ms}),
    (4, "unsure: worker knows job", UNSURE, reply(Ev.POLL_REPLY, "running", 7), State.RUNNING, (),
     ("lease_started",), {"deadline_ms": T0 + 7 + CFG.ttl_ms}),
    (4, "unsure: unknown job", UNSURE, reply(Ev.POLL_REPLY, "unknown_job"), State.QUEUED, ("next_worker",),
     ("lease_declined",), {}),
    (4, "unsure: already done", UNSURE, reply(Ev.POLL_REPLY, "done"), State.COLLECTING, ("fetch_result",),
     (), {}),
    (4, "unsure: failed", UNSURE, reply(Ev.POLL_REPLY, "failed"), State.FAILED_ATTEMPT, (),
     ("attempt_failed",), {}),
    (4, "unsure: fenced", UNSURE, reply(Ev.POLL_REPLY, "fenced"), State.EXPIRED, (), ("lease_expired",), {}),
    (5, "ack window passes", OFFERED, ev(Ev.TICK, CFG.ack_window_ms), State.EXPIRED, (), ("lease_expired",),
     {"retry_at_ms": T0 + CFG.ack_window_ms + CFG.backoff_ms + CFG.poll_interval_ms}),
    (5, "ack window not yet", OFFERED, ev(Ev.TICK, CFG.ack_window_ms - 1), State.OFFERED, (), (), {}),
    (5, "unsure poll unanswered", UNSURE, ev(Ev.TICK, CFG.ack_window_ms), State.EXPIRED, (),
     ("lease_expired",), {}),
    (5, "offer surely not delivered", OFFERED, ev(Ev.TRANSPORT_ERROR, may_have_arrived=False), State.EXPIRED,
     (), ("lease_expired",), {}),
    (6, "poll running renews", RUNNING, reply(Ev.POLL_REPLY, "running", 30_000), State.RUNNING, (), (),
     {"deadline_ms": T0 + 30_000 + CFG.ttl_ms, "polls": 1, "started_ms": T0}),
    (6, "every 10th poll logged", replace(RUNNING, polls=9), reply(Ev.POLL_REPLY, "running", 1), State.RUNNING,
     (), ("lease_renewed",), {"polls": 10}),
    (6, "lost poll: no renewal", RUNNING, ev(Ev.TRANSPORT_ERROR, 30_000, may_have_arrived=True), State.RUNNING,
     (), (), {"deadline_ms": T0 + CFG.ttl_ms}),
    (6, "reply with another epoch ignored", RUNNING, reply(Ev.POLL_REPLY, "done", epoch=1), State.RUNNING, (),
     ("stale_reply",), {"deadline_ms": T0 + CFG.ttl_ms}),
    (6, "reply with a future epoch ignored", RUNNING, reply(Ev.POLL_REPLY, "running", 9, epoch=3),
     State.RUNNING, (), ("stale_reply",), {"deadline_ms": T0 + CFG.ttl_ms}),
    (7, "poll done", RUNNING, reply(Ev.POLL_REPLY, "done"), State.COLLECTING, ("fetch_result",), (), {}),
    (8, "poll failed", RUNNING, reply(Ev.POLL_REPLY, "failed"), State.FAILED_ATTEMPT, (), ("attempt_failed",),
     {"deadline_ms": None, "retry_at_ms": RETRY_AT}),
    (9, "poll fenced", RUNNING, reply(Ev.POLL_REPLY, "fenced"), State.EXPIRED, (), ("lease_expired",), {}),
    (9, "poll unknown job", RUNNING, reply(Ev.POLL_REPLY, "unknown_job"), State.EXPIRED, (), ("lease_expired",),
     {}),
    (10, "ttl passes without a poll", RUNNING, ev(Ev.TICK, CFG.ttl_ms), State.EXPIRED, ("send_release",),
     ("lease_expired",), {}),
    (10, "ttl not yet", RUNNING, ev(Ev.TICK, CFG.ttl_ms - 1), State.RUNNING, (), (), {}),
    (10, "max_lease_total passes", replace(RUNNING, deadline_ms=T0 + 10 * CFG.max_lease_total_ms),
     ev(Ev.TICK, CFG.max_lease_total_ms), State.EXPIRED, ("send_release",), ("lease_expired",), {}),
    (11, "verified and compare-and-set ok", COLLECTING, ev(Ev.VERIFIED, status="accepted"), State.ACCEPTED,
     ("send_release",), ("result_accepted",), {}),
    (12, "hash/size/schema mismatch", COLLECTING, ev(Ev.VERIFIED, status="mismatch"), State.FAILED_ATTEMPT,
     ("count_worker_fault",), ("result_rejected",), {}),
    (13, "compare-and-set changed 0 rows", COLLECTING, ev(Ev.VERIFIED, status="stale"), State.COLLECTING,
     ("keep_payload_hash",), ("result_rejected_stale",), {}),
    (14, "failed attempt retried after backoff", FAILED_ATT, ev(Ev.TICK, RETRY_AT - T0), State.QUEUED, (),
     ("job_requeued",), {"attempt_no": 2, "epoch": 2, "worker_id": ""}),
    (14, "expired retried after backoff", EXPIRED, ev(Ev.TICK, RETRY_AT - T0), State.QUEUED, (),
     ("job_requeued",), {"attempt_no": 2}),
    (14, "backoff not yet", FAILED_ATT, ev(Ev.TICK, RETRY_AT - T0 - 1), State.FAILED_ATTEMPT, (), (), {}),
    (15, "failed attempt exhausted", replace(FAILED_ATT, attempt_no=3), ev(Ev.TICK), State.FAILED, (),
     ("job_failed",), {}),
    (15, "expired exhausted", replace(EXPIRED, attempt_no=3), ev(Ev.TICK), State.FAILED, (), ("job_failed",), {}),
    (16, "budget while queued", QUEUED, ev(Ev.BUDGET), State.BUDGET_CENSORED, (), ("budget_censored",), {}),
    (16, "budget while offered", OFFERED, ev(Ev.BUDGET), State.BUDGET_CENSORED, ("send_release",),
     ("budget_censored",), {}),
    (16, "budget while unsure", UNSURE, ev(Ev.BUDGET), State.BUDGET_CENSORED, ("send_release",),
     ("budget_censored",), {}),
    (16, "budget while running", RUNNING, ev(Ev.BUDGET), State.BUDGET_CENSORED, ("send_release",),
     ("budget_censored",), {}),
    (16, "budget while collecting", COLLECTING, ev(Ev.BUDGET), State.BUDGET_CENSORED, ("send_release",),
     ("budget_censored",), {}),
    (16, "budget while waiting to retry", FAILED_ATT, ev(Ev.BUDGET), State.BUDGET_CENSORED, (),
     ("budget_censored",), {}),
    (17, "accepted: repeat verify", ACCEPTED, ev(Ev.VERIFIED, status="accepted"), State.ACCEPTED, ("ack",), (),
     {}),
    (17, "accepted: repeat poll reply", ACCEPTED, reply(Ev.POLL_REPLY, "done"), State.ACCEPTED, ("ack",), (), {}),
    (17, "accepted: tick", ACCEPTED, ev(Ev.TICK, 10 ** 9), State.ACCEPTED, (), (), {}),
    (17, "accepted: budget", ACCEPTED, ev(Ev.BUDGET), State.ACCEPTED, (), (), {}),
    (17, "accepted: restart", ACCEPTED, ev(Ev.RESTART), State.ACCEPTED, (), (), {}),
    # Crash rules (section 4 "Crashes"): every OFFERED/RUNNING row gets a fresh ttl and a poll.
    (0, "restart: offered becomes unsure", OFFERED, ev(Ev.RESTART, 50), State.OFFERED_UNSURE, ("poll",), (),
     {"deadline_ms": T0 + 50 + CFG.ttl_ms, "epoch": 2}),
    (0, "restart: running polled with fresh ttl", RUNNING, ev(Ev.RESTART, 50), State.RUNNING, ("poll",), (),
     {"deadline_ms": T0 + 50 + CFG.ttl_ms}),
    (0, "restart: collecting refetches", COLLECTING, ev(Ev.RESTART), State.COLLECTING, ("fetch_result",), (), {}),
    (0, "failed terminal", replace(FAILED_ATT, state=State.FAILED), reply(Ev.POLL_REPLY, "done"), State.FAILED,
     (), (), {}),
    (0, "censored terminal", replace(QUEUED, state=State.BUDGET_CENSORED), ev(Ev.TICK), State.BUDGET_CENSORED,
     (), (), {}),
    (0, "late offer reply after expiry", EXPIRED, reply(Ev.OFFER_REPLY, "accepted"), State.EXPIRED, (), (), {}),
    (0, "late poll reply while queued", QUEUED, reply(Ev.POLL_REPLY, "done", epoch=1), State.QUEUED, (), (), {}),
]


@pytest.mark.parametrize("row", COORD, ids=[f"{r[0]}-{r[1]}" for r in COORD])
def test_coordinator_transition(row):
    _, _, start, event, nxt, actions, log, checks = row
    step = coordinator_step(start, event, CFG)
    assert step.lease.state is nxt
    assert step.actions == actions and step.log == log
    for k, v in checks.items():
        assert getattr(step.lease, k) == v, k
    assert step.lease.last_now_ms == event.now_ms
    assert step.lease.epoch >= start.epoch


def test_every_spec_row_is_covered():
    assert {r[0] for r in COORD} - {0} == set(range(1, 18))


def test_persist_epoch_comes_before_send_offer():
    step = coordinator_step(QUEUED, ev(Ev.PICK, worker_id="pc-1", lease_nonce=N1))
    assert step.actions.index("persist_epoch") < step.actions.index("send_offer")


def test_backoff_doubles_per_attempt():
    l2 = replace(RUNNING, attempt_no=2)
    step = coordinator_step(l2, reply(Ev.POLL_REPLY, "failed", 100))
    assert step.lease.retry_at_ms == T0 + 100 + 2 * CFG.backoff_ms + CFG.poll_interval_ms


@pytest.mark.parametrize("start,event", [
    (RUNNING, ev(Ev.PICK, worker_id="pc-1", lease_nonce=N1)),
    (ACCEPTED, ev(Ev.PICK, worker_id="pc-1", lease_nonce=N1)),
    (QUEUED, ev(Ev.PICK, worker_id="", lease_nonce=N1)),
    (QUEUED, ev(Ev.PICK, worker_id="pc-1", lease_nonce="")),
    (RUNNING, ev(Ev.VERIFIED, status="accepted")),
    (COLLECTING, ev(Ev.VERIFIED, status="probably fine")),
    (OFFERED, reply(Ev.OFFER_REPLY, "maybe")),
    (RUNNING, reply(Ev.POLL_REPLY, "sleeping")),
    (RUNNING, Event(Ev.TICK, T0 - 1)),                  # monotonic time never goes backward
])
def test_coordinator_refuses(start, event):
    with pytest.raises(LeaseError):
        coordinator_step(start, event, CFG)


def test_pure_inputs_unchanged_and_repeatable():
    a = coordinator_step(RUNNING, reply(Ev.POLL_REPLY, "running", 10))
    b = coordinator_step(RUNNING, reply(Ev.POLL_REPLY, "running", 10))
    assert a == b and RUNNING.state is State.RUNNING and RUNNING.polls == 0


def test_epoch_never_goes_backward_and_one_accept_at_most():
    rng = random.Random(41)                            # seeded: invented event streams
    kinds = [Ev.PICK, Ev.OFFER_REPLY, Ev.TRANSPORT_ERROR, Ev.POLL_REPLY, Ev.TICK, Ev.VERIFIED, Ev.RESTART]
    statuses = {Ev.OFFER_REPLY: ["accepted", "busy", "refused"],
                Ev.POLL_REPLY: ["running", "done", "failed", "fenced", "unknown_job"],
                Ev.VERIFIED: ["accepted", "stale", "mismatch"]}
    for _ in range(300):
        lease, now, accepts = Lease(JOB), 0, 0
        for _ in range(60):
            now += rng.choice([0, 1, 1_000, 20_000, 100_000])
            k = rng.choice(kinds)
            e = Event(k, now, status=rng.choice(statuses.get(k, [""])), epoch=lease.epoch + rng.choice([-1, 0, 0, 1]),
                      worker_id="pc-1", lease_nonce=N1, may_have_arrived=rng.random() < 0.5)
            try:
                step = coordinator_step(lease, e, CFG)
            except LeaseError:
                continue
            assert step.lease.epoch >= lease.epoch
            if lease.state is not State.QUEUED:
                assert step.lease.epoch == lease.epoch          # only a pick bumps the epoch
            accepts += step.log.count("result_accepted")
            lease = step.lease
            if lease.state is State.FAILED_ATTEMPT or lease.state is State.EXPIRED:
                assert lease.deadline_ms is None
        assert accepts <= 1
        assert lease.attempt_no <= CFG.max_attempts


# ================================================================ worker side

W_RUN = WorkerLease(WState.RUNNING, JOB, 2, N1, CFG.ttl_ms, T0 + CFG.ttl_ms, ((JOB, 2),), T0)
W_DONE = replace(W_RUN, state=WState.DONE)
W_FAILED = replace(W_RUN, state=WState.FAILED)
W_FENCED = replace(W_RUN, state=WState.FENCED, deadline_ms=None)
W_IDLE_SEEN = WorkerLease(seen=((JOB, 2),), last_now_ms=T0)


def wev(kind, dt=0, job=JOB, epoch=2, nonce=N1, **kw):
    return WorkerEvent(kind, T0 + dt, job_id=job, epoch=epoch, lease_nonce=nonce, **kw)


TTL = CFG.ttl_ms
_STOP = ("stop_job", "discard_output")

# (name, start, event, next state, reply, actions, field checks)
WORKER = [
    ("offer accepted", WorkerLease(last_now_ms=T0), wev(WEv.OFFER, ttl_ms=TTL), WState.RUNNING, "accepted",
     ("start_job",), {"deadline_ms": T0 + TTL, "epoch": 2, "seen": ((JOB, 2),)}),
    ("offer while holding another job", W_RUN, wev(WEv.OFFER, job=OTHER, epoch=1, ttl_ms=TTL), WState.RUNNING,
     "busy", (), {"job_id": JOB}),
    ("offer for another job after own job fenced", W_FENCED, wev(WEv.OFFER, job=OTHER, epoch=1, ttl_ms=TTL),
     WState.RUNNING, "accepted", ("start_job",), {"job_id": OTHER, "seen": tuple(sorted(((JOB, 2), (OTHER, 1))))}),
    ("duplicate offer (coordinator unsure)", W_RUN, wev(WEv.OFFER, 10, ttl_ms=TTL), WState.RUNNING, "accepted",
     (), {"deadline_ms": T0 + TTL}),
    ("same epoch, other nonce", W_RUN, wev(WEv.OFFER, nonce=N2, ttl_ms=TTL), WState.RUNNING, "refused", (), {}),
    ("offer below highest epoch", W_IDLE_SEEN, wev(WEv.OFFER, epoch=1, ttl_ms=TTL), WState.IDLE, "refused", (),
     {}),
    ("duplicate offer after fencing", W_FENCED, wev(WEv.OFFER, ttl_ms=TTL), WState.FENCED, "refused", (), {}),
    ("higher epoch supersedes own run", W_RUN, wev(WEv.OFFER, epoch=3, nonce=N2, ttl_ms=TTL), WState.RUNNING,
     "accepted", _STOP + ("start_job",), {"epoch": 3, "lease_nonce": N2, "seen": ((JOB, 3),)}),
    ("poll renews", W_RUN, wev(WEv.POLL, 30_000), WState.RUNNING, "running", (),
     {"deadline_ms": T0 + 30_000 + TTL}),
    ("poll done", W_DONE, wev(WEv.POLL), WState.DONE, "done", (), {}),
    ("poll failed", W_FAILED, wev(WEv.POLL), WState.FAILED, "failed", (), {}),
    ("poll after ttl: self-fence first", W_RUN, wev(WEv.POLL, TTL), WState.FENCED, "fenced", _STOP, {}),
    ("poll lower epoch", W_RUN, wev(WEv.POLL, epoch=1), WState.RUNNING, "fenced", (),
     {"deadline_ms": T0 + TTL}),
    ("poll wrong nonce", W_RUN, wev(WEv.POLL, 10, nonce=N2), WState.RUNNING, "unknown_job", (),
     {"deadline_ms": T0 + TTL}),
    ("poll higher epoch never offered", W_RUN, wev(WEv.POLL, epoch=3), WState.RUNNING, "unknown_job", (), {}),
    ("poll unknown job", WorkerLease(last_now_ms=T0), wev(WEv.POLL, job=OTHER), WState.IDLE, "unknown_job", (),
     {}),
    ("poll fenced job", W_FENCED, wev(WEv.POLL), WState.FENCED, "fenced", (), {}),
    ("tick before ttl", W_RUN, wev(WEv.TICK, TTL - 1), WState.RUNNING, "", (), {}),
    ("tick at ttl: self-fence", W_RUN, wev(WEv.TICK, TTL), WState.FENCED, "", _STOP, {"deadline_ms": None}),
    ("tick at ttl after done: output discarded", W_DONE, wev(WEv.TICK, TTL), WState.FENCED, "", _STOP, {}),
    ("job finished ok", W_RUN, wev(WEv.FINISHED, 5, ok=True), WState.DONE, "", (), {}),
    ("job finished failing", W_RUN, wev(WEv.FINISHED, 5, ok=False), WState.FAILED, "", (), {}),
    ("job finished after ttl", W_RUN, wev(WEv.FINISHED, TTL, ok=True), WState.FENCED, "", _STOP, {}),
    ("job finished after fencing", W_FENCED, wev(WEv.FINISHED, ok=True), WState.FENCED, "", ("discard_output",),
     {}),
    ("result when done", W_DONE, wev(WEv.RESULT), WState.DONE, "ok", ("send_result",), {}),
    ("result while running", W_RUN, wev(WEv.RESULT), WState.RUNNING, "not_done", (), {}),
    ("result after ttl: no result emitted", W_DONE, wev(WEv.RESULT, TTL), WState.FENCED, "fenced", _STOP, {}),
    ("result lower epoch", W_DONE, wev(WEv.RESULT, epoch=1), WState.DONE, "fenced", (), {}),
    ("result wrong nonce", W_DONE, wev(WEv.RESULT, nonce=N2), WState.DONE, "unknown_job", (), {}),
    ("release while running", W_RUN, wev(WEv.RELEASE), WState.IDLE, "released",
     ("stop_job", "delete_workspace"), {"seen": ((JOB, 2),), "job_id": ""}),
    ("release when done", W_DONE, wev(WEv.RELEASE), WState.IDLE, "released", ("delete_workspace",), {}),
    ("release lower epoch", W_RUN, wev(WEv.RELEASE, epoch=1), WState.RUNNING, "not_released", (), {}),
    ("release wrong nonce", W_RUN, wev(WEv.RELEASE, nonce=N2), WState.RUNNING, "not_released", (), {}),
    ("restart: no leases held", W_RUN, wev(WEv.RESTART), WState.IDLE, "", ("delete_workspace",),
     {"seen": (), "job_id": ""}),
]


@pytest.mark.parametrize("row", WORKER, ids=[r[0] for r in WORKER])
def test_worker_transition(row):
    _, start, event, nxt, rep, actions, checks = row
    step = worker_step(start, event)
    assert step.lease.state is nxt
    assert step.reply == rep and step.actions == actions
    for k, v in checks.items():
        assert getattr(step.lease, k) == v, k
    assert step.lease.last_now_ms == event.now_ms


def test_worker_after_release_refuses_the_old_epoch():
    released = worker_step(W_RUN, wev(WEv.RELEASE)).lease
    assert worker_step(released, wev(WEv.POLL)).reply == "unknown_job"
    assert worker_step(released, wev(WEv.OFFER, epoch=1, ttl_ms=TTL)).reply == "refused"
    assert worker_step(released, wev(WEv.OFFER, epoch=3, nonce=N2, ttl_ms=TTL)).reply == "accepted"


@pytest.mark.parametrize("kind", list(WEv))
def test_worker_never_sends_a_result_past_its_deadline(kind):
    step = worker_step(W_DONE, wev(kind, TTL, ok=True, ttl_ms=TTL))
    assert "send_result" not in step.actions and step.reply != "ok"


@pytest.mark.parametrize("start,event", [
    (W_RUN, WorkerEvent(WEv.TICK, T0 - 1)),
    (WorkerLease(), wev(WEv.OFFER, ttl_ms=0)),
])
def test_worker_refuses(start, event):
    with pytest.raises(LeaseError):
        worker_step(start, event)


def test_partition_worker_fences_before_coordinator_reassigns():
    """Worker self-fences at ttl after its last poll; coordinator requeues only after ttl plus backoff and
    one poll interval, so the two runs never overlap."""
    last_poll = T0 + 30_000
    w = worker_step(W_RUN, wev(WEv.POLL, 30_000)).lease
    c = coordinator_step(RUNNING, reply(Ev.POLL_REPLY, "running", 30_000)).lease
    fence_at = last_poll + TTL
    assert worker_step(w, WorkerEvent(WEv.TICK, fence_at)).lease.state is WState.FENCED
    c = coordinator_step(c, Event(Ev.TICK, fence_at)).lease
    assert c.state is State.EXPIRED
    assert coordinator_step(c, Event(Ev.TICK, fence_at + CFG.poll_interval_ms - 1)).lease.state is State.EXPIRED
    requeued = coordinator_step(c, Event(Ev.TICK, c.retry_at_ms)).lease
    assert requeued.state is State.QUEUED and requeued.retry_at_ms is None
    offered = coordinator_step(requeued, Event(Ev.PICK, c.retry_at_ms, worker_id="pc-1", lease_nonce=N2)).lease
    assert offered.epoch == 3
