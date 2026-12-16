"""Offline comparison of independently saved, packet-bound receipt proposals."""
import argparse
from hashlib import sha256
import json
from pathlib import Path

from hera.experiments.recovery_replay import read_small, reject_constant, unique
from .oracle import CONTROLS, observations

ROOT = Path(__file__).resolve().parent
FREEZE = "a20b2be38faf22167c7c0848faefcc7ac4232431d5393b6042cd6c1140bd846c"


def frozen():
    manifest = (ROOT / "freeze.sha256").read_bytes()
    if sha256(manifest).hexdigest() != FREEZE:
        raise ValueError("freeze file changed")
    pins = {}
    for line in manifest.decode().splitlines():
        digest, name = line.split()
        if sha256((ROOT / name).read_bytes()).hexdigest() != digest:
            raise ValueError("frozen file changed")
        pins[name] = digest
    return json.loads((ROOT / "protocol.json").read_bytes()), pins


def parse(data):
    return json.loads(data, object_pairs_hook=unique, parse_constant=reject_constant)


def load_arm(path, arm, protocol, pins):
    envelope = parse(read_small(path))
    if (not isinstance(envelope, dict) or set(envelope) != {"family", "arm", "packet_sha256", "raw"}
            or envelope["family"] != protocol["family"] or envelope["arm"] != arm
            or envelope["packet_sha256"] != pins[f"public/{arm}.txt"]):
        raise ValueError("wrong family, packet or arm")
    raw = envelope["raw"]
    if not isinstance(raw, str) or len(raw.encode()) > protocol["output_bytes"]:
        raise ValueError("invalid native reply")
    answers = parse(raw)
    if not isinstance(answers, dict) or set(answers) != set(protocol["cases"]):
        raise ValueError("wrong case set")
    for sequences in answers.values():
        if not isinstance(sequences, list) or len(sequences) > protocol["max_sequences"]:
            raise ValueError("invalid sequence count")
        seen = set()
        for seq in sequences:
            if not isinstance(seq, list) or not seq or any(e not in protocol["events"] for e in seq):
                raise ValueError("invalid event array")
            if tuple(seq) in seen:
                raise ValueError("duplicate proposal")
            seen.add(tuple(seq))
        if sum(map(len, sequences)) > protocol["per_case_transitions"]:
            raise ValueError("transition budget exceeded")
    return answers


def score(answers):
    hits, alarms, spent = {}, [], 0
    for case, sequences in answers.items():
        for seq in sequences:
            spent += len(seq)
            if case in CONTROLS:
                alarms.append(case)
            first = None
            for i, (actual, expected) in enumerate(zip(observations(seq, case), observations(seq), strict=True), 1):
                if first is None and actual != expected:
                    first = i
            if first == len(seq):
                hits.setdefault(case, seq)
    return dict(transitions=spent, hits=hits, control_proposals=alarms)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    for arm in ("neutral", "adversarial"):
        cli.add_argument("--" + arm, type=Path)
    paths = vars(cli.parse_args())
    protocol, pins = frozen()
    # Validate every provided packet before executing even the baseline.
    arms = {arm: load_arm(path, arm, protocol, pins) for arm, path in paths.items() if path}
    baseline = score(dict.fromkeys(protocol["cases"], protocol["baseline"]))
    report = {"limit_per_arm": len(protocol["cases"]) * protocol["per_case_transitions"], "baseline": baseline}
    for arm in paths:
        if arm in arms:
            result = score(arms[arm])
            result["added_over_baseline"] = sorted(result["hits"].keys() - baseline["hits"].keys())
            report[arm] = result
        else:
            report[arm] = {"status": "not_collected"}
    print(json.dumps(report, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
