"""Export a pinned public request or score saved replies entirely offline."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import sys

from examples.pinned_edition.compare import load_arm
from examples.tagged_ack_fair.compare import scheduled
from .experiment import replay, search

ROOT = Path(__file__).resolve().parent
VARIANTS = ("neutral", "adversarial")
PROVIDERS = ("claude", "codex")
PUBLIC_SHA = {"neutral": "b5bdc5148439fb827873eb5913be15ff994630cd20d2c5e5e6f18503076983a8", "adversarial": "7e6b39ad7f432005150098e550123e300bd6e301415012a9db0b597f4b20c3b7"}


def packet(variant):
    name = f"public/{variant}.txt"
    with (ROOT / name).open("rb") as source:
        data = source.read(4097)
    if sha256(data).hexdigest() != PUBLIC_SHA[variant]:
        raise ValueError("public packet differs from allowlist")
    return data


def envelope(provider, variant):
    if provider not in PROVIDERS:
        raise ValueError("unknown provider")
    return (json.dumps({"prompt": packet(variant).decode("utf-8")},
                       ensure_ascii=True, separators=(",", ":")) + "\n").encode()


def frozen():
    pins = {}
    for line in (ROOT / "freeze.sha256").read_text().splitlines():
        digest, name = line.split()
        if sha256((ROOT / name).read_bytes()).hexdigest() != digest:
            raise ValueError("frozen file changed")
        pins[name] = digest
    for variant in VARIANTS:
        packet(variant)
    return json.loads((ROOT / "protocol.json").read_bytes()), pins


def score(protocol, arm, answers=None):
    search_cap, review_cap = protocol["arms"][arm]
    if review_cap and answers is None:
        return {"status": "not_collected"}
    rows = {}
    for case in protocol["cases"]:
        witness, search_cost = search(case, protocol["events"], search_cap)
        proposals = answers[case] if review_cap else []
        accepted = scheduled(proposals, review_cap)
        witnesses, replay_cost = replay(case, accepted)
        rows[case] = dict(search_witness=witness, replay_witnesses=witnesses,
                          search_transitions=search_cost, replay_transitions=replay_cost,
                          unused=search_cap + review_cap - search_cost - replay_cost,
                          control_claims=len(accepted) if case == "P" else 0,
                          abstained=bool(review_cap and not proposals),
                          deferred=len(proposals) - len(accepted))
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--export", nargs=2, metavar=("PROVIDER", "VARIANT"))
    for variant in VARIANTS:
        parser.add_argument("--" + variant, type=Path)
    args = parser.parse_args()
    if args.export:
        sys.stdout.buffer.write(envelope(*args.export))
        return
    protocol, pins = frozen()
    saved = {}
    for variant in VARIANTS:
        path = getattr(args, variant)
        if path is not None:
            values = load_arm(path, variant, protocol, pins)
            if any(len(trace) > protocol["max_trace_events"] for traces in values.values() for trace in traces):
                raise ValueError("trace exceeds frozen length")
            saved[variant] = values
    baseline = score(protocol, "search")
    report = {"search": baseline}
    for variant in VARIANTS:
        report[variant] = {}
        for arm in ("review", "combined"):
            rows = score(protocol, arm, saved.get(variant))
            if variant in saved:
                added = sorted(case for case, row in rows.items()
                               if row["replay_witnesses"] and not baseline[case]["search_witness"])
                entry = dict(cases=rows, added=added, marginal_gain=len(added))
            else:
                entry = rows
            report[variant][arm] = entry
    print(json.dumps(report, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
