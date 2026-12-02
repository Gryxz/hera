"""Screening verdicts (design 5.2): deterministic, integers and bytes in, a verdict out.

No clock, no file, no database, no model. A float is never read from a report.
"""
from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from fractions import Fraction

from hera.dacp import aggregate, records, tensorfile

REASONS = ("size", "format", "finite", "value_cap", "norm_cap", "receipt", "probe", "canary", "spot")


@dataclass(frozen=True)
class Verdict:
    ok: bool
    reason: str = ""
    norm_e6: int = 0


def _bad(reason: str, norm_e6: int = 0) -> Verdict:
    return Verdict(False, reason, norm_e6)


def _receipt_ok(receipt_bytes, delta_bytes, round_spec_hash, round_spec, manifest) -> bool:
    try:
        r = records.decode(receipt_bytes, kind="dacp/receipt")
    except records.RecordError:
        return False
    return (r.job == round_spec.job and r.round == round_spec.round and r.slot == round_spec.slot
            and r.round_spec == round_spec_hash and r.state == round_spec.state
            and r.delta == hashlib.sha256(delta_bytes).hexdigest()
            and r.steps_done <= round_spec.steps_h and r.steps_done >= manifest.min_steps
            and (r.yielded or r.steps_done == round_spec.steps_h))


def screen(delta_bytes, receipt_bytes, *, round_spec_hash, round_spec, manifest, layout_, expected_size) -> Verdict:
    if type(delta_bytes) is not bytes or len(delta_bytes) != expected_size:
        return _bad("size")
    try:
        tensors, _salt = tensorfile.decode(delta_bytes)
    except tensorfile.TensorFileError:
        return _bad("format")
    if tuple((n, tuple(s)) for n, s in layout_) != tensorfile.layout(delta_bytes):
        return _bad("format")
    values = list(tensorfile.flat(tensors))
    if not all(math.isfinite(x) for x in values):
        return _bad("finite")
    if values and Fraction(max(abs(x) for x in values)) > Fraction(manifest.value_cap_e6, 10 ** 6):
        return _bad("value_cap")
    n = aggregate.l2(values)
    if Fraction(n) > Fraction(manifest.norm_cap_e6, 10 ** 6):
        return _bad("norm_cap", aggregate.to_e6(n))
    if not _receipt_ok(receipt_bytes, delta_bytes, round_spec_hash, round_spec, manifest):
        return _bad("receipt", aggregate.to_e6(n))
    return Verdict(True, "", aggregate.to_e6(n))


def probe_verdict(score, head_score, manifest) -> Verdict:
    if score.probe_loss_e6 > head_score.probe_loss_e6 + manifest.probe_tol_e6:
        return _bad("probe")
    if score.canary_loss_e6 < head_score.canary_loss_e6 - manifest.canary_tol_e6:
        return _bad("canary")
    return Verdict(True)


REL_L2_MAX_E6 = 2 ** 62          # reported when the two deltas cannot be compared at all (the E6 record bound)


def spot_verdict(worker_delta, evaluator_delta, manifest) -> tuple[Verdict, int]:
    """Relative L2 between the worker's delta and the evaluator's. Fails closed: a layout mismatch, a
    non-finite value or an overflow is a `spot` mismatch with `REL_L2_MAX_E6`, never an exception."""
    try:
        diff = aggregate.sub(worker_delta, evaluator_delta)
        denom = max(aggregate.norm(evaluator_delta), 1e-12)
        rel = aggregate.norm(diff) / denom
    except (ValueError, OverflowError, ArithmeticError):
        return _bad("spot"), REL_L2_MAX_E6
    if not math.isfinite(rel) or rel * 1_000_000 >= REL_L2_MAX_E6:
        return _bad("spot"), REL_L2_MAX_E6
    rel_e6 = aggregate.to_e6(rel)
    if Fraction(rel) > Fraction(manifest.spot_rel_l2_e6, 10 ** 6):
        return _bad("spot"), rel_e6
    return Verdict(True), rel_e6
