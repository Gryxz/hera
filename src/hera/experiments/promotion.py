"""W2.3 promotion and rollback rule (docs/EXPERIMENTS.md section 6). Pure: no database, no clock,
no randomness, no I/O. The same evidence, incumbent and thresholds always give the same decision.

The recorder (``records.add_decision``) gathers the evidence from the store, calls ``decide`` or
``rollback_due`` and refuses to record anything that contradicts them, except a human override of
``hold`` above the floor. Evidence is only oracle verdicts reached through ``evaluations``.
"""
from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass, field
from fractions import Fraction

PASS = "PASS"
TAMPER = "TAMPER"
DISPUTED = "ORACLE_DISPUTED"

PROMOTE, HOLD, REJECT = "promote", "hold", "reject"

# Registered rule actors (authority rule 2) -> the decision action each may record. A ``rule:`` actor
# whose id is not here is refused. ``rule:routing-v1`` promotes only ``routing:`` targets.
RULES: dict[str, str] = {
    "rule:promote-v1": "promote",
    "rule:routing-v1": "promote",
    "rule:rollback-v1": "rollback",
}
RULE_TARGET_PREFIX: dict[str, str] = {"rule:routing-v1": "routing:"}


@dataclass(frozen=True)
class Thresholds:
    """Owner-tunable; stored canonically in every decision row (section 6 defaults)."""
    min_tasks: int = 20
    min_coverage: float = 0.90
    min_gain: float = 0.02
    max_new_failures: int = 2
    max_p_value: float = 0.10
    rollback_window: int = 20
    rollback_margin: float = 0.20

    def __post_init__(self) -> None:
        for name in ("min_tasks", "max_new_failures", "rollback_window"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < (1 if name != "max_new_failures" else 0):
                raise ValueError(f"threshold {name} must be a {'positive' if name != 'max_new_failures' else 'non-negative'} integer")
        for name in ("min_coverage", "min_gain", "max_p_value", "rollback_margin"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError(f"threshold {name} must be a finite number")
        if not 0 <= self.min_coverage <= 1 or not 0 <= self.max_p_value <= 1 or not 0 <= self.rollback_margin <= 1:
            raise ValueError("min_coverage, max_p_value and rollback_margin are between 0 and 1")

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True, separators=(",", ":"), allow_nan=False)


DEFAULTS = Thresholds()


@dataclass(frozen=True)
class Evidence:
    """One side of a comparison: the candidate or the incumbent.

    ``results`` holds one ``(task_id, verdict)`` per receipt that counts (the newest per task);
    several for one task count as PASS only if all are PASS. ``heldout_tasks`` is the frozen
    held-out list read from ``heldout_hash``."""
    lineage: bool
    finished: bool
    heldout_hash: str | None
    heldout_tasks: frozenset[str] = field(default_factory=frozenset)
    results: tuple[tuple[str, str | None], ...] = ()


@dataclass(frozen=True)
class Decision:
    action: str                                   # promote, hold or reject
    reasons: tuple[str, ...]
    rule: int                                     # the section 6 rule that applied (1..8)
    counts: tuple[tuple[str, object], ...] = ()   # sorted (name, value) pairs

    def to_dict(self) -> dict:
        return {"action": self.action, "reasons": list(self.reasons), "rule": self.rule,
                "counts": dict(self.counts)}

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"), allow_nan=False)


def _exact(x: float | int) -> Fraction:
    """The decimal a person wrote (0.02 is 1/50, not the nearest binary float)."""
    return Fraction(repr(x)) if isinstance(x, float) else Fraction(x)


def _per_task(results) -> dict[str, frozenset]:
    out: dict[str, set] = {}
    for task_id, verdict in results:
        out.setdefault(task_id, set()).add(verdict)
    return {t: frozenset(v) for t, v in out.items()}


def _passed(verdicts: frozenset) -> bool:
    return bool(verdicts) and verdicts == frozenset({PASS})


def _has_verdict(verdicts: frozenset) -> bool:
    return any(v is not None for v in verdicts)


def sign_test_p(improved: int, worsened: int) -> Fraction:
    """One-sided exact sign test on the discordant tasks: P(X >= improved), X ~ Bin(n, 1/2)."""
    n = improved + worsened
    if n == 0:
        return Fraction(1)
    return Fraction(sum(math.comb(n, k) for k in range(improved, n + 1)), 2 ** n)


def _d(action: str, rule: int, reason: str, **counts) -> Decision:
    return Decision(action, (reason,), rule, tuple(sorted(counts.items())))


def decide(evidence: Evidence, incumbent: Evidence | None, thresholds: Thresholds = DEFAULTS) -> Decision:
    """The section 6 rule; the first rule that applies wins."""
    cand = _per_task(evidence.results)
    # 1. lineage and a finished run (a censored run is not a failure, but it is not promotable)
    if not evidence.lineage:
        return _d(REJECT, 1, "no lineage row (the candidate is not an output of the experiment)")
    if not evidence.finished:
        return _d(REJECT, 1, "the experiment is not finished (failed, censored or still running)")
    # 2. tamper
    tampered = sorted(t for t, v in cand.items() if TAMPER in v)
    if tampered:
        return _d(REJECT, 2, "a TAMPER verdict on a held-out task", tamper=len(tampered))
    # 3. a human promotes a baseline first
    if incumbent is None:
        return _d(HOLD, 3, "no incumbent: a human must promote a baseline first")
    # 4. same held-out list
    if evidence.heldout_hash is None or evidence.heldout_hash != incumbent.heldout_hash:
        return _d(HOLD, 4, "candidate and incumbent were evaluated on different held-out lists")
    inc = _per_task(incumbent.results)
    # 5. open disputes (newest receipt per task only; the store passes only those)
    disputed = sorted({t for t, v in cand.items() if DISPUTED in v} | {t for t, v in inc.items() if DISPUTED in v})
    if disputed:
        return _d(HOLD, 5, "an ORACLE_DISPUTED verdict: resolve and re-verify first", disputed=len(disputed))
    # 6. enough tasks with a verdict on both sides
    heldout = evidence.heldout_tasks
    both = sorted(t for t in heldout if _has_verdict(cand.get(t, frozenset())) and _has_verdict(inc.get(t, frozenset())))
    coverage = Fraction(len(both), len(heldout)) if heldout else Fraction(0)
    base = {"heldout": len(heldout), "covered": len(both), "coverage": float(coverage)}
    if len(both) < thresholds.min_tasks:
        return _d(HOLD, 6, f"fewer than {thresholds.min_tasks} tasks with a verdict on both sides", **base)
    if coverage < _exact(thresholds.min_coverage):
        return _d(HOLD, 6, f"coverage below {thresholds.min_coverage}", **base)
    # 7. gain, new failures, sign test (UNVERIFIABLE and every non-PASS count as not passed)
    cp = [t for t in both if _passed(cand[t])]
    ip = [t for t in both if _passed(inc[t])]
    improved = sum(1 for t in both if _passed(cand[t]) and not _passed(inc[t]))
    worsened = sum(1 for t in both if _passed(inc[t]) and not _passed(cand[t]))
    gain = Fraction(len(cp) - len(ip), len(both))
    p = sign_test_p(improved, worsened)
    counts = dict(base, candidate_pass=len(cp), incumbent_pass=len(ip), improved=improved,
                  new_failures=worsened, gain=float(gain), p_value=float(p))
    if gain < _exact(thresholds.min_gain):
        return _d(HOLD, 7, f"pass-rate gain below {thresholds.min_gain}", **counts)
    if worsened > thresholds.max_new_failures:
        return _d(HOLD, 7, f"more than {thresholds.max_new_failures} tasks the incumbent passes now fail", **counts)
    if p > _exact(thresholds.max_p_value):
        return _d(HOLD, 7, f"sign test p-value above {thresholds.max_p_value}", **counts)
    # 8.
    return _d(PROMOTE, 8, "the candidate beats the incumbent on the same held-out list", **counts)


def _rate(verdicts) -> Fraction:
    return Fraction(sum(1 for v in verdicts if v == PASS), len(verdicts))


def rollback_due(live_new, live_previous, thresholds: Thresholds = DEFAULTS) -> bool:
    """True when the incumbent's ``live`` pass rate over its first ``rollback_window`` live tasks is
    below the previous incumbent's last ``rollback_window`` live tasks by more than
    ``rollback_margin``. Both arguments are verdicts (or ``(task_id, verdict)`` pairs) in the order
    they were recorded. Both windows must be full and free of open disputes."""
    w = thresholds.rollback_window
    new = [v[1] if isinstance(v, tuple) else v for v in live_new]
    prev = [v[1] if isinstance(v, tuple) else v for v in live_previous]
    if len(new) < w or len(prev) < w:
        return False
    if DISPUTED in new[:w] or DISPUTED in prev[-w:]:
        return False
    return _rate(prev[-w:]) - _rate(new[:w]) > _exact(thresholds.rollback_margin)


def rollback_result(live_new, live_previous, thresholds: Thresholds = DEFAULTS) -> dict:
    """What the recorder stores as ``rule_result_json`` for a rollback (pure)."""
    w = thresholds.rollback_window
    new = [v[1] if isinstance(v, tuple) else v for v in live_new]
    prev = [v[1] if isinstance(v, tuple) else v for v in live_previous]
    open_disputes = new[:w].count(DISPUTED) + prev[-w:].count(DISPUTED)
    out = {"action": "rollback", "rollback_due": rollback_due(new, prev, thresholds),
           "live_new": len(new), "live_previous": len(prev), "open_disputes": open_disputes}
    if len(new) >= w and len(prev) >= w and not open_disputes:
        out["new_rate"] = float(_rate(new[:w]))
        out["previous_rate"] = float(_rate(prev[-w:]))
    return out
