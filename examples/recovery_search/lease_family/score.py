"""Run from the checkout root with PYTHONPATH=src python3.12 -m examples.recovery_search.lease_family.score."""
from functools import partial
from itertools import combinations
import json

from examples.recovery_search.compare import bounded_search, lifecycle_paths
from hera.experiments.recovery_critic import search_slots
from .fixture import candidate, cases, reference


def minimize(channel, fault, events):
    calls = transitions = 0
    for length in range(1, len(events) + 1):
        for trace in combinations(events, length):
            calls += 1
            transitions += length
            actual = candidate(channel, fault, trace)
            expected = reference(channel, trace)
            if actual != expected:
                return dict(events=trace, observed=actual, expected=expected,
                            replay_pairs=calls, transitions_per_machine=transitions)
    raise ValueError("scored witness did not replay")


def score():
    arms = {}
    first = None
    for name, paths in (("original", search_slots()), ("lifecycle", lifecycle_paths())):
        rows = {}
        faults = set()
        for case, (channel, fault) in cases().items():
            row = bounded_search(paths, partial(candidate, channel, fault), partial(reference, channel))
            if row["first"]:
                if fault == "control":
                    raise ValueError("control disagreement")
                faults.add(fault)
                if first is None:
                    first = name, case, channel, fault, row["first"]["events"]
            rows[case] = dict(channel=channel, variant=fault, **row)
        arms[name] = dict(cases=rows, found=[k for k, v in rows.items() if v["first"]],
                          mechanisms=sorted(faults))
    witness = None
    if first:
        arm, case, channel, fault, events = first
        witness = dict(arm=arm, case=case, **minimize(channel, fault, events))
    return dict(arms=arms, verified_subsequence=witness)


if __name__ == "__main__":
    print(json.dumps(score(), indent=2))
