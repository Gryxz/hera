"""DACP round and slot state machine (design section 4.7) as pure functions, in the style of `dhca/leases.py`.

A slot wraps one DHCA lease; it never replaces `leases.coordinator_step`. `step` reads no clock and draws no random
number: the caller passes monotonic time `now_ms` inside every event. It returns the new round, the actions the
caller must perform, in order, and the log kinds to record.

A late event for a terminal slot or round leaves the state unchanged. Events that only the caller can produce in the
wrong place (time going backward, an unknown slot, ASSIGN to a slot that is not OPEN, START twice) raise `RoundError`.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum


class RoundError(ValueError):
    """An event the state machine refuses (caller bug, or time going backward)."""


class SlotState(str, Enum):
    OPEN = "OPEN"
    LEASED = "LEASED"
    DELIVERED = "DELIVERED"
    SCREENED = "SCREENED"
    ACCEPTED = "ACCEPTED"
    REJECTED = "REJECTED"
    DROPPED = "DROPPED"


class RoundState(str, Enum):
    PLANNED = "PLANNED"
    TRAINING = "TRAINING"
    SCREENING = "SCREENING"
    AGGREGATED = "AGGREGATED"
    COMMITTED = "COMMITTED"
    ROLLED_BACK = "ROLLED_BACK"
    ABANDONED = "ABANDONED"


class REv(str, Enum):
    START = "start"
    ASSIGN = "assign"
    LEASE_ENDED = "lease_ended"     # status: accepted | failed | expired | blocked
    DELIVERED = "delivered"         # the delta is in the store with the exact size
    SCREEN = "screen"               # status: ok | reject
    PROBE = "probe"                 # status: ok | reject
    SPOT = "spot"                   # status: ok | reject
    TICK = "tick"
    EVAL1_DONE = "eval1_done"
    GATE = "gate"                   # status: ok | reject
    RESTART = "restart"


MAX_SLOT_ATTEMPTS = 2
_SLOT_DONE = frozenset({SlotState.ACCEPTED, SlotState.REJECTED, SlotState.DROPPED})
_ROUND_TERMINAL = frozenset({RoundState.COMMITTED, RoundState.ROLLED_BACK, RoundState.ABANDONED})
_NOT_WAITING = frozenset({SlotState.DELIVERED, SlotState.SCREENED, *_SLOT_DONE})   # nothing left to train


@dataclass(frozen=True)
class Slot:
    slot: int
    state: SlotState
    attempt: int = 0
    worker_id: str = ""
    lease_job_id: str = ""
    reason: str = ""
    excluded: tuple[str, ...] = ()


@dataclass(frozen=True)
class Round:
    round: int
    state: RoundState
    slots: tuple[Slot, ...]
    deadline_ms: int | None = None
    last_now_ms: int = 0


@dataclass(frozen=True)
class RoundEvent:
    kind: REv
    now_ms: int
    slot: int = -1
    worker_id: str = ""
    lease_job_id: str = ""
    status: str = ""
    reason: str = ""


@dataclass(frozen=True)
class RoundStep:
    round: Round
    actions: tuple[str, ...] = ()
    log: tuple[str, ...] = ()


def free_slots(round_: Round) -> list[int]:
    return sorted(s.slot for s in round_.slots if s.state == SlotState.OPEN)


def accepted(round_: Round) -> list[int]:
    return sorted(s.slot for s in round_.slots if s.state == SlotState.ACCEPTED)


def replaced(round_: Round) -> list[int]:
    """Slots the evaluator's own delta stands in for: ACCEPTED with `worker_id == "local"` (after a spot mismatch)."""
    return sorted(s.slot for s in round_.slots if s.state == SlotState.ACCEPTED and s.worker_id == "local")


def _with_slot(round_: Round, new: Slot) -> Round:
    return replace(round_, slots=tuple(new if s.slot == new.slot else s for s in round_.slots))


def _get(round_: Round, idx: int) -> Slot:
    for s in round_.slots:
        if s.slot == idx:
            return s
    raise RoundError("unknown slot")


def _result(round_: Round, now: int, actions: tuple[str, ...] = (), log: tuple[str, ...] = ()) -> RoundStep:
    return RoundStep(replace(round_, last_now_ms=now), actions, log)


def _maybe_screening(step_: RoundStep) -> RoundStep:
    """TRAINING -> SCREENING once no slot is OPEN or LEASED."""
    r = step_.round
    if r.state == RoundState.TRAINING and all(s.state in _NOT_WAITING for s in r.slots):
        return RoundStep(replace(r, state=RoundState.SCREENING), step_.actions + ("run_eval_1",), step_.log)
    return step_


def _rejects(ev: RoundEvent) -> bool:
    return ev.status == "reject"


def step(round_: Round, ev: RoundEvent, *, deadline_ms: int, min_accept: int, enforce: bool) -> RoundStep:
    """One event, one round. `deadline_ms` is the round's length (START sets the deadline `now + deadline_ms`)."""
    if round_.state in _ROUND_TERMINAL:
        return RoundStep(round_)
    now = ev.now_ms
    if ev.kind != REv.RESTART and now < round_.last_now_ms:          # a restart starts a new monotonic clock
        raise RoundError("time went backward")
    kind, state = ev.kind, round_.state

    if kind == REv.START:
        if state != RoundState.PLANNED:
            raise RoundError("round already started")
        r = replace(round_, state=RoundState.TRAINING, deadline_ms=now + deadline_ms)
        return _result(r, now, (), ("round_started",))

    if kind == REv.RESTART:
        n = sum(1 for s in round_.slots if s.state == SlotState.LEASED)
        if state == RoundState.TRAINING:                               # load_round returns no deadline: set it again
            round_ = replace(round_, deadline_ms=now + deadline_ms)
        return _result(round_, now, ("reload_lease",) * n)

    if kind == REv.TICK:
        if state == RoundState.TRAINING and round_.deadline_ms is not None and now >= round_.deadline_ms:
            actions, log, slots = [], [], []
            for s in round_.slots:
                if s.state == SlotState.LEASED:
                    actions.append("release")
                if s.state in (SlotState.OPEN, SlotState.LEASED):
                    log.append("slot_dropped")
                    s = replace(s, state=SlotState.DROPPED)
                slots.append(s)
            r = replace(round_, slots=tuple(slots), state=RoundState.SCREENING)
            return _result(r, now, (*actions, "run_eval_1"), tuple(log))
        return _result(round_, now)

    if kind == REv.EVAL1_DONE:
        if state != RoundState.SCREENING:
            return _result(round_, now)
        if any(s.state in (SlotState.DELIVERED, SlotState.SCREENED) for s in round_.slots):
            raise RoundError("slots still awaiting a verdict")
        if len(accepted(round_)) < min_accept:
            return _result(replace(round_, state=RoundState.ABANDONED), now, (), ("round_abandoned",))
        return _result(replace(round_, state=RoundState.AGGREGATED), now, ("aggregate", "run_eval_2"))

    if kind == REv.GATE:
        if state != RoundState.AGGREGATED:
            return _result(round_, now)
        if not _rejects(ev):
            return _result(replace(round_, state=RoundState.COMMITTED), now,
                           ("commit_checkpoint", "replicate"), ("round_committed",))
        if enforce:
            return _result(replace(round_, state=RoundState.ROLLED_BACK), now, (), ("round_rolled_back",))
        return _result(replace(round_, state=RoundState.COMMITTED), now,
                       ("commit_checkpoint", "replicate"), ("round_rolled_back_would", "round_committed"))

    # ---- the remaining events name a slot
    slot = _get(round_, ev.slot)
    if kind == REv.ASSIGN:
        if state != RoundState.TRAINING:
            raise RoundError("ASSIGN outside TRAINING")
        if slot.state != SlotState.OPEN:
            raise RoundError("ASSIGN to a slot that is not OPEN")
        if ev.worker_id in slot.excluded:
            raise RoundError("worker is excluded from this slot")
        new = replace(slot, state=SlotState.LEASED, attempt=slot.attempt + 1, worker_id=ev.worker_id,
                      lease_job_id=ev.lease_job_id, reason="")
        # `dispatch`: the caller now starts the lease it named in `lease_job_id` (design 4.7, first slot row)
        return _result(_with_slot(round_, new), now, ("dispatch",), ("slot_leased",))

    if state not in (RoundState.TRAINING, RoundState.SCREENING):
        return _result(round_, now)                                    # late slot event
    stale = kind == REv.LEASE_ENDED and ev.lease_job_id and ev.lease_job_id != slot.lease_job_id
    out = _slot_event(round_, slot, ev, enforce, stale)
    return _maybe_screening(out) if out.round.state == RoundState.TRAINING else out


def _slot_event(round_: Round, slot: Slot, ev: RoundEvent, enforce: bool, stale: bool) -> RoundStep:
    kind, now = ev.kind, ev.now_ms
    unchanged = _result(round_, now)

    def to(new_state: SlotState, actions=(), log=(), **kw) -> RoundStep:
        return _result(_with_slot(round_, replace(slot, state=new_state, **kw)), now, tuple(actions), tuple(log))

    if kind == REv.LEASE_ENDED:
        if slot.state != SlotState.LEASED or stale:
            return unchanged
        if ev.status == "accepted":
            return unchanged                                           # DELIVERED follows once the delta is stored
        if ev.status not in ("failed", "expired", "blocked"):
            raise RoundError("unknown lease status")
        excluded = slot.excluded + ((slot.worker_id,) if slot.worker_id not in slot.excluded else ())
        if slot.attempt < MAX_SLOT_ATTEMPTS:
            return to(SlotState.OPEN, (), ("slot_reopened",), excluded=excluded, reason=ev.status)
        return to(SlotState.DROPPED, (), ("slot_dropped",), excluded=excluded, reason=ev.status)

    if kind == REv.DELIVERED:
        if slot.state != SlotState.LEASED:
            return unchanged
        return to(SlotState.DELIVERED, ("screen",), ("slot_delivered",))

    if kind == REv.SCREEN:
        if slot.state != SlotState.DELIVERED:
            return unchanged
        if _rejects(ev):                                               # screening always rejects
            return to(SlotState.REJECTED, ("count_worker_fault",), ("slot_rejected",), reason=ev.reason)
        return to(SlotState.SCREENED, (), ("slot_screened",))

    if kind == REv.PROBE:
        if slot.state != SlotState.SCREENED:
            return unchanged
        if not _rejects(ev):
            return to(SlotState.ACCEPTED, (), ("slot_accepted",))
        if enforce:
            return to(SlotState.REJECTED, ("count_worker_fault",), ("slot_rejected",), reason=ev.reason)
        return to(SlotState.ACCEPTED, (), ("slot_rejected_would", "slot_accepted"), reason=ev.reason)

    if kind == REv.SPOT:
        if slot.state not in (SlotState.SCREENED, SlotState.ACCEPTED) or not _rejects(ev):
            return unchanged
        if enforce:
            # the worker's attempt is rejected by the caller (T24); the evaluator's delta takes the slot
            excluded = slot.excluded + ((slot.worker_id,) if slot.worker_id not in slot.excluded else ())
            return to(SlotState.ACCEPTED, ("count_worker_fault",), ("slot_replaced",), attempt=slot.attempt + 1,
                      worker_id="local", lease_job_id="", reason="spot", excluded=excluded)
        return _result(_with_slot(round_, replace(slot, reason=ev.reason)), now, (), ("slot_replaced_would",))

    raise RoundError("unknown event")
