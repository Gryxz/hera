"""Local deterministic coordinator and reference for an invented document exercise."""
from collections import deque
from dataclasses import dataclass, replace


@dataclass(frozen=True)
class State:
    head: int = 0
    owner: int = 1
    staged: int = 0
    pending: int = 0
    recover: bool = False
    journal: tuple[int, ...] = ()


def step(state, event, case):
    receipt = 0
    if event == "stage" and len(state.journal) + 1 == state.owner:
        state = replace(state, staged=state.owner)
    elif event == "commit" and state.staged:
        edition = state.staged
        state = replace(state, head=edition, staged=0, pending=edition, journal=state.journal + (edition,))
    elif event == "ack":
        receipt = state.pending
        state = replace(state, pending=0)
    elif event == "restart":
        state = replace(state, staged=0, pending=0, recover=state.recover or state.pending == 1)
    elif event == "handoff" and state.journal and state.owner == 1:
        state = replace(state, owner=2, staged=0)
    elif event == "retry" and state.journal:
        head = 1 if case == "Q" and state.recover and state.owner == 2 else state.head
        state = replace(state, head=head, pending=1, recover=False)
    return state, (state.head, receipt)


def paired(pair, event, case):
    candidate, observed = step(pair[0], event, case)
    reference, expected = step(pair[1], event, None)
    return (candidate, reference), observed != expected


def search(case, events, cap):
    initial = State(), State()
    queue = deque([(initial, ())])
    seen = {initial}
    spent = 0
    while queue:
        pair, prefix = queue.popleft()
        for event in events:
            if spent + 2 > cap:
                return None, spent
            child, differs = paired(pair, event, case)
            spent += 2
            if differs:
                return prefix + (event,), spent
            if child not in seen:
                seen.add(child)
                queue.append((child, prefix + (event,)))
    return None, spent


def replay(case, traces):
    findings = []
    for trace in traces:
        pair = State(), State()
        first = None
        for index, event in enumerate(trace, 1):
            pair, differs = paired(pair, event, case)
            if differs and first is None:
                first = index
        if first == len(trace):
            findings.append(trace)
    return findings, 2 * sum(map(len, traces))
