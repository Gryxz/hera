"""Trajectory records and teacher reviews (schema v7, unit W3a.1).

A trajectory is the sequence of model turns and tool results of one attempt, copied out of ``turns``
once the attempt is finished, so a verified attempt can later become training data. It holds model
text and repository text, so it carries the repository's class (``repo_class``), or ``sensitive`` when
any artefact label of the attempt is ``sensitive``, and stays on this machine like the rest of the
store. Recording refuses when the repository class is unknown (default-deny).

A teacher review is what the rung-3 ``diagnose`` call of the recovery ladder produced for one attempt:
the outcome (``ok`` with text, or why it was skipped), and which provider and model gave it. It is
data only. Nothing in ``hera.oracle`` reads it, and a verdict is a function of its receipt alone
(README rule 5); ``tests/test_trajectory.py`` checks both.

Both tables are append-only: SQLite triggers abort any UPDATE or DELETE.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time

from hera.report import PASS, _fallback_receipt, _receipt_facts, _task_events

REVIEW_OUTCOMES = ("ok", "blocked", "budget_censored", "provider_error")


def _loads(text: str | None):
    return None if text is None else json.loads(text)


def _commit(conn: sqlite3.Connection, sql: str, args: tuple) -> int:
    conn.execute("BEGIN IMMEDIATE")
    try:
        cur = conn.execute(sql, args)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return int(cur.lastrowid)


def steps_of(conn: sqlite3.Connection, attempt_id: str) -> list[dict]:
    """The attempt's turns in order, as plain data: model reply and tool results per turn."""
    rows = conn.execute("SELECT seq, reply_json, tool_results_json FROM turns WHERE attempt_id=? ORDER BY seq",
                        (attempt_id,)).fetchall()
    return [{"seq": r["seq"], "reply": _loads(r["reply_json"]), "tool_results": _loads(r["tool_results_json"])}
            for r in rows]


def _repo_class(conn: sqlite3.Connection, task_id: str) -> str:
    row = conn.execute("SELECT p.class FROM tasks t JOIN repo_policy p ON p.repo_id = t.repo_id WHERE t.id=?",
                       (task_id,)).fetchone()
    if row is None or not row["class"]:
        raise ValueError(f"no repository class for task {task_id!r}; a trajectory is not recorded unlabelled")
    return row["class"]


def has_sensitive_label(conn: sqlite3.Connection, attempt_id: str) -> bool:
    """Whether any label of the attempt's artefacts (ids ``<attempt_id>:...``) is ``sensitive``."""
    prefix = attempt_id + ":"
    return conn.execute("SELECT 1 FROM labels WHERE substr(artefact_id, 1, ?) = ? AND repo_class = 'sensitive'"
                        " LIMIT 1", (len(prefix), prefix)).fetchone() is not None


def record_trajectory(conn: sqlite3.Connection, attempt_id: str, receipt_id: str | None = None) -> int:
    """Copy the finished attempt's turns into ``trajectories``; return the new row id.

    ``receipt_id`` links the receipt that verified the attempt, if any; it must belong to the attempt's
    task. A running attempt is refused. One record per attempt."""
    att = conn.execute("SELECT task_id, status FROM attempts WHERE id=?", (attempt_id,)).fetchone()
    if att is None:
        raise KeyError(f"unknown attempt {attempt_id!r}")
    if att["status"] == "running":
        raise ValueError(f"attempt {attempt_id!r} is still running")
    task_id = att["task_id"]
    if receipt_id is not None:
        rec = conn.execute("SELECT task_id FROM receipts WHERE id=?", (receipt_id,)).fetchone()
        if rec is not None and rec["task_id"] != task_id:      # an unknown id fails the foreign key
            raise ValueError(f"receipt {receipt_id!r} does not belong to task {task_id!r}")
    repo_class = _repo_class(conn, task_id)
    if has_sensitive_label(conn, attempt_id):
        repo_class = "sensitive"
    steps = json.dumps(steps_of(conn, attempt_id), sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(steps.encode("utf-8")).hexdigest()
    return _commit(conn, "INSERT INTO trajectories(attempt_id, task_id, receipt_id, repo_class, steps_json,"
                         " steps_sha256, created_at) VALUES (?,?,?,?,?,?,?)",
                   (attempt_id, task_id, receipt_id, repo_class, steps, digest, time.time()))


def get_trajectory(conn: sqlite3.Connection, attempt_id: str) -> dict | None:
    row = conn.execute("SELECT * FROM trajectories WHERE attempt_id=?", (attempt_id,)).fetchone()
    if row is None:
        return None
    d = dict(row)
    d["steps"] = json.loads(d.pop("steps_json"))
    return d


def record_review(conn: sqlite3.Connection, *, task_id: str, attempt_id: str, outcome: str,
                  text: str | None = None, event_seq: int | None = None, model_call_id: int | None = None,
                  provider: str | None = None, model_id: str | None = None,
                  label_artefact_id: str | None = None) -> int:
    """Store what the rung-3 ``diagnose`` call gave for ``attempt_id``; return the new row id.

    ``text`` is present exactly when ``outcome`` is ``ok``. The row never feeds a verdict."""
    if outcome not in REVIEW_OUTCOMES:
        raise ValueError(f"unknown review outcome {outcome!r}")
    if (outcome == "ok") != (text is not None):
        raise ValueError("a review has text exactly when its outcome is 'ok'")
    return _commit(conn, "INSERT INTO teacher_reviews(task_id, attempt_id, action, rung, event_seq, model_call_id,"
                         " provider, model_id, outcome, text, label_artefact_id, created_at)"
                         " VALUES (?,?,'diagnose',3,?,?,?,?,?,?,?,?)",
                   (task_id, attempt_id, event_seq, model_call_id, provider, model_id, outcome, text,
                    label_artefact_id, time.time()))


def reviews_for(conn: sqlite3.Connection, attempt_id: str) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT * FROM teacher_reviews WHERE attempt_id=? ORDER BY id",
                                          (attempt_id,))]


def build_trajectory(conn: sqlite3.Connection, attempt_id: str) -> dict:
    """The trajectory of one finished attempt, as plain data. Read-only and deterministic: the same
    store gives the same dict.

    Joins ``attempts``, ``turns``, ``task_events`` (which receipt verified the attempt, as in
    ``report.attempt_records``), ``receipts`` and ``verdicts``. Only whitelisted fields are copied:
    never the checkset, a check, a receipt body or a verdict's reasons, so hidden-check content cannot
    reach a trajectory (README rule 6). A budget-censored attempt gets ``outcome`` ``budget_censored``
    and ``censored`` true, never a failure label (rule 7)."""
    a = conn.execute("SELECT * FROM attempts WHERE id=?", (attempt_id,)).fetchone()
    if a is None:
        raise KeyError(f"unknown attempt {attempt_id!r}")
    if a["status"] == "running":
        raise ValueError(f"attempt {attempt_id!r} is still running")
    tid = a["task_id"]
    events = _task_events(conn, tid)
    receipt_id = None
    for e in events:                                   # the latest verification of this attempt wins
        if e["kind"] == "verified" and e["detail"].get("attempt") == a["seq"]:
            receipt_id = e["detail"].get("receipt_id")
    if receipt_id is None and not events:
        receipt_id = _fallback_receipt(conn, tid, a["final_commit"])
    facts = _receipt_facts(conn, receipt_id)
    verdict = facts["verdict"] if facts else None
    censored = a["status"] == "budget_censored"
    if censored:
        outcome = "budget_censored"
    elif verdict is None:
        outcome = "unverified"
    else:
        outcome = "pass" if verdict == PASS else "fail"
    return {"attempt_id": attempt_id, "task_id": tid, "attempt_seq": a["seq"], "status": a["status"],
            "censored": censored, "outcome": outcome, "receipt_id": receipt_id if facts else None,
            "verdict": verdict, "attribution": facts["attribution"] if facts else None,
            "tier": a["tier"], "provider": a["provider"], "model_id": a["model_id"],
            "steps": steps_of(conn, attempt_id)}


def record_attempt_trajectory(conn: sqlite3.Connection, attempt_id: str) -> int:
    """Build the attempt's trajectory and store it with ``record_trajectory``, linking its receipt."""
    t = build_trajectory(conn, attempt_id)
    return record_trajectory(conn, attempt_id, t["receipt_id"])
