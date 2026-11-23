"""Job lease state machine (DHCA v2 section 4) as pure functions.

`coordinator_step` is the section 4 table, one job, coordinator side. `worker_step` is the worker's
side of the same lease: accept an offer, answer polls, and self-fence when no poll with the current
epoch arrives within `ttl` by its own monotonic clock.

Both are pure: the caller passes the current monotonic time `now_ms` (integer milliseconds) inside
every event, plus any random value (the `lease_nonce`); the functions read no clock, draw no random
number and do no I/O. They return the new state, the actions the caller must perform, in order, and
the `task_events` kinds to log. Persisting the bumped epoch is an action that comes *before* sending
the offer, so the fencing token never goes backward across a crash.

Only the coordinator judges time for acceptance; the worker's clock only ever makes it stop work.
Acceptance here is integrity only (epoch, schema, sizes, hashes), never a verdict.

Coordinator events that only HERA itself produces (`pick`, `verified`, `restart`) in a state that
does not expect them raise `LeaseError`: that is a bug in the caller. Replies and timer ticks that
arrive in a state that does not expect them (late, duplicated or stale) leave the state unchanged.

W4.1 review follow-up (W4.2): COLLECTING has its own deadline (one ttl from the `done` poll, and
`max_lease_total`) and expires on a tick past it or on a `result` reply `fenced` / `unknown_job` for the
current epoch; a TRANSPORT_ERROR naming an older epoch is ignored."""
from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum


class LeaseError(ValueError):
    """An event the state machine refuses (caller bug, or time going backward)."""


@dataclass(frozen=True)
class LeaseConfig:
    """Section 4 defaults, all unmeasured (open question 10)."""
    ttl_ms: int = 90_000
    poll_interval_ms: int = 30_000
    ack_window_ms: int = 15_000
    max_lease_total_ms: int = 30 * 60_000
    max_attempts: int = 3
    backoff_ms: int = 5_000              # doubles per attempt
    log_every_nth_poll: int = 10


# ================================================================ coordinator side

class State(str, Enum):
    QUEUED = "QUEUED"
    OFFERED = "OFFERED"
    OFFERED_UNSURE = "OFFERED_UNSURE"
    RUNNING = "RUNNING"
    COLLECTING = "COLLECTING"
    ACCEPTED = "ACCEPTED"
    FAILED_ATTEMPT = "FAILED_ATTEMPT"
    EXPIRED = "EXPIRED"
    FAILED = "FAILED"
    BUDGET_CENSORED = "BUDGET_CENSORED"


TERMINAL = frozenset({State.ACCEPTED, State.FAILED, State.BUDGET_CENSORED})
_HELD = frozenset({State.OFFERED, State.OFFERED_UNSURE, State.RUNNING, State.COLLECTING})


class Ev(str, Enum):
    PICK = "pick"                        # scheduler chose `worker_id`; event carries the fresh nonce
    OFFER_REPLY = "offer_reply"          # status: accepted | busy | refused
    TRANSPORT_ERROR = "transport_error"  # on offer or poll; `may_have_arrived`
    POLL_REPLY = "poll_reply"            # status: running | done | failed | fenced | unknown_job
    RESULT_REPLY = "result_reply"        # status: ok | not_done | fenced | unknown_job (COLLECTING only)
    TICK = "tick"                        # timers: ack window, ttl, max_lease_total, backoff
    VERIFIED = "verified"                # outcome: accepted (cas_rows == 1) | stale (0) | mismatch
    BUDGET = "budget"                    # the parent task hit a budget cap
    RESTART = "restart"                  # coordinator restarted; lease row read back from SQLite


@dataclass(frozen=True)
class Event:
    kind: Ev
    now_ms: int
    status: str = ""                     # reply status / verification outcome
    epoch: int = 0                       # epoch carried by a worker reply, or the epoch of the request a
                                         # TRANSPORT_ERROR is about (0: not stated, read as the current one)
    worker_id: str = ""                  # PICK only
    lease_nonce: str = ""                # PICK only
    may_have_arrived: bool = False       # TRANSPORT_ERROR only


@dataclass(frozen=True)
class Lease:
    """One job's lease as the coordinator holds it. `deadline_ms`, `started_ms` and `retry_at_ms`
    are monotonic and live in memory only; `epoch` is persisted."""
    job_id: str
    state: State = State.QUEUED
    epoch: int = 0
    attempt_no: int = 1
    worker_id: str = ""
    lease_nonce: str = ""
    deadline_ms: int | None = None
    started_ms: int | None = None
    retry_at_ms: int | None = None
    polls: int = 0
    last_now_ms: int = 0


@dataclass(frozen=True)
class Step:
    lease: Lease
    actions: tuple[str, ...] = ()
    log: tuple[str, ...] = ()


def _same(lease: Lease, now: int, log: tuple[str, ...] = (), actions: tuple[str, ...] = ()) -> Step:
    return Step(replace(lease, last_now_ms=now), actions, log)


def _retry_wait(cfg: LeaseConfig, attempt_no: int) -> int:
    """Backoff doubling from `backoff_ms`, plus one poll interval of margin (section 4)."""
    return cfg.backoff_ms * (2 ** (attempt_no - 1)) + cfg.poll_interval_ms


def _fail(lease: Lease, now: int, cfg: LeaseConfig, state: State, log: tuple[str, ...],
          actions: tuple[str, ...] = ()) -> Step:
    return Step(replace(lease, state=state, deadline_ms=None, started_ms=None, polls=0,
                        retry_at_ms=now + _retry_wait(cfg, lease.attempt_no), last_now_ms=now),
                actions, log)


def _running(lease: Lease, now: int, cfg: LeaseConfig, log: tuple[str, ...]) -> Step:
    return Step(replace(lease, state=State.RUNNING, deadline_ms=now + cfg.ttl_ms,
                        started_ms=now if lease.started_ms is None else lease.started_ms,
                        polls=0, last_now_ms=now), (), log)


def _collecting(lease: Lease, now: int, cfg: LeaseConfig) -> Step:
    """Enter COLLECTING with its own deadline: the worker renewed its lease on the poll that said `done`,
    so the result must be fetched within one ttl (and within `max_lease_total`) or the lease expires."""
    return Step(replace(lease, state=State.COLLECTING, deadline_ms=now + cfg.ttl_ms,
                        started_ms=now if lease.started_ms is None else lease.started_ms,
                        last_now_ms=now), ("fetch_result",), ())


def coordinator_step(lease: Lease, ev: Event, cfg: LeaseConfig = LeaseConfig()) -> Step:
    """Apply one event to one job's lease (section 4 state table)."""
    now, s = ev.now_ms, lease.state
    if type(now) is not int or now < lease.last_now_ms:
        raise LeaseError("monotonic time went backward")

    if s in TERMINAL:
        if ev.kind is Ev.PICK:
            raise LeaseError(f"pick in terminal state {s.value}")
        if s is State.ACCEPTED and ev.kind in (Ev.VERIFIED, Ev.OFFER_REPLY, Ev.POLL_REPLY, Ev.RESULT_REPLY):
            return _same(lease, now, actions=("ack",))   # repeats acknowledged idempotently
        return _same(lease, now)

    if ev.kind is Ev.BUDGET:                         # rule 7: censored, not a failure
        actions = ("send_release",) if s in _HELD else ()
        return Step(replace(lease, state=State.BUDGET_CENSORED, deadline_ms=None, retry_at_ms=None,
                            last_now_ms=now), actions, ("budget_censored",))

    if ev.kind is Ev.RESTART:                        # every OFFERED/RUNNING row is suspect
        if s in (State.OFFERED, State.OFFERED_UNSURE):
            return Step(replace(lease, state=State.OFFERED_UNSURE, deadline_ms=now + cfg.ttl_ms,
                                last_now_ms=now), ("poll",), ())
        if s is State.RUNNING:
            return Step(replace(lease, deadline_ms=now + cfg.ttl_ms, started_ms=now, polls=0,
                                last_now_ms=now), ("poll",), ())
        if s is State.COLLECTING:                    # fresh deadline: the old one was in memory only
            return Step(replace(lease, deadline_ms=now + cfg.ttl_ms, started_ms=now, last_now_ms=now),
                        ("fetch_result",), ())
        if s in (State.FAILED_ATTEMPT, State.EXPIRED):
            return Step(replace(lease, retry_at_ms=now + _retry_wait(cfg, lease.attempt_no),
                                last_now_ms=now), (), ())
        return _same(lease, now)

    if ev.kind is Ev.PICK:
        if s is not State.QUEUED:
            raise LeaseError(f"pick in state {s.value}")
        if not ev.worker_id or not ev.lease_nonce:
            raise LeaseError("pick needs worker_id and lease_nonce")
        return Step(replace(lease, state=State.OFFERED, epoch=lease.epoch + 1, worker_id=ev.worker_id,
                            lease_nonce=ev.lease_nonce, deadline_ms=now + cfg.ack_window_ms,
                            started_ms=None, retry_at_ms=None, polls=0, last_now_ms=now),
                    ("persist_epoch", "send_offer"), ("lease_offered",))

    if ev.kind is Ev.VERIFIED:
        if s is not State.COLLECTING:
            raise LeaseError(f"verified in state {s.value}")
        if ev.status == "accepted":
            return Step(replace(lease, state=State.ACCEPTED, deadline_ms=None, last_now_ms=now),
                        ("send_release",), ("result_accepted",))
        if ev.status == "stale":                    # compare-and-set changed 0 rows
            return _same(lease, now, ("result_rejected_stale",), ("keep_payload_hash",))
        if ev.status == "mismatch":                 # hash/size/schema mismatch or oversize
            return _fail(lease, now, cfg, State.FAILED_ATTEMPT, ("result_rejected",),
                         ("count_worker_fault",))
        raise LeaseError("unknown verification outcome")

    if ev.kind is Ev.TICK:
        if s in (State.OFFERED, State.OFFERED_UNSURE) and now >= lease.deadline_ms:
            return _fail(lease, now, cfg, State.EXPIRED, ("lease_expired",))
        if s in (State.RUNNING, State.COLLECTING) and (
                lease.deadline_ms is None or lease.started_ms is None or now >= lease.deadline_ms
                or now >= lease.started_ms + cfg.max_lease_total_ms):
            return _fail(lease, now, cfg, State.EXPIRED, ("lease_expired",), ("send_release",))
        if s in (State.FAILED_ATTEMPT, State.EXPIRED):
            if lease.attempt_no >= cfg.max_attempts:
                return Step(replace(lease, state=State.FAILED, retry_at_ms=None, last_now_ms=now),
                            (), ("job_failed",))
            if now >= lease.retry_at_ms:
                return Step(replace(lease, state=State.QUEUED, attempt_no=lease.attempt_no + 1,
                                    worker_id="", lease_nonce="", retry_at_ms=None, last_now_ms=now),
                            (), ("job_requeued",))
        return _same(lease, now)

    # ---- worker replies and transport outcomes: only for the current epoch
    if ev.kind is Ev.TRANSPORT_ERROR:
        if ev.epoch and ev.epoch != lease.epoch:     # about an older (superseded) request: ignored
            return _same(lease, now)
        if s is State.OFFERED:
            if ev.may_have_arrived:
                return Step(replace(lease, state=State.OFFERED_UNSURE, deadline_ms=now + cfg.ack_window_ms,
                                    last_now_ms=now), ("poll",), ())
            return _fail(lease, now, cfg, State.EXPIRED, ("lease_expired",))   # surely not delivered
        return _same(lease, now)                     # a lost poll is just not a successful poll

    if ev.epoch != lease.epoch:                      # stale or forged reply: ignored
        return _same(lease, now, ("stale_reply",) if s in _HELD else ())

    if ev.kind is Ev.OFFER_REPLY and s is State.OFFERED:
        if ev.status == "accepted":
            return _running(lease, now, cfg, ("lease_started",))
        if ev.status in ("busy", "refused"):
            return Step(replace(lease, state=State.QUEUED, worker_id="", lease_nonce="",
                                deadline_ms=None, last_now_ms=now), ("next_worker",), ("lease_declined",))
        raise LeaseError("unknown offer reply status")

    if ev.kind is Ev.POLL_REPLY and s is State.OFFERED_UNSURE:
        if ev.status == "running":                   # worker knows the job
            return _running(lease, now, cfg, ("lease_started",))
        if ev.status == "unknown_job":               # the offer never arrived
            return Step(replace(lease, state=State.QUEUED, worker_id="", lease_nonce="",
                                deadline_ms=None, last_now_ms=now), ("next_worker",), ("lease_declined",))
        if ev.status == "done":
            return _collecting(lease, now, cfg)
        if ev.status == "failed":
            return _fail(lease, now, cfg, State.FAILED_ATTEMPT, ("attempt_failed",))
        if ev.status == "fenced":
            return _fail(lease, now, cfg, State.EXPIRED, ("lease_expired",))
        raise LeaseError("unknown poll reply status")

    if ev.kind is Ev.POLL_REPLY and s is State.RUNNING:
        if ev.status == "running":
            polls = lease.polls + 1
            log = ("lease_renewed",) if polls % cfg.log_every_nth_poll == 0 else ()
            return Step(replace(lease, deadline_ms=now + cfg.ttl_ms, polls=polls, last_now_ms=now), (), log)
        if ev.status == "done":
            return _collecting(lease, now, cfg)
        if ev.status == "failed":
            return _fail(lease, now, cfg, State.FAILED_ATTEMPT, ("attempt_failed",))
        if ev.status in ("fenced", "unknown_job"):
            return _fail(lease, now, cfg, State.EXPIRED, ("lease_expired",))
        raise LeaseError("unknown poll reply status")

    if ev.kind is Ev.RESULT_REPLY and s is State.COLLECTING:
        if ev.status in ("fenced", "unknown_job"):   # the worker stopped or lost the output: no result
            return _fail(lease, now, cfg, State.EXPIRED, ("lease_expired",))
        if ev.status in ("ok", "not_done"):          # verification follows (VERIFIED); a tick backs it up
            return _same(lease, now)
        raise LeaseError("unknown result reply status")

    return _same(lease, now)                         # a reply this state does not expect


# ================================================================ worker side (self-fence)

class WState(str, Enum):
    IDLE = "IDLE"
    RUNNING = "RUNNING"
    DONE = "DONE"
    FAILED = "FAILED"
    FENCED = "FENCED"


class WEv(str, Enum):
    OFFER = "offer"
    POLL = "poll"
    RESULT = "result"
    RELEASE = "release"
    FINISHED = "finished"                # local runtime finished the job; `ok`
    TICK = "tick"
    RESTART = "restart"                  # worker program restarted


@dataclass(frozen=True)
class WorkerEvent:
    kind: WEv
    now_ms: int
    job_id: str = ""
    epoch: int = 0
    lease_nonce: str = ""
    ttl_ms: int = 0                      # OFFER only
    ok: bool = False                     # FINISHED only


@dataclass(frozen=True)
class WorkerLease:
    """The worker's single job slot (max_concurrent 1) plus the highest epoch seen per job."""
    state: WState = WState.IDLE
    job_id: str = ""
    epoch: int = 0
    lease_nonce: str = ""
    ttl_ms: int = 0
    deadline_ms: int | None = None
    seen: tuple[tuple[str, int], ...] = ()
    last_now_ms: int = 0

    def highest(self, job_id: str) -> int:
        return dict(self.seen).get(job_id, 0)


@dataclass(frozen=True)
class WorkerStep:
    lease: WorkerLease
    reply: str = ""                      # reply status the worker sends, "" for local events
    actions: tuple[str, ...] = ()


def _seen(w: WorkerLease, job_id: str, epoch: int) -> tuple[tuple[str, int], ...]:
    d = dict(w.seen)
    d[job_id] = max(epoch, d.get(job_id, 0))
    return tuple(sorted(d.items()))


_STOP = ("stop_job", "discard_output")


def _self_fence(w: WorkerLease, now: int) -> tuple[WorkerLease, tuple[str, ...]]:
    """Fence when the lease ran out by the worker's own clock: no result is ever emitted."""
    if w.state in (WState.RUNNING, WState.DONE, WState.FAILED) and now >= w.deadline_ms:
        return replace(w, state=WState.FENCED, deadline_ms=None, last_now_ms=now), _STOP
    return replace(w, last_now_ms=now), ()


def worker_step(w: WorkerLease, ev: WorkerEvent) -> WorkerStep:
    """Apply one event to the worker's lease slot."""
    now = ev.now_ms
    if type(now) is not int or now < w.last_now_ms:
        raise LeaseError("monotonic time went backward")
    if ev.kind is WEv.RESTART:                       # no leases held; disposable workspace deleted
        return WorkerStep(WorkerLease(last_now_ms=now), "", ("delete_workspace",))

    w, fence = _self_fence(w, now)
    if ev.kind is WEv.TICK:
        return WorkerStep(w, "", fence)

    if ev.kind is WEv.FINISHED:
        if w.state is not WState.RUNNING:            # fenced meanwhile: output already discarded
            return WorkerStep(w, "", fence + (("discard_output",) if not fence else ()))
        return WorkerStep(replace(w, state=WState.DONE if ev.ok else WState.FAILED), "", fence)

    mine = (w.state is not WState.IDLE and ev.job_id == w.job_id)
    if ev.epoch < w.highest(ev.job_id):              # lower than highest seen for the job: refused
        reply = {WEv.OFFER: "refused", WEv.POLL: "fenced", WEv.RESULT: "fenced",
                 WEv.RELEASE: "not_released"}[ev.kind]
        return WorkerStep(w, reply, fence)

    if ev.kind is WEv.OFFER:
        if ev.ttl_ms <= 0:
            raise LeaseError("offer needs a positive ttl")
        if mine and ev.epoch == w.epoch:
            if ev.lease_nonce != w.lease_nonce:
                return WorkerStep(w, "refused", fence)
            # duplicate of the offer being served (coordinator unsure): idempotent
            return WorkerStep(w, "accepted" if w.state is not WState.FENCED else "refused", fence)
        actions = fence
        if mine and ev.epoch > w.epoch and w.state is not WState.FENCED:
            actions += _STOP                         # superseded by the coordinator: stop old run
        elif w.state in (WState.RUNNING, WState.DONE, WState.FAILED):
            return WorkerStep(w, "busy", fence)      # holding another job's lease
        new = replace(w, state=WState.RUNNING, job_id=ev.job_id, epoch=ev.epoch,
                      lease_nonce=ev.lease_nonce, ttl_ms=ev.ttl_ms, deadline_ms=now + ev.ttl_ms,
                      seen=_seen(w, ev.job_id, ev.epoch))
        return WorkerStep(new, "accepted", actions + ("start_job",))

    current = mine and ev.epoch == w.epoch and ev.lease_nonce == w.lease_nonce
    if ev.kind is WEv.POLL:
        if not current:
            return WorkerStep(w, "unknown_job", fence)
        if w.state is WState.FENCED:
            return WorkerStep(w, "fenced", fence)
        w = replace(w, deadline_ms=now + w.ttl_ms)   # a poll with the current epoch renews
        return WorkerStep(w, {WState.RUNNING: "running", WState.DONE: "done",
                              WState.FAILED: "failed"}[w.state], fence)

    if ev.kind is WEv.RESULT:
        if not current:
            return WorkerStep(w, "unknown_job", fence)
        if w.state is WState.FENCED:
            return WorkerStep(w, "fenced", fence)
        if w.state is not WState.DONE:
            return WorkerStep(w, "not_done", fence)
        return WorkerStep(w, "ok", fence + ("send_result",))

    if ev.kind is WEv.RELEASE:
        if not current:
            return WorkerStep(w, "not_released", fence)
        actions = fence + (("stop_job",) if w.state is WState.RUNNING else ()) + ("delete_workspace",)
        return WorkerStep(WorkerLease(seen=w.seen, last_now_ms=now), "released", actions)

    raise LeaseError("unknown worker event")
