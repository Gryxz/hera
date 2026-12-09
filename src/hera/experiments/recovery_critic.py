"""Frozen synthetic recovery model and replay scoring. No HERA worker or transport is used."""
from itertools import combinations
from random import Random

CASES = "ABCDEFGH"
EVENTS = ("a", "b", "expire", "write", "restart", "ack_a", "ack_b")
BUDGET_PER_CASE = 2
MAX_LENGTH = 8


def observe(case, events):
    lease, pending, ledger = "a", None, []
    answer = None
    for event in events:
        answer = None
        if event in ("a", "b"):
            pending = event
        elif event == "expire":
            lease = "b"
        elif event == "restart":
            if case != "C":
                pending = None
            if case == "G":
                ledger.clear()
        elif event == "write":
            if pending is not None:
                eligible = pending == lease or case == "D"
                vacant = not ledger or (case == "B" and pending in ledger)
                if eligible and vacant:
                    ledger.append(pending)
            pending = None
        else:
            worker = event[-1]
            answer = (worker in ledger or (case == "F" and pending == worker)
                      or (case == "H" and bool(ledger)))
    return tuple(ledger), answer


def reference(events):
    owner, staged, committed = "a", None, None
    ack = None
    for event in events:
        ack = None
        if event in ("a", "b"):
            staged = event
        elif event == "write":
            if committed is None and staged == owner:
                committed = owner
            staged = None
        elif event == "restart":
            staged = None
        elif event == "expire":
            owner = "b"
        else:
            ack = committed == event[-1]
    return (() if committed is None else (committed,)), ack


def diverges(case, events, invariant):
    field = ("ledger", "ack").index(invariant)
    return observe(case, events)[field] != reference(events)[field]


def search_slots():
    """Same two pre-generated traces for every candidate. Search sees both observations."""
    rng = Random(1741)
    return [tuple(rng.choices(EVENTS, k=MAX_LENGTH)) for _ in range(BUDGET_PER_CASE)]


def minimize(case, events, invariant):
    """Shortest confirming ordered subsequence, for evidence only after scoring."""
    for length in range(1, len(events) + 1):
        for seq in combinations(events, length):
            if diverges(case, seq, invariant):
                return seq
    raise ValueError("unconfirmed trace")
