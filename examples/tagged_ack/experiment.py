"""Private local Elm ticket replay and scoring policy."""
from collections import deque
from dataclasses import dataclass


@dataclass(frozen=True)
class State:
    issued: int = 0
    awaiting: int = 0
    queue: tuple = ()


def step(state, event, case):
    issued, waiting, queue = state.issued, state.awaiting, state.queue
    if event == "issue" and not waiting and issued < 2:
        issued += 1
        waiting = issued
    elif event == "send" and waiting and len(queue) < 2:
        queue += (waiting,)
    elif event == "ack" and queue:
        if queue[0] == waiting or case == "E":
            waiting = 0
        queue = queue[1:]
    elif event == "restart" and case == "G":
        waiting = 0
    return State(issued, waiting, queue)


def edge(pair, event, case):
    actual = step(pair[0], event, case)
    reference = step(pair[1], event, None)
    mismatch = (actual.issued, actual.awaiting) != (reference.issued, reference.awaiting)
    return (actual, reference), mismatch


def search(case, events, cap):
    initial = (State(), State())
    work = deque([(initial, ())])
    seen = {initial}
    spent = 0
    while work:
        pair, prefix = work.popleft()
        for event in events:
            if spent + 2 > cap:
                return None, spent
            child, mismatch = edge(pair, event, case)
            spent += 2
            if mismatch:
                return prefix + (event,), spent
            if child not in seen:
                seen.add(child)
                work.append((child, prefix + (event,)))
    return None, spent


def replay(case, sequences, cap):
    cost = 2 * sum(map(len, sequences))
    if cost > cap:
        raise ValueError("replay exceeds assigned budget")
    hits = []
    for sequence in sequences:
        pair = (State(), State())
        first = None
        for i, event in enumerate(sequence, 1):
            pair, mismatch = edge(pair, event, case)
            if mismatch and first is None:
                first = i
        if first == len(sequence):
            hits.append(sequence)
    return hits, cost


def score(protocol, arm, answers=None):
    search_cap, review_cap = protocol["arms"][arm]
    if search_cap + review_cap != protocol["cap_per_case"]:
        raise ValueError("unequal arm budgets")
    if review_cap and answers is None:
        return {"status": "not_collected"}
    rows = {}
    for case in protocol["cases"]:
        witness, search_cost = search(case, protocol["events"], search_cap)
        proposals = answers[case] if review_cap else []
        hits, review_cost = replay(case, proposals, review_cap)
        rows[case] = dict(search_witness=witness, review_witnesses=hits,
                          control_claims=len(proposals) if case == "F" else 0,
                          transitions=search_cost + review_cost,
                          unused=search_cap + review_cap - search_cost - review_cost)
    return rows
