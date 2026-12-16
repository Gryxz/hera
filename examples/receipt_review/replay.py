"""Offline validation and replay of printer claims. No model clients are imported."""
import argparse
import json
import os
from pathlib import Path
import tempfile

from hera.experiments.recovery_replay import read_small, unique, reject_constant
from .model import CASES, CONTROLS, EVENTS, PROBE, observations


def parse(data):
    try:
        value = json.loads(data.decode(), object_pairs_hook=unique, parse_constant=reject_constant)
    except (ValueError, RecursionError):
        raise ValueError("invalid JSON") from None
    if not isinstance(value, dict) or set(value) != set(CASES):
        raise ValueError("unexpected case set")
    for claim in value.values():
        if claim is None:
            continue
        if not isinstance(claim, dict) or set(claim) != {"events", "invariant"}:
            raise ValueError("invalid claim shape")
        events = claim["events"]
        if (claim["invariant"] not in ("ticket", "receipt") or not isinstance(events, list)
                or not 1 <= len(events) <= 8 or any(e not in EVENTS for e in events)):
            raise ValueError("invalid claim vocabulary")
    return value


def install(source, directory, reviewer):
    raw = read_small(source)
    checked = parse(raw)
    directory.mkdir(parents=True, exist_ok=True)
    dest = directory / (reviewer + ".json")
    with tempfile.NamedTemporaryFile(dir=directory) as tmp:
        tmp.write(json.dumps(checked, sort_keys=True, separators=(",", ":")).encode() + b"\n")
        tmp.flush()
        os.fsync(tmp.fileno())
        try:
            os.link(tmp.name, dest)
        except FileExistsError:
            if parse(read_small(dest)) != checked:
                raise ValueError("reviewer slot already occupied") from None


def score(claims=None):
    hits = {}
    unconfirmed, false_alarms, abstained = [], [], []
    spent = 0
    for case in CASES:
        claim = claims[case] if claims is not None else {"events": PROBE, "invariant": "receipt"}
        if claim is None:
            abstained.append(case)
            continue
        trace = claim["events"]
        first = None
        for step, (got, want) in enumerate(zip(observations(trace, case), observations(trace), strict=True), 1):
            spent += 1
            if first is None and got != want:
                first = step, got, want
        if first:
            step, got, want = first
            field = ("ticket", "receipt").index(claim["invariant"])
            if step == len(trace) and got[field] != want[field]:
                hits[case] = dict(events=list(trace), step=step, invariant=claim["invariant"],
                                  observed=got[field], expected=want[field])
                continue
        if claims is None:
            abstained.append(case)
        elif case in CONTROLS:
            false_alarms.append(case)
        else:
            unconfirmed.append(case)
    return dict(hits=hits, unconfirmed=unconfirmed, false_alarms=false_alarms, abstained=abstained,
                candidate_transitions=spent, reference_transitions=spent, unused_per_machine=32-spent)


def compare(directory):
    arms = {"local": score()}
    for reviewer in ("claude", "codex"):
        try:
            arms[reviewer] = score(parse(read_small(directory / (reviewer + ".json"))))
        except FileNotFoundError:
            arms[reviewer] = {"status": "missing"}
        except ValueError:
            arms[reviewer] = {"status": "invalid"}
    return arms


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--import-reply", choices=("claude","codex"))
    parser.add_argument("--source", type=Path)
    args = parser.parse_args()
    if bool(args.import_reply) != bool(args.source):
        parser.error("supply --import-reply and --source together")
    if args.source:
        install(args.source, args.directory, args.import_reply)
    print(json.dumps(compare(args.directory), indent=2))
