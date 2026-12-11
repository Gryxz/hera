"""Read-only preparation and qualification for DACP hardware runs."""
from __future__ import annotations

import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys

from hera.artifacts.store import ArtifactCorrupt, ArtifactNotFound, LocalArtifactStore
from hera.dacp import coordinator, records
from hera.dhca.protocol import no_dupes
from hera.ui.readonly import SchemaMismatch, open_readonly

MAX_EVIDENCE_BYTES = 16 * 1024
CALIBRATION_ROUNDS = 10
OPERATOR_CHECKS = (
    ("M4", "churn_passed", "churn recorded against the lease and recovery criteria"),
    ("M5", "delivery_checks_passed", "delivery validation results recorded"),
    ("M6", "rollback_hash_matches", "rollback checkpoint hash matches"),
    ("M9", "takeover_passed", "takeover results recorded against the chain and accuracy criteria"),
    ("M10", "privacy_passed", "public-only transmissions and input refusal checked"),
)
BOOLEAN_FIELDS = frozenset(field for _, field, _ in OPERATOR_CHECKS)
EVIDENCE_FIELDS = BOOLEAN_FIELDS | {"job", "head", "single_machine_gap_pp", "wire_budget_per_step"}


def read_evidence(path: Path, job: str, head: str | None) -> dict:
    with path.open("rb") as source:
        data = source.read(MAX_EVIDENCE_BYTES + 1)
    if len(data) > MAX_EVIDENCE_BYTES:
        raise ValueError("evidence file exceeds the size limit")
    evidence = json.loads(data, object_pairs_hook=no_dupes)
    if (type(evidence) is not dict or set(evidence) - EVIDENCE_FIELDS
            or "job" not in evidence or "head" not in evidence):
        raise ValueError("invalid evidence fields")
    if head is None or (evidence["job"], evidence["head"]) != (job, head):
        raise ValueError("evidence is for another job or checkpoint")
    for key in BOOLEAN_FIELDS & evidence.keys():
        if type(evidence[key]) is not bool:
            raise ValueError(f"{key} must be a boolean")
    if "single_machine_gap_pp" in evidence:
        gap = evidence["single_machine_gap_pp"]
        if type(gap) not in (int, float) or not -100 <= gap <= 100:
            raise ValueError("single_machine_gap_pp must be within -100 to 100")
    if "wire_budget_per_step" in evidence:
        budget = evidence["wire_budget_per_step"]
        if type(budget) is not int or budget <= 0:
            raise ValueError("wire_budget_per_step must be a positive integer")
    return evidence


def _row(passed: bool | None, detail: str) -> tuple[str, str]:
    return ("NOT RUN" if passed is None else "PASS" if passed else "FAIL"), detail


def _final_result(final_gate: dict | None) -> tuple[str, str]:
    if final_gate is None:
        return _row(None, "final held-out gate is missing")
    counts = final_gate.get("counts", {})
    if type(counts) is not dict:
        raise ValueError("invalid final gate counts")
    gain, p_value = counts.get("gain"), counts.get("p_value")
    if (type(gain) not in (int, float) or not -1 <= gain <= 1
            or type(p_value) not in (int, float) or not 0 <= p_value <= 1):
        return _row(False, "final gate lacks the required held-out measurements")
    passed = final_gate.get("action") == "promote" and gain >= 0.05 and 0 <= p_value <= 0.10
    return _row(passed, f"gain={gain * 100:.2f} pp, p={p_value:.4g}")


def qualify(metrics: dict, final_gate: dict | None, evidence: dict) -> dict[str, tuple[str, str]]:
    """Apply the documented cutoffs to recorded observations and label missing ones."""
    rows = {"M2": _final_result(final_gate)}
    gap = evidence.get("single_machine_gap_pp")
    rows["M3"] = _row(None, "single-machine comparison is missing") if gap is None else _row(
        gap <= 5, f"gap below the single-machine baseline={gap} pp")
    for criterion, field, description in OPERATOR_CHECKS:
        value = evidence.get(field)
        rows[criterion] = _row(value, "operator evidence missing" if value is None else description)
    budget = evidence.get("wire_budget_per_step")
    steps, wire = metrics.get("steps_total", 0), metrics.get("wire_bytes_total")
    idle_ms = metrics.get("idle_ms")
    train_ms = metrics.get("train_wall_ms", 0)
    if (steps <= 0 or wire is None or wire < 0 or budget is None
            or idle_ms is None or idle_ms < 0 or train_ms <= 0):
        rows["M7"] = _row(None, "accepted steps, wire data or usable timing is missing")
    else:
        idle_share = idle_ms / (train_ms + idle_ms)
        rows["M7"] = _row(wire <= 2 * budget * steps,
                          f"wire={wire} bytes, steps={steps}, budget={budget} bytes/step, idle={idle_share:.1%}")
    verify_ms = metrics.get("verify_wall_ms")
    if train_ms <= 0 or verify_ms is None or verify_ms < 0:
        rows["M8"] = _row(None, "training or verification timing is missing")
    else:
        rows["M8"] = _row(100 * verify_ms <= 35 * train_ms, f"verification share={verify_ms / train_ms:.1%}")
    return rows


def _report(job: str, evidence_path: Path | None) -> int:
    with closing(open_readonly()) as conn:
        conn.execute("BEGIN")
        head, _ = coordinator.local_head(conn, job)
        experiment, status = conn.execute(
            "SELECT experiment_id,status FROM dacp_jobs WHERE job_id=?", (job,)).fetchone()
        evidence = {} if evidence_path is None else read_evidence(evidence_path, job, head)
        # Validate individual timings before metrics() sums them as integers.
        recorded = set()
        for (payload,) in conn.execute(
                "SELECT payload_json FROM experiment_events WHERE experiment_id=? AND type='metric'", (experiment,)):
            metric = json.loads(payload)
            name, value = metric["name"], metric["value"]
            if name in ("train_wall_ms", "verify_wall_ms", "scan_wall_ms", "idle_ms"):
                if type(value) is not int or value < 0:
                    raise ValueError("invalid timing measurement")
                recorded.add(name)
        metrics = coordinator.metrics(conn, job)
        for measure in ("idle_ms", "verify_wall_ms", "scan_wall_ms"):
            if measure not in recorded:
                metrics.pop(measure, None)
        final = None
        if status == "finished":
            row = conn.execute(
                "SELECT payload_json FROM experiment_events "
                "WHERE experiment_id=? AND type='note' AND json_type(payload_json,'$.final_gate') IS NOT NULL "
                "ORDER BY seq DESC LIMIT 1", (experiment,)).fetchone()
            if row is not None:
                final = json.loads(row[0], object_pairs_hook=no_dupes)["final_gate"]
                if type(final) is not dict:
                    raise ValueError("invalid final gate")
    results = qualify(metrics, final, evidence)
    print(f"Job {job} | checkpoint {head or 'none'}")
    for index in range(2, 11):
        criterion = f"M{index}"
        outcome, detail = results[criterion]
        print(f"{criterion:3} {outcome:7} {detail}")
    if metrics["train_wall_ms"] > 0 and "scan_wall_ms" in metrics:
        print(f"scan_share_milli {metrics['scan_share_milli']}")
    else:
        print("scan_share_milli NOT RUN")
    outcomes = {status for status, _ in results.values()}
    return 1 if "FAIL" in outcomes else 3 if "NOT RUN" in outcomes else 0


def _check_calibration(job: str) -> int:
    with closing(open_readonly()) as conn:
        row = conn.execute("SELECT manifest_hash FROM dacp_jobs WHERE job_id=?", (job,)).fetchone()
    if row is None:
        raise ValueError("unknown DACP job")
    manifest_hash = row[0]
    # Reading one byte past the cap reaches the hash check at EOF for every valid record.
    with LocalArtifactStore().open(manifest_hash) as source:
        manifest = records.decode(source.read(records.CAPS["dacp/job"] + 1), kind="dacp/job")
    if manifest.job_id != job:
        raise ValueError("stored manifest does not match the job")
    if manifest.enforce or manifest.rounds_max < CALIBRATION_ROUNDS:
        reason = ("requires enforce=false" if manifest.enforce
                  else f"requires at least {CALIBRATION_ROUNDS} rounds")
        print(f"calibration refused: {reason}", file=sys.stderr)
        return 2
    print(f"Calibration manifest ready | job {job} | manifest {manifest_hash} | {CALIBRATION_ROUNDS} rounds")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    report = commands.add_parser("report", help="summarize recorded M2–M10 evidence")
    report.add_argument("job")
    report.add_argument("--evidence", type=Path)
    calibration = commands.add_parser("calibrate", help="validate a calibration manifest offline")
    calibration.add_argument("job")
    calibration.add_argument("--check-only", required=True, action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.command == "calibrate":
            return _check_calibration(args.job)
        return _report(args.job, args.evidence)
    except (ValueError, RecursionError, OSError, sqlite3.Error, SchemaMismatch,
            ArtifactNotFound, ArtifactCorrupt) as failure:
        print(f"{args.command} unavailable ({type(failure).__name__})", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
