"""Data-only CLI for the frozen recovery critic experiment."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import time

from . import recovery_critic as model

REVIEWERS = ("claude", "codex")
LIMIT = 16 * 1024


def read_small(path):
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("reply must be a regular file")
        raw = stream.read(LIMIT + 1)
    if len(raw) > LIMIT:
        raise ValueError("oversize reply")
    return raw


def unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON key")
    return obj


def reject_constant(_):
    raise ValueError("invalid JSON constant")


def decode(raw):
    try:
        obj = json.loads(raw.decode("utf8"), object_pairs_hook=unique, parse_constant=reject_constant)
    except (RecursionError, UnicodeError, ValueError):
        raise ValueError("invalid JSON envelope") from None
    if not isinstance(obj, dict) or set(obj) != set(model.CASES):
        raise ValueError("expected the eight case IDs")
    for key, slots in obj.items():
        if not isinstance(slots, list) or len(slots) > model.BUDGET_PER_CASE:
            raise ValueError("invalid slot allocation")
        obj[key] = [slot if valid(slot) else None for slot in slots]
    return obj


def valid(slot):
    if not isinstance(slot, dict) or set(slot) != {"events", "invariant"}:
        return False
    events = slot["events"]
    return (slot["invariant"] in ("ledger", "ack") and isinstance(events, list)
            and 1 <= len(events) <= model.MAX_LENGTH and all(e in model.EVENTS for e in events))


def install(source, directory, reviewer):
    """Publish only validated vocabulary. A partial collection can never replace a reply."""
    obj = decode(read_small(source))
    encoded = json.dumps(obj, sort_keys=True, separators=(",", ":")).encode() + b"\n"
    directory.mkdir(parents=True, exist_ok=True)
    dest = directory / (reviewer + ".json")
    with tempfile.NamedTemporaryFile(dir=directory) as temp:
        temp.write(encoded)
        temp.flush()
        os.fsync(temp.fileno())
        try:
            os.link(temp.name, dest)
        except FileExistsError:
            if decode(read_small(dest)) != obj:
                raise ValueError("another reply already occupies this reviewer slot") from None


def score(arm, answers=None):
    search = model.search_slots()
    counts = dict(used_slots=0, executed=0, duplicates=0, invalid=0, false_alarms=0, unreplayable=0)
    hits = {}
    for case in model.CASES:
        proposals = []
        local_slots = {"search": 2, "mixed": 1, "critic": 0}[arm]
        for events in search[:local_slots]:
            proposals.append((events, ("ledger", "ack"), False))
        if answers is not None:
            for slot in answers[case][:2-local_slots]:
                if slot is None:
                    counts["invalid"] += 1
                    counts["used_slots"] += 1
                    continue
                proposals.append((slot["events"], (slot["invariant"],), True))
        for events, invariants, claim in proposals:
            counts["used_slots"] += 1
            counts["executed"] += 1
            actual, expected = model.observe(case, events), model.reference(events)
            failed = next((i for i in invariants if actual[("ledger","ack").index(i)]
                           != expected[("ledger","ack").index(i)]), None)
            if failed is None:
                if claim:
                    counts["false_alarms" if case in "AE" else "unreplayable"] += 1
                continue
            trace = model.minimize(case, events, failed)
            if case in hits:
                counts["duplicates"] += 1
                if len(hits[case]["events"]) <= len(trace):
                    continue
            hits[case] = dict(events=list(trace), invariant=failed,
                              observed=model.observe(case, trace), expected=model.reference(trace))
    return dict(budget=16, unused=16-counts["used_slots"], **counts, hits=hits)


def compare(directory):
    result = {"search": score("search")}
    baseline = set(result["search"]["hits"])
    for reviewer in REVIEWERS:
        try:
            answers = decode(read_small(directory / (reviewer + ".json")))
        except (FileNotFoundError, ValueError) as exc:
            reason = "missing" if isinstance(exc, FileNotFoundError) else "invalid envelope"
            for arm in (reviewer, "search+" + reviewer):
                result[arm] = dict(status=reason, budget=16)
            continue
        for name, arm in ((reviewer, "critic"), ("search+" + reviewer, "mixed")):
            report = score(arm, answers)
            report["additional"] = sorted(set(report["hits"]) - baseline)
            report["lost_vs_search"] = sorted(baseline - set(report["hits"]))
            result[name] = report
    return result


def add_parser(sub):
    parser = sub.add_parser("recovery-critics", help="replay synthetic recovery claims offline")
    parser.add_argument("replies", type=Path, help="directory for validated public replies")
    parser.add_argument("--import-reply", choices=REVIEWERS)
    parser.add_argument("--source", type=Path)


def run(args):
    if bool(args.import_reply) != bool(args.source):
        print("supply --import-reply and --source together", file=sys.stderr)
        return 2
    try:
        if args.import_reply:
            install(args.source, args.replies, args.import_reply)
        elif not args.replies.is_dir():
            raise ValueError("reply directory does not exist")
        start = time.perf_counter()
        arms = compare(args.replies)
        print(json.dumps(dict(arms=arms, replay_ms=(time.perf_counter()-start)*1000), indent=2))
        return 0
    except (OSError, ValueError) as exc:
        print(f"recovery replay: {exc}", file=sys.stderr)
        return 2
