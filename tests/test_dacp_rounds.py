"""Round and slot state machine (ticket T09)."""
from dataclasses import replace

import pytest

from hera.dacp import rounds as RD
from hera.dacp.rounds import REv, Round, RoundError, RoundEvent, RoundState as RS, Slot, SlotState as SS

DL = 60_000


def ev(kind, now=1000, **kw):
    return RoundEvent(kind, now, **kw)


def rnd(state=RS.TRAINING, *slot_states, deadline=DL, last=0, per=None, **common):
    per = per or {}
    slots = tuple(Slot(i, s, **{**common, **per.get(i, {})}) for i, s in enumerate(slot_states))
    return Round(7, state, slots, deadline_ms=deadline, last_now_ms=last)


def step(r, e, *, deadline_ms=DL, min_accept=1, enforce=True):
    return RD.step(r, e, deadline_ms=deadline_ms, min_accept=min_accept, enforce=enforce)


def states(r):
    return [s.state for s in r.slots]


# ---------------------------------------------------------------- every row of both tables

# (name, round, event, enforce, next round state, next slot states, actions, log)
SLOT_ROWS = [
    ("open->leased", rnd(RS.TRAINING, SS.OPEN, SS.OPEN),
     ev(REv.ASSIGN, slot=0, worker_id="w1", lease_job_id="j1"), True,
     RS.TRAINING, [SS.LEASED, SS.OPEN], ("dispatch",), ("slot_leased",)),
    ("leased accepted, delta not yet in store", rnd(RS.TRAINING, SS.LEASED, SS.OPEN),
     ev(REv.LEASE_ENDED, slot=0, status="accepted"), True,
     RS.TRAINING, [SS.LEASED, SS.OPEN], (), ()),
    ("leased->delivered", rnd(RS.TRAINING, SS.LEASED, SS.OPEN),
     ev(REv.DELIVERED, slot=0), True,
     RS.TRAINING, [SS.DELIVERED, SS.OPEN], ("screen",), ("slot_delivered",)),
    ("leased failed, attempts left", rnd(RS.TRAINING, SS.LEASED, attempt=1, worker_id="w1"),
     ev(REv.LEASE_ENDED, slot=0, status="failed"), True,
     RS.TRAINING, [SS.OPEN], (), ("slot_reopened",)),
    ("leased blocked, attempts left", rnd(RS.TRAINING, SS.LEASED, attempt=1, worker_id="w1"),
     ev(REv.LEASE_ENDED, slot=0, status="blocked"), True,
     RS.TRAINING, [SS.OPEN], (), ("slot_reopened",)),
    ("leased expired, attempts left", rnd(RS.TRAINING, SS.LEASED, attempt=1, worker_id="w1"),
     ev(REv.LEASE_ENDED, slot=0, status="expired"), True,
     RS.TRAINING, [SS.OPEN], (), ("slot_reopened",)),
    ("leased failed, no attempts left (only slot: round moves on)", rnd(RS.TRAINING, SS.LEASED, attempt=2, worker_id="w2"),
     ev(REv.LEASE_ENDED, slot=0, status="failed"), True,
     RS.SCREENING, [SS.DROPPED], ("run_eval_1",), ("slot_dropped",)),
    ("delivered, screening ok", rnd(RS.TRAINING, SS.DELIVERED, SS.OPEN),
     ev(REv.SCREEN, slot=0, status="ok"), True,
     RS.TRAINING, [SS.SCREENED, SS.OPEN], (), ("slot_screened",)),
    ("delivered, screening reject", rnd(RS.TRAINING, SS.DELIVERED, SS.OPEN),
     ev(REv.SCREEN, slot=0, status="reject", reason="nan"), True,
     RS.TRAINING, [SS.REJECTED, SS.OPEN], ("count_worker_fault",), ("slot_rejected",)),
    ("delivered, screening reject also when enforce is off", rnd(RS.TRAINING, SS.DELIVERED, SS.OPEN),
     ev(REv.SCREEN, slot=0, status="reject", reason="nan"), False,
     RS.TRAINING, [SS.REJECTED, SS.OPEN], ("count_worker_fault",), ("slot_rejected",)),
    ("screened, probe ok", rnd(RS.SCREENING, SS.SCREENED),
     ev(REv.PROBE, slot=0, status="ok"), True,
     RS.SCREENING, [SS.ACCEPTED], (), ("slot_accepted",)),
    ("screened, probe reject, enforce", rnd(RS.SCREENING, SS.SCREENED),
     ev(REv.PROBE, slot=0, status="reject", reason="loss"), True,
     RS.SCREENING, [SS.REJECTED], ("count_worker_fault",), ("slot_rejected",)),
    ("screened, probe reject, calibration", rnd(RS.SCREENING, SS.SCREENED),
     ev(REv.PROBE, slot=0, status="reject", reason="loss"), False,
     RS.SCREENING, [SS.ACCEPTED], (), ("slot_rejected_would", "slot_accepted")),
    ("accepted, spot mismatch, enforce", rnd(RS.SCREENING, SS.ACCEPTED),
     ev(REv.SPOT, slot=0, status="reject", reason="l2"), True,
     RS.SCREENING, [SS.ACCEPTED], ("count_worker_fault",), ("slot_replaced",)),
    ("screened, spot mismatch, enforce", rnd(RS.SCREENING, SS.SCREENED),
     ev(REv.SPOT, slot=0, status="reject", reason="l2"), True,
     RS.SCREENING, [SS.ACCEPTED], ("count_worker_fault",), ("slot_replaced",)),
    ("accepted, spot mismatch, calibration", rnd(RS.SCREENING, SS.ACCEPTED),
     ev(REv.SPOT, slot=0, status="reject", reason="l2"), False,
     RS.SCREENING, [SS.ACCEPTED], (), ("slot_replaced_would",)),
    ("accepted, spot ok", rnd(RS.SCREENING, SS.ACCEPTED),
     ev(REv.SPOT, slot=0, status="ok"), True,
     RS.SCREENING, [SS.ACCEPTED], (), ()),
    ("terminal slot ignores events", rnd(RS.TRAINING, SS.ACCEPTED, SS.OPEN),
     ev(REv.DELIVERED, slot=0), True,
     RS.TRAINING, [SS.ACCEPTED, SS.OPEN], (), ()),
]

ROUND_ROWS = [
    ("planned->training", rnd(RS.PLANNED, SS.OPEN, deadline=None), ev(REv.START, now=500), True,
     RS.TRAINING, [SS.OPEN], (), ("round_started",)),
    ("training: every slot done -> screening", rnd(RS.TRAINING, SS.SCREENED, SS.DELIVERED, SS.DROPPED, SS.REJECTED),
     ev(REv.SCREEN, slot=1, status="ok"), True,
     RS.SCREENING, [SS.SCREENED, SS.SCREENED, SS.DROPPED, SS.REJECTED], ("run_eval_1",), ("slot_screened",)),
    ("training: a slot still open -> stays", rnd(RS.TRAINING, SS.SCREENED, SS.OPEN),
     ev(REv.TICK, now=2000), True,
     RS.TRAINING, [SS.SCREENED, SS.OPEN], (), ()),
    ("training: deadline", rnd(RS.TRAINING, SS.DELIVERED, SS.OPEN, SS.LEASED),
     ev(REv.TICK, now=DL), True,
     RS.SCREENING, [SS.DELIVERED, SS.DROPPED, SS.DROPPED], ("release", "run_eval_1"),
     ("slot_dropped", "slot_dropped")),
    ("screening: too few accepted -> abandoned", rnd(RS.SCREENING, SS.REJECTED, SS.DROPPED, SS.REJECTED),
     ev(REv.EVAL1_DONE), True,
     RS.ABANDONED, [SS.REJECTED, SS.DROPPED, SS.REJECTED], (), ("round_abandoned",)),
    ("screening: enough accepted -> aggregated", rnd(RS.SCREENING, SS.ACCEPTED, SS.REJECTED),
     ev(REv.EVAL1_DONE), True,
     RS.AGGREGATED, [SS.ACCEPTED, SS.REJECTED], ("aggregate", "run_eval_2"), ()),
    ("aggregated: gate pass", rnd(RS.AGGREGATED, SS.ACCEPTED), ev(REv.GATE, status="ok"), True,
     RS.COMMITTED, [SS.ACCEPTED], ("commit_checkpoint", "replicate"), ("round_committed",)),
    ("aggregated: gate fail, enforce", rnd(RS.AGGREGATED, SS.ACCEPTED), ev(REv.GATE, status="reject"), True,
     RS.ROLLED_BACK, [SS.ACCEPTED], (), ("round_rolled_back",)),
    ("aggregated: gate fail, calibration", rnd(RS.AGGREGATED, SS.ACCEPTED), ev(REv.GATE, status="reject"), False,
     RS.COMMITTED, [SS.ACCEPTED], ("commit_checkpoint", "replicate"), ("round_rolled_back_would", "round_committed")),
]


@pytest.mark.parametrize("name,r,e,enforce,nstate,nslots,actions,log", SLOT_ROWS + ROUND_ROWS,
                         ids=[row[0] for row in SLOT_ROWS + ROUND_ROWS])
def test_every_table_row(name, r, e, enforce, nstate, nslots, actions, log):
    s = step(r, e, enforce=enforce)
    assert s.round.state == nstate
    assert states(s.round) == nslots
    assert s.actions == actions
    assert s.log == log


def test_start_sets_the_deadline():
    s = step(rnd(RS.PLANNED, SS.OPEN, deadline=None), ev(REv.START, now=500))
    assert s.round.deadline_ms == 500 + DL and s.round.last_now_ms == 500


def test_assign_records_the_worker_and_counts_the_attempt():
    s = step(rnd(RS.TRAINING, SS.OPEN), ev(REv.ASSIGN, slot=0, worker_id="w1", lease_job_id="j1"))
    slot = s.round.slots[0]
    assert (slot.worker_id, slot.lease_job_id, slot.attempt) == ("w1", "j1", 1)
    assert RD.free_slots(s.round) == []


def test_reopen_then_drop():
    r = rnd(RS.TRAINING, SS.OPEN, SS.OPEN)
    r = step(r, ev(REv.ASSIGN, now=1, slot=0, worker_id="w1", lease_job_id="j1")).round
    s = step(r, ev(REv.LEASE_ENDED, now=2, slot=0, status="expired", lease_job_id="j1"))
    assert s.round.slots[0].state == SS.OPEN and s.round.slots[0].excluded == ("w1",)
    assert s.log == ("slot_reopened",) and RD.free_slots(s.round) == [0, 1]
    r = step(s.round, ev(REv.ASSIGN, now=3, slot=0, worker_id="w2", lease_job_id="j2")).round
    s = step(r, ev(REv.LEASE_ENDED, now=4, slot=0, status="expired", lease_job_id="j2"))
    assert s.round.slots[0].state == SS.DROPPED and "w1" in s.round.slots[0].excluded
    assert s.log == ("slot_dropped",)


def test_an_excluded_worker_cannot_be_assigned_again():
    r = rnd(RS.TRAINING, SS.OPEN, per={0: dict(excluded=("w1",))})
    with pytest.raises(RoundError):
        step(r, ev(REv.ASSIGN, slot=0, worker_id="w1", lease_job_id="j"))


def test_a_stale_lease_end_is_ignored():
    r = rnd(RS.TRAINING, SS.LEASED, SS.OPEN, per={0: dict(attempt=2, worker_id="w2", lease_job_id="new")})
    s = step(r, ev(REv.LEASE_ENDED, slot=0, status="failed", lease_job_id="old"))
    assert states(s.round) == [SS.LEASED, SS.OPEN] and s.actions == () and s.log == ()


def test_deadline_drops_leased_slots_and_releases_them():
    r = rnd(RS.TRAINING, SS.LEASED, SS.LEASED, SS.ACCEPTED)
    s = step(r, ev(REv.TICK, now=DL + 5))
    assert states(s.round) == [SS.DROPPED, SS.DROPPED, SS.ACCEPTED]
    assert s.actions == ("release", "release", "run_eval_1")
    assert s.log == ("slot_dropped", "slot_dropped") and s.round.state == RS.SCREENING


def test_min_accept():
    none = rnd(RS.SCREENING, SS.REJECTED, SS.DROPPED, SS.REJECTED)
    assert step(none, ev(REv.EVAL1_DONE), min_accept=1).round.state == RS.ABANDONED
    one = rnd(RS.SCREENING, SS.ACCEPTED, SS.DROPPED, SS.REJECTED)
    assert step(one, ev(REv.EVAL1_DONE), min_accept=1).round.state == RS.AGGREGATED
    assert step(one, ev(REv.EVAL1_DONE), min_accept=2).round.state == RS.ABANDONED


def test_calibration_mode_never_rejects_on_probe_or_gate_but_does_on_screen():
    r = rnd(RS.TRAINING, SS.DELIVERED, SS.SCREENED)
    assert step(r, ev(REv.SCREEN, slot=0, status="reject"), enforce=False).round.slots[0].state == SS.REJECTED
    assert step(r, ev(REv.PROBE, slot=1, status="reject"), enforce=False).round.slots[1].state == SS.ACCEPTED
    g = rnd(RS.AGGREGATED, SS.ACCEPTED)
    assert step(g, ev(REv.GATE, status="reject"), enforce=False).round.state == RS.COMMITTED


@pytest.mark.parametrize("start", [SS.ACCEPTED, SS.SCREENED])
def test_spot_mismatch_replaces_the_slot(start):
    r = rnd(RS.SCREENING, start, per={0: dict(attempt=1, worker_id="w1", lease_job_id="j1")})
    s = step(r, ev(REv.SPOT, slot=0, status="reject", reason="l2"))
    assert s.round.slots[0] == Slot(0, SS.ACCEPTED, attempt=2, worker_id="local", lease_job_id="", reason="spot",
                                    excluded=("w1",))
    assert s.actions == ("count_worker_fault",) and s.log == ("slot_replaced",)
    assert RD.accepted(s.round) == [0] and RD.replaced(s.round) == [0]


def test_replaced_lists_only_local_accepted_slots():
    r = rnd(RS.SCREENING, SS.ACCEPTED, SS.ACCEPTED, SS.REJECTED, per={0: dict(worker_id="local"),
                                                                        1: dict(worker_id="w1"),
                                                                        2: dict(worker_id="local")})
    assert RD.replaced(r) == [0]


def test_eval1_done_refuses_slots_without_a_verdict():
    for left in (SS.DELIVERED, SS.SCREENED):
        with pytest.raises(RoundError, match="slots still awaiting a verdict"):
            step(rnd(RS.SCREENING, SS.ACCEPTED, left), ev(REv.EVAL1_DONE))
    # outside SCREENING it stays a no-op
    r = rnd(RS.TRAINING, SS.DELIVERED)
    assert step(r, ev(REv.EVAL1_DONE)).round == replace(r, last_now_ms=1000)


def test_restart_gives_a_training_round_a_fresh_deadline():
    r = rnd(RS.TRAINING, SS.OPEN, SS.LEASED, deadline=None)
    s = step(r, ev(REv.RESTART, now=10), deadline_ms=60_000)
    assert s.round.deadline_ms == 60_010
    s = step(s.round, ev(REv.TICK, now=60_010), deadline_ms=60_000)
    assert states(s.round) == [SS.DROPPED, SS.DROPPED] and s.round.state == RS.SCREENING
    sc = rnd(RS.SCREENING, SS.ACCEPTED, deadline=None)
    assert step(sc, ev(REv.RESTART, now=10), deadline_ms=60_000).round.deadline_ms is None
    sc = rnd(RS.SCREENING, SS.ACCEPTED, deadline=123)
    assert step(sc, ev(REv.RESTART, now=10), deadline_ms=60_000).round.deadline_ms == 123


def test_restart_keeps_state_and_asks_to_reload_leases():
    r = rnd(RS.TRAINING, SS.LEASED, SS.OPEN, SS.LEASED, SS.DELIVERED)
    s = step(r, ev(REv.RESTART, now=5))
    assert s.round.state == RS.TRAINING and states(s.round) == states(r)
    assert s.actions == ("reload_lease", "reload_lease")


def test_restart_may_reset_the_monotonic_clock():
    r = rnd(RS.TRAINING, SS.OPEN, last=900_000)
    s = step(r, ev(REv.RESTART, now=10))
    assert s.round.last_now_ms == 10


@pytest.mark.parametrize("state", [RS.COMMITTED, RS.ROLLED_BACK, RS.ABANDONED])
def test_terminal_states_ignore_events(state):
    r = rnd(state, SS.OPEN, SS.LEASED)
    for kind in REv:
        s = step(r, ev(kind, slot=0, worker_id="w", lease_job_id="j", status="reject"))
        assert s.round == r and s.actions == () and s.log == ()


def test_time_backward_raises():
    r = rnd(RS.TRAINING, SS.OPEN, last=500)
    with pytest.raises(RoundError):
        step(r, ev(REv.TICK, now=499))
    assert step(r, ev(REv.TICK, now=500)).round.last_now_ms == 500


def test_unknown_slot_and_wrong_state_assign_raise():
    r = rnd(RS.TRAINING, SS.OPEN, SS.LEASED)
    with pytest.raises(RoundError):
        step(r, ev(REv.DELIVERED, slot=5))
    with pytest.raises(RoundError):
        step(r, ev(REv.ASSIGN, slot=-1, worker_id="w", lease_job_id="j"))
    with pytest.raises(RoundError):
        step(r, ev(REv.ASSIGN, slot=1, worker_id="w", lease_job_id="j"))          # not OPEN
    with pytest.raises(RoundError):
        step(rnd(RS.PLANNED, SS.OPEN), ev(REv.ASSIGN, slot=0, worker_id="w", lease_job_id="j"))
    with pytest.raises(RoundError):
        step(r, ev(REv.START))                                                    # already started


def test_helpers_and_purity():
    r = rnd(RS.TRAINING, SS.ACCEPTED, SS.OPEN, SS.ACCEPTED, SS.OPEN)
    assert RD.free_slots(r) == [1, 3] and RD.accepted(r) == [0, 2]
    before = replace(r)
    step(r, ev(REv.TICK, now=DL))
    assert r == before                                    # step never mutates its input


def test_a_whole_round_end_to_end():
    r = Round(0, RS.PLANNED, tuple(Slot(i, SS.OPEN) for i in range(2)))
    t = 0
    def go(kind, **kw):
        nonlocal r, t
        t += 1
        s = step(r, ev(kind, now=t, **kw), min_accept=1)
        r = s.round
        return s
    go(REv.START)
    for i in range(2):
        go(REv.ASSIGN, slot=i, worker_id=f"w{i}", lease_job_id=f"j{i}")
        go(REv.LEASE_ENDED, slot=i, status="accepted", lease_job_id=f"j{i}")
        go(REv.DELIVERED, slot=i)
        go(REv.SCREEN, slot=i, status="ok")
    assert r.state == RS.SCREENING
    go(REv.PROBE, slot=0, status="ok")
    go(REv.PROBE, slot=1, status="reject", reason="loss")
    s = go(REv.EVAL1_DONE)
    assert r.state == RS.AGGREGATED and s.actions == ("aggregate", "run_eval_2")
    s = go(REv.GATE, status="ok")
    assert r.state == RS.COMMITTED and RD.accepted(r) == [0]
