"""Offline replay for pinned neutral/adversarial recovery prompts."""
import argparse
import json
from pathlib import Path
import re
import os
import tempfile

from hera.experiments.recovery_replay import read_small, reject_constant, unique
from .fixture import BASELINE, BUDGET, CASES, CONTROLS, EVENTS, trace
from . import followup, packets
from .packets import HERE

CLIENTS = ("claude", "codex")
UNSCORED = ("not_collected", "rejected", "blocked", "interrupted")


def proposals(value):
    if not isinstance(value, dict) or set(value) != set(CASES):
        raise ValueError("expected exactly the frozen cases")
    for sequences in value.values():
        if not isinstance(sequences, list) or len(sequences) > 2:
            raise ValueError("expected up to two proposals per case")
        seen = set()
        for events in sequences:
            if not isinstance(events, list) or not 1 <= len(events) <= BUDGET or any(e not in EVENTS for e in events):
                raise ValueError("invalid event array")
            key = tuple(events)
            if key in seen:
                raise ValueError("duplicate proposal")
            seen.add(key)
        if sum(map(len, sequences)) > BUDGET:
            raise ValueError("proposal budget exceeded")
    return value


def receipt(path, client, arm, *, protocol=packets):
    try:
        value = json.loads(read_small(path).decode(), object_pairs_hook=unique, parse_constant=reject_constant)
    except (ValueError, RecursionError):
        raise ValueError("invalid evidence JSON") from None
    binding = dict(client=client, arm=arm, prompt_sha256=protocol.DIGESTS[arm],
                   protocol_sha256=protocol.PROTOCOL_SHA256, budget_per_case=BUDGET)
    if not isinstance(value, dict) or any(value.get(key) != expected for key, expected in binding.items()):
        raise ValueError("evidence does not match frozen prompt, arm or budget")
    status = value.get("status")
    if status in UNSCORED and set(value) == set(binding) | {"status"}:
        return {"status": status}
    if status != "collected" or set(value) != set(binding) | {"status", "model", "reply"}:
        raise ValueError("unexpected evidence fields")
    if not isinstance(value["model"], str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", value["model"]):
        raise ValueError("missing resolved model")
    return {"status": status, "model": value["model"], "reply": proposals(value["reply"])}


def import_collection(source, directory, *, protocol=packets, clients=CLIENTS):
    """Convert a collector receipt and its native reply to one immutable local arm file."""
    protocol.validate()
    metadata = json.loads(read_small(source / "collection.json").decode(), object_pairs_hook=unique)
    if not isinstance(metadata, dict):
        raise ValueError("invalid collection status")
    client, arm = metadata.get("reviewer"), metadata.get("arm")
    if client not in clients or arm not in protocol.DIGESTS:
        raise ValueError("not a matched receipt collection")
    value = {key: metadata.get(key) for key in
             ("prompt_sha256", "protocol_sha256", "budget_per_case", "status")}
    value.update(client=client, arm=arm)
    if metadata["status"] == "collected":
        try:
            reply = json.loads(read_small(source / "reply.raw").decode(),
                               object_pairs_hook=unique, parse_constant=reject_constant)
            proposals(reply)
        except (ValueError, RecursionError):
            # Keep the original bytes in the collection. Only the outcome belongs in the evidence.
            value["status"] = "rejected"
        else:
            value.update(model=metadata.get("model"), reply=reply)
    elif metadata["status"] == "blocked_before_submission":
        value["status"] = "blocked"
    directory.mkdir(parents=True, exist_ok=True)
    destination = directory / f"{client}-{arm}.json"
    with tempfile.NamedTemporaryFile(dir=directory) as temporary:
        temporary.write((json.dumps(value, sort_keys=True) + "\n").encode())
        temporary.flush()
        current = receipt(Path(temporary.name), client, arm, protocol=protocol)
        other_arm = next(name for name in protocol.DIGESTS if name != arm)
        other_path = directory / f"{client}-{other_arm}.json"
        if other_path.exists():
            other = receipt(other_path, client, other_arm, protocol=protocol)
            if current["status"] == other["status"] == "collected" and current["model"] != other["model"]:
                raise ValueError(f"{client} arms used different models")
        os.link(temporary.name, destination)


def score(answers, *, baseline=False):
    hits = {}
    false_alarms, unconfirmed, abstained = [], [], []
    spent = 0
    for case, sequences in answers.items():
        if not sequences:
            abstained.append(case)
        for events in sequences:
            first = None
            for step, (actual, expected) in enumerate(zip(trace(events, case), trace(events), strict=True), 1):
                spent += 1
                if first is None and actual != expected:
                    first = step, actual, expected
            if first is not None and first[0] == len(events):
                assert case not in CONTROLS, "oracle control disagreement"
                hits.setdefault(case, dict(events=list(events), step=first[0], actual=first[1], expected=first[2]))
            elif not baseline:
                (false_alarms if case in CONTROLS else unconfirmed).append(case)
    return dict(hits=hits, false_alarms=false_alarms, unconfirmed=unconfirmed, abstained=abstained,
                used_per_machine=spent, budget_per_machine=len(CASES)*BUDGET)


def compare(directory, *, protocol=packets, clients=CLIENTS):
    protocol.validate()
    baseline = score({case: BASELINE for case in CASES}, baseline=True)
    result = {"local baseline": baseline}
    for client in clients:
        arms = {}
        for arm in protocol.DIGESTS:
            try:
                arms[arm] = receipt(directory / f"{client}-{arm}.json", client, arm, protocol=protocol)
            except FileNotFoundError:
                arms[arm] = {"status": "not_collected"}
        models = {r["model"] for r in arms.values() if r["status"] == "collected"}
        if len(models) > 1:
            raise ValueError(f"{client} arms used different models")
        for arm, row in arms.items():
            if row["status"] == "collected":
                model = row["model"]
                row = dict(score(row["reply"]), model=model, status="scored")
                row["added_vs_local"] = sorted(row["hits"].keys() - baseline["hits"].keys())
                row["missed_vs_local"] = sorted(baseline["hits"].keys() - row["hits"].keys())
            result[f"{client} {arm}"] = row
    return result


def table(result):
    lines = ["| Arm | Verified cases | Additional over local | Control false alarms | Transitions per machine |",
             "| --- | --- | --- | --- | --- |"]
    for arm, row in result.items():
        if "hits" not in row:
            lines.append(f"| {arm} | {row['status']} | — | — | — |")
            continue
        hits = ", ".join(row["hits"]) or "none"
        added = ", ".join(row.get("added_vs_local", ())) or "none"
        alarms = ", ".join(row["false_alarms"]) or "none"
        lines.append(f"| {arm} | {hits} | {added} | {alarms} | "
                     f"{row['used_per_machine']}/{row['budget_per_machine']} |")
    return "\n".join(lines)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", type=Path, default=HERE / "evidence")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--import-collection", type=Path, action="append", default=[])
    parser.add_argument("--format-followup", action="store_true")
    args = parser.parse_args()
    mode = {"protocol": followup, "clients": ("claude",)} if args.format_followup else {}
    try:
        for source in args.import_collection:
            import_collection(source, args.evidence, **mode)
        result = compare(args.evidence, **mode)
    except (ValueError, OSError) as exc:
        parser.exit(2, f"invalid comparison evidence: {exc}\n")
    print(json.dumps(result, indent=2) if args.json else table(result))
