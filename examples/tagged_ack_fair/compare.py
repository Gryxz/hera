"""Validate and replay a saved synthetic receipt comparison offline."""
import argparse
from hashlib import sha256
import json
from pathlib import Path

from examples.pinned_edition.compare import load_arm
from examples.tagged_ack.experiment import replay, search

ROOT = Path(__file__).resolve().parent


def frozen():
    pins = {}
    for line in (ROOT / "freeze.sha256").read_text().splitlines():
        digest, name = line.split()
        if sha256((ROOT / name).read_bytes()).hexdigest() != digest:
            raise ValueError("frozen file changed")
        pins[name] = digest
    return json.loads((ROOT / "protocol.json").read_bytes()), pins


def validate_arm(path, variant, protocol, pins):
    answers = load_arm(path, variant, protocol, pins)
    if any(len(trace) > protocol["max_trace_events"]
           for proposals in answers.values() for trace in proposals):
        raise ValueError("trace too long")
    return answers


def scheduled(proposals, cap):
    remaining = cap
    selected = []
    for trace in proposals:
        cost = 2 * len(trace)
        if cost > remaining:
            break
        selected.append(trace)
        remaining -= cost
    return selected


def score(protocol, arm, answers=None):
    search_cap, replay_cap = protocol["arms"][arm]
    if search_cap + replay_cap != protocol["cap_per_case"]:
        raise ValueError("unequal arm allowance")
    if replay_cap and answers is None:
        return {"status": "not_collected"}
    rows = {}
    for case in protocol["cases"]:
        witness, search_cost = search(case, protocol["events"], search_cap)
        proposals = answers[case] if replay_cap else []
        selected = scheduled(proposals, replay_cap)
        hits, replay_cost = replay(case, selected, replay_cap)
        rows[case] = {
            "search_witness": witness,
            "search_transitions": search_cost,
            "replay_transitions": replay_cost,
            "deferred_traces": len(proposals) - len(selected),
            "review_status": (
                "not_applicable" if not replay_cap else
                "abstained" if not proposals else
                "verified" if hits else "unconfirmed"
            ),
            "verified_traces": hits,
            "control_claims": len(selected) if case == "F" else 0,
        }
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    variants = ("neutral", "adversarial")
    for variant in variants:
        parser.add_argument("--" + variant, type=Path)
    paths = vars(parser.parse_args())
    protocol, pins = frozen()
    answers = {variant: validate_arm(path, variant, protocol, pins)
               for variant, path in paths.items() if path}
    report = {"declared_transitions_per_case": protocol["cap_per_case"], "search": score(protocol, "search")}
    for variant in variants:
        report[variant] = {arm: score(protocol, arm, answers.get(variant))
                           for arm in ("review", "combined")}
    print(json.dumps(report, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
