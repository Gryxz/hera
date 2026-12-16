"""Offline scorecard for the Elm ticket comparison."""
import argparse
from hashlib import sha256
import json
from pathlib import Path

from examples.pinned_edition.compare import load_arm
from .experiment import score

ROOT = Path(__file__).resolve().parent
FREEZE = "3054f75405c26f030476a67d37e047432f96d9ac8d4a1b4a3171b0ce954db70e"


def frozen():
    manifest = (ROOT / "freeze.sha256").read_bytes()
    if sha256(manifest).hexdigest() != FREEZE:
        raise ValueError("changed freeze manifest")
    pins = {}
    for line in manifest.decode().splitlines():
        digest, name = line.split()
        if sha256((ROOT / name).read_bytes()).hexdigest() != digest:
            raise ValueError("changed frozen file")
        pins[name] = digest
    return json.loads((ROOT / "protocol.json").read_bytes()), pins


def found(rows):
    return {case for case, row in rows.items() if row["search_witness"] or row["review_witnesses"]}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    for variant in ("neutral", "adversarial"):
        cli.add_argument("--" + variant, type=Path)
    paths = vars(cli.parse_args())
    protocol, pins = frozen()
    saved = {arm: load_arm(path, arm, protocol, pins) for arm, path in paths.items() if path}
    baseline = score(protocol, "search")
    report = {"search": baseline}
    for variant in paths:
        report[variant] = {}
        for arm in ("review", "combined"):
            rows = score(protocol, arm, saved.get(variant))
            entry = {"cases": rows, "new_vs_search": sorted(found(rows) - found(baseline))} if variant in saved else rows
            report[variant][arm] = entry
    print(json.dumps(report, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
