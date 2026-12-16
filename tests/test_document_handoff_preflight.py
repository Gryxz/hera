import importlib
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path

import pytest


@pytest.fixture
def sample(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    module = importlib.import_module("examples.document_handoff.preflight")
    route = sha256(b"synthetic route descriptor").hexdigest()
    policy = module.POLICY.read_bytes()
    value = {
        "kind": "synthetic",
        "client": "claude",
        "version": "2.1.332",
        "variant": "neutral",
        "family": "document-handoff-v1",
        "route_sha256": route,
        "policy_sha256": sha256(policy).hexdigest(),
        "freeze_sha256": sha256((module.ROOT / "freeze.sha256").read_bytes()).hexdigest(),
        "envelope_sha256": sha256(module.envelope("claude", "neutral")).hexdigest(),
        "observed_at": "2026-12-16T12:00:00Z",
        "checks": {name: sha256(name.encode()).hexdigest() for name in json.loads(policy)["checks"]},
    }
    args = dict(client="claude", version="2.1.332", variant="neutral", route_sha256=route,
                evidence=tmp_path / "evidence", now=datetime(2026, 12, 16, 12, 1, tzinfo=timezone.utc))

    def run(*, supplied_pin=None, **overrides):
        raw = json.dumps(value).encode()
        args["evidence"].write_bytes(raw)
        return module.evaluate(**{**args, "evidence_sha256": supplied_pin or sha256(raw).hexdigest(), **overrides})

    return value, run


def test_pinned_synthetic_receipt_passes_checks_without_granting_live_eligibility(sample):
    _, run = sample
    assert run() == "synthetic_eligible"


@pytest.mark.parametrize("override", [
    {"client": "codex"}, {"version": "2.1.333"}, {"variant": "adversarial"},
    {"route_sha256": "0" * 64}, {"supplied_pin": "0" * 64}, {"evidence": None},
])
def test_wrong_or_absent_binding_blocks(sample, override):
    _, run = sample
    with pytest.raises(ValueError):
        run(**override)


@pytest.mark.parametrize("field,value", [
    ("observed_at", "2026-12-16T11:30:00Z"),
    ("observed_at", "2026-12-16T12:02:00Z"),
    ("observed_at", "2026-12-16T12:00:00"),
    ("kind", "approved"),
])
def test_stale_future_or_ambiguous_evidence_blocks(sample, field, value):
    receipt, run = sample
    receipt[field] = value
    with pytest.raises(ValueError):
        run()


def test_flags_only_are_not_passing_isolation_receipts(sample):
    receipt, run = sample
    receipt["checks"]["isolation"] = "--ignore-user-config"
    with pytest.raises(ValueError, match="passing check receipts"):
        run()
