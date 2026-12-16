"""Check local collection evidence for an exact frozen public request."""
import argparse
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import re

from hera.experiments.recovery_replay import read_small, reject_constant, unique
from .compare import PROVIDERS, ROOT, VARIANTS, envelope, frozen

POLICY = ROOT / "preflight-policy.json"
EVIDENCE_LIFETIME = timedelta(minutes=30)
DIGEST = re.compile(r"[0-9a-f]{64}")
VERSION = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+_-]{0,79}")


def evaluate(client, version, variant, route_sha256, evidence, evidence_sha256, *, now):
    protocol, pins = frozen()
    request = envelope(client, variant)
    if pins[f"public/{variant}.txt"] != sha256(json.loads(request)["prompt"].encode()).hexdigest():
        raise ValueError("export differs from frozen prompt")
    if not VERSION.fullmatch(version) or not DIGEST.fullmatch(route_sha256):
        raise ValueError("expected an exact client version and route digest")
    if evidence is None or evidence_sha256 is None:
        raise ValueError("missing independently pinned evidence")
    raw = read_small(evidence)
    if sha256(raw).hexdigest() != evidence_sha256:
        raise ValueError("evidence digest mismatch")

    policy = POLICY.read_bytes()
    requirements = json.loads(policy)["checks"]
    binding = dict(client=client, version=version, variant=variant, family=protocol["family"],
                   route_sha256=route_sha256, policy_sha256=sha256(policy).hexdigest(),
                   freeze_sha256=sha256((ROOT / "freeze.sha256").read_bytes()).hexdigest(),
                   envelope_sha256=sha256(request).hexdigest())
    value = json.loads(raw, object_pairs_hook=unique, parse_constant=reject_constant)
    fields = {"kind", "observed_at", "checks"}
    if (not isinstance(value, dict) or set(value) != binding.keys() | fields
            or any(value[key] != expected for key, expected in binding.items())):
        raise ValueError("evidence does not match the selected client, packet, freeze or route")
    kind = value["kind"]
    if kind not in ("observed", "synthetic"):
        raise ValueError("unknown evidence origin")
    timestamp = value["observed_at"]
    if not isinstance(timestamp, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", timestamp):
        raise ValueError("expected UTC observation timestamp")
    age = now - datetime.fromisoformat(timestamp)
    if not timedelta(0) <= age < EVIDENCE_LIFETIME:
        raise ValueError("stale or future evidence")
    checks = value["checks"]
    if (not isinstance(checks, dict) or set(checks) != set(requirements)
            or any(not isinstance(digest, str) or not DIGEST.fullmatch(digest)
                   for digest in checks.values())):
        raise ValueError("missing or ambiguous passing check receipts")
    return "synthetic_eligible" if kind == "synthetic" else "evidence_eligible"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client", choices=PROVIDERS)
    parser.add_argument("version")
    parser.add_argument("variant", choices=VARIANTS)
    parser.add_argument("--route-sha256", required=True)
    parser.add_argument("--evidence", type=Path)
    parser.add_argument("--evidence-sha256")
    args = parser.parse_args()
    try:
        status = evaluate(**vars(args), now=datetime.now(timezone.utc))
    except (ValueError, OSError, RecursionError) as exc:
        print(json.dumps({"status": "blocked", "reason": str(exc)}))
        return 1
    print(json.dumps({"status": status}))
    return int(status != "evidence_eligible")


if __name__ == "__main__":
    raise SystemExit(main())
