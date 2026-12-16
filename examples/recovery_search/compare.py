"""Run from the repository root with PYTHONPATH=src python3.12 examples/recovery_search/compare.py."""
from collections.abc import Callable, Iterable
import json
from time import perf_counter_ns

from hera.experiments import recovery_critic as frozen

BUDGET = 16


def lifecycle_paths() -> tuple[tuple[str, ...], ...]:
    staged = ("a",)
    durable = staged + ("write",)
    return (
        staged + ("ack_a",),
        staged + ("restart", "write"),
        durable + ("restart",),
        durable + ("ack_b",),
        durable + ("a", "write"),
        ("write",),
    )


def bounded_search(paths: Iterable[tuple[str, ...]], observe: Callable, reference: Callable) -> dict:
    spent = replays = 0
    first = None
    for trace in paths:
        cost = len(trace)
        if not 1 <= cost <= frozen.MAX_LENGTH or spent + cost > BUDGET:
            continue
        spent += cost
        replays += 1
        actual = observe(trace)
        expected = reference(trace)
        if first is None and actual != expected:
            first = dict(events=trace, observed=actual, expected=expected)
    return dict(candidate_transitions=spent, reference_transitions=spent, replays=replays, first=first)


def compare() -> dict:
    arms = {}
    for name, paths in (("original", frozen.search_slots()), ("lifecycle", lifecycle_paths())):
        start = perf_counter_ns()
        cases = {}
        for case in frozen.CASES:
            def observe(events):
                return frozen.observe(case, events)
            cases[case] = bounded_search(paths, observe, frozen.reference)
        arms[name] = dict(cases=cases, found=[key for key, row in cases.items() if row["first"]],
                          wall_ns=perf_counter_ns() - start)
    original, lifecycle = (set(arms[key]["found"]) for key in ("original", "lifecycle"))
    return dict(arms=arms, added=sorted(lifecycle-original), lost=sorted(original-lifecycle))


if __name__ == "__main__":
    print(json.dumps(compare(), indent=2))
