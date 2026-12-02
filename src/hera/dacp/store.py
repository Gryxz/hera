"""DACP rows in the state store (schema v15, design section 6.2).

Plain functions over an open `sqlite3.Connection`. No clock: callers pass `at`. Hash arguments must name artifacts
already in the artifact index (the tables' foreign keys refuse anything else). `spot_key` lives in `dacp_jobs` only.
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from typing import Iterator

from . import rounds as RD

_ROUND_TERMINAL = ("COMMITTED", "ROLLED_BACK", "ABANDONED")
_ENDS_WITH_LEASE_FAULT = ("failed", "expired", "blocked")


@contextmanager
def _atomic(conn: sqlite3.Connection) -> Iterator[None]:
    """A savepoint, so several statements land together whether or not the caller has a transaction open."""
    conn.execute("SAVEPOINT dacp_tx")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK TO dacp_tx")
        conn.execute("RELEASE dacp_tx")
        raise
    conn.execute("RELEASE dacp_tx")


def _row(r) -> dict | None:
    return None if r is None else {k: r[k] for k in r.keys()}


# ---------------------------------------------------------------- jobs

def insert_job(conn: sqlite3.Connection, *, job_id: str, manifest_hash: str, experiment_id: str, task_id: str,
               spot_key: str, participants=(), mirrors=(), status: str = "created", at: float) -> None:
    conn.execute(
        "INSERT INTO dacp_jobs(job_id,manifest_hash,experiment_id,task_id,spot_key,participants_json,"
        "mirrors_json,status,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
        (job_id, manifest_hash, experiment_id, task_id, spot_key, json.dumps(list(participants)),
         json.dumps(list(mirrors)), status, at))


def set_job_status(conn: sqlite3.Connection, job_id: str, status: str, *, participants=None, mirrors=None) -> None:
    sets, args = ["status = ?"], [status]
    if participants is not None:
        sets.append("participants_json = ?")
        args.append(json.dumps(list(participants)))
    if mirrors is not None:
        sets.append("mirrors_json = ?")
        args.append(json.dumps(list(mirrors)))
    cur = conn.execute(f"UPDATE dacp_jobs SET {', '.join(sets)} WHERE job_id = ?", (*args, job_id))
    if cur.rowcount != 1:
        raise KeyError(job_id)


def _job(r) -> dict | None:
    d = _row(r)
    if d is not None:
        d["participants"] = json.loads(d.pop("participants_json"))
        d["mirrors"] = json.loads(d.pop("mirrors_json"))
    return d


def get_job(conn: sqlite3.Connection, job_id: str) -> dict | None:
    return _job(conn.execute("SELECT * FROM dacp_jobs WHERE job_id = ?", (job_id,)).fetchone())


def list_jobs(conn: sqlite3.Connection, status: str | None = None) -> list[dict]:
    q, args = "SELECT * FROM dacp_jobs", ()
    if status is not None:
        q, args = q + " WHERE status = ?", (status,)
    return [_job(r) for r in conn.execute(q + " ORDER BY created_at, job_id", args)]


# ---------------------------------------------------------------- rounds and slots

def upsert_slot(conn: sqlite3.Connection, job_id: str, lineage: int, round_no: int, slot: RD.Slot, *,
                round_spec: str | None = None, delta_hash: str | None = None, receipt_hash: str | None = None,
                delta_bytes: int | None = None, norm_e6: int | None = None, cos_e6: int | None = None,
                probe_loss_e6: int | None = None, canary_loss_e6: int | None = None,
                verdict: str | None = None, would_reject: bool | None = None) -> None:
    """One row per (slot, attempt). A value left as None keeps what the row already holds."""
    conn.execute(
        "INSERT INTO dacp_slots(job_id,lineage,round,slot,attempt,worker_id,lease_job_id,round_spec,state,"
        "delta_hash,receipt_hash,delta_bytes,norm_e6,cos_e6,probe_loss_e6,canary_loss_e6,verdict,reason,"
        "would_reject) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(job_id,lineage,round,slot,attempt) DO UPDATE SET "
        "worker_id=excluded.worker_id, lease_job_id=excluded.lease_job_id, state=excluded.state, "
        "reason=excluded.reason, "
        "round_spec=COALESCE(excluded.round_spec, round_spec), delta_hash=COALESCE(excluded.delta_hash, delta_hash), "
        "receipt_hash=COALESCE(excluded.receipt_hash, receipt_hash), "
        "delta_bytes=COALESCE(excluded.delta_bytes, delta_bytes), norm_e6=COALESCE(excluded.norm_e6, norm_e6), "
        "cos_e6=COALESCE(excluded.cos_e6, cos_e6), probe_loss_e6=COALESCE(excluded.probe_loss_e6, probe_loss_e6), "
        "canary_loss_e6=COALESCE(excluded.canary_loss_e6, canary_loss_e6), "
        "verdict=CASE WHEN excluded.verdict <> '' THEN excluded.verdict ELSE verdict END, "
        "would_reject=MAX(would_reject, excluded.would_reject)",
        (job_id, lineage, round_no, slot.slot, slot.attempt, slot.worker_id or None, slot.lease_job_id or None,
         round_spec, slot.state.value, delta_hash, receipt_hash, delta_bytes, norm_e6, cos_e6, probe_loss_e6,
         canary_loss_e6, verdict or "", slot.reason, 1 if would_reject else 0))


def upsert_round(conn: sqlite3.Connection, job_id: str, lineage: int, round_: RD.Round, *, base_checkpoint: str,
                 at: float, reason: str = "", eval1_report: str | None = None,
                 eval2_report: str | None = None) -> None:
    """Write the round row and one row per slot (its current attempt). A finished round is frozen by trigger."""
    terminal = round_.state.value in _ROUND_TERMINAL
    with _atomic(conn):
        conn.execute(
            "INSERT INTO dacp_rounds(job_id,lineage,round,state,base_checkpoint,started_at,ended_at,eval1_report,"
            "eval2_report,reason) VALUES(?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(job_id,lineage,round) DO UPDATE SET state=excluded.state, "
            "ended_at=COALESCE(excluded.ended_at, ended_at), "
            "eval1_report=COALESCE(excluded.eval1_report, eval1_report), "
            "eval2_report=COALESCE(excluded.eval2_report, eval2_report), reason=excluded.reason",
            (job_id, lineage, round_.round, round_.state.value, base_checkpoint, at, at if terminal else None,
             eval1_report, eval2_report, reason))
        for s in round_.slots:
            upsert_slot(conn, job_id, lineage, round_.round, s)


def load_round(conn: sqlite3.Connection, job_id: str, lineage: int, round_no: int) -> RD.Round | None:
    """Rebuild a round from its rows. `deadline_ms` and `last_now_ms` are monotonic and in memory only: they come
    back as None and 0. A slot's `excluded` is rebuilt from the workers of its earlier attempts (and of its own
    attempt when that one ended in a lease fault)."""
    r = conn.execute("SELECT state FROM dacp_rounds WHERE job_id=? AND lineage=? AND round=?",
                     (job_id, lineage, round_no)).fetchone()
    if r is None:
        return None
    by_slot: dict[int, list] = {}
    for row in conn.execute("SELECT * FROM dacp_slots WHERE job_id=? AND lineage=? AND round=? "
                            "ORDER BY slot, attempt", (job_id, lineage, round_no)):
        by_slot.setdefault(row["slot"], []).append(row)
    slots = []
    for idx in sorted(by_slot):
        rows = by_slot[idx]
        cur = rows[-1]
        excluded = [x["worker_id"] for x in rows[:-1] if x["worker_id"]]
        faulted = cur["state"] == "OPEN" or (cur["state"] == "DROPPED" and cur["reason"] in _ENDS_WITH_LEASE_FAULT)
        if faulted and cur["worker_id"]:
            excluded.append(cur["worker_id"])
        seen: list[str] = []
        for w in excluded:
            if w not in seen:
                seen.append(w)
        slots.append(RD.Slot(idx, RD.SlotState(cur["state"]), attempt=cur["attempt"],
                             worker_id=cur["worker_id"] or "", lease_job_id=cur["lease_job_id"] or "",
                             reason=cur["reason"], excluded=tuple(seen)))
    return RD.Round(round_no, RD.RoundState(r["state"]), tuple(slots))


# ---------------------------------------------------------------- checkpoints and spot checks

def insert_checkpoint(conn: sqlite3.Connection, *, checkpoint_hash: str, job_id: str, lineage: int, round: int,
                      predecessor: str | None, state_hash: str, momentum_hash: str, bundle_hash: str | None,
                      origin: str, at: float, verified: bool = False) -> None:
    conn.execute(
        "INSERT INTO dacp_checkpoints(checkpoint_hash,job_id,lineage,round,predecessor,state_hash,momentum_hash,"
        "bundle_hash,verified,origin,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (checkpoint_hash, job_id, lineage, round, predecessor, state_hash, momentum_hash, bundle_hash,
         1 if verified else 0, origin, at))


def mark_verified(conn: sqlite3.Connection, checkpoint_hash: str) -> None:
    cur = conn.execute("UPDATE dacp_checkpoints SET verified = 1 WHERE checkpoint_hash = ? AND verified = 0",
                       (checkpoint_hash,))
    if cur.rowcount != 1:
        raise KeyError(checkpoint_hash)


def checkpoints(conn: sqlite3.Connection, job_id: str) -> list[dict]:
    return [_row(r) for r in conn.execute(
        "SELECT * FROM dacp_checkpoints WHERE job_id = ? ORDER BY round, lineage, checkpoint_hash", (job_id,))]


def insert_spot_check(conn: sqlite3.Connection, job_id: str, lineage: int, round_no: int, slot: int,
                      evaluator_delta: str | None, rel_l2_e6: int | None, verdict: str) -> None:
    conn.execute("INSERT INTO dacp_spot_checks(job_id,lineage,round,slot,evaluator_delta,rel_l2_e6,verdict) "
                 "VALUES(?,?,?,?,?,?,?)", (job_id, lineage, round_no, slot, evaluator_delta, rel_l2_e6, verdict))


def canonical_head(conn: sqlite3.Connection, job_id: str) -> str | None:
    """Among verified checkpoints: the greatest round, then the greatest lineage, then the smallest hash."""
    r = conn.execute("SELECT checkpoint_hash FROM dacp_checkpoints WHERE job_id = ? AND verified = 1 "
                     "ORDER BY round DESC, lineage DESC, checkpoint_hash ASC LIMIT 1", (job_id,)).fetchone()
    return None if r is None else r[0]


def wire_bytes(conn: sqlite3.Connection, job_id: str, task_id: str) -> int:
    sent = conn.execute("SELECT COALESCE(SUM(bytes),0) FROM transmissions WHERE task_id=? AND decision='sent'",
                        (task_id,)).fetchone()[0]
    downloaded = conn.execute(
        "SELECT COALESCE(SUM(s.delta_bytes),0) + COALESCE(SUM(a.size),0) FROM dacp_slots s "
        "LEFT JOIN artifacts a ON a.hash=s.receipt_hash WHERE s.job_id=?", (job_id,)).fetchone()[0]
    return sent + downloaded
