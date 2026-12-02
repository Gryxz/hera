"""Round gate and final gate (design 5.2). Integers in, verdict out; no clock, file, database or model."""
from __future__ import annotations

from typing import Sequence

from hera.dacp.verify import Verdict
from hera.experiments import promotion


def round_gate(new_score, head_score, genesis_regress_e6: int, b_norm_e6: int, manifest) -> Verdict:
    if new_score.probe_loss_e6 > head_score.probe_loss_e6 + manifest.round_tol_e6:
        return Verdict(False, "probe")
    if new_score.canary_loss_e6 < head_score.canary_loss_e6 - manifest.canary_tol_e6:
        return Verdict(False, "canary")
    if new_score.regress_loss_e6 > genesis_regress_e6 + manifest.regress_tol_e6:
        return Verdict(False, "regress")
    if b_norm_e6 > manifest.drift_cap_e6:
        return Verdict(False, "drift")
    return Verdict(True)


def final_gate(pass_new: Sequence[bool], pass_base: Sequence[bool], heldout_ids: Sequence[str],
               heldout_hash: str, thresholds=promotion.DEFAULTS) -> promotion.Decision:
    if not (len(pass_new) == len(pass_base) == len(heldout_ids)) or len(set(heldout_ids)) != len(heldout_ids):
        raise ValueError("held-out lists differ in length or repeat an id")

    def evidence(flags: Sequence[bool]) -> promotion.Evidence:
        return promotion.Evidence(
            lineage=True, finished=True, heldout_hash=heldout_hash, heldout_tasks=frozenset(heldout_ids),
            results=tuple((i, "PASS" if f else "FAIL") for i, f in zip(heldout_ids, flags)))

    return promotion.decide(evidence(pass_new), evidence(pass_base), thresholds)
