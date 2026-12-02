"""Read-only views over the state store (UX-T02).

Each function takes a connection and returns frozen dataclasses (or tuples of them) holding only str, int,
float, bool, None and tuples. The CLI commands and the interfaces format these; none of them writes, and none
selects a column that holds a secret. An empty store gives empty tuples and zero counts."""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from ..dhca.scheduler import in_flight_counts
from ..privacy import translog

FP_SHOWN = 12        # characters of a certificate fingerprint ever shown


@dataclass(frozen=True)
class Overview:
    model_calls: int
    spend_usd: float
    sent: int
    blocked: int
    chain_ok: bool
    chain_bad_seq: int | None


def overview(conn: sqlite3.Connection) -> Overview:
    calls, usd = conn.execute("SELECT COUNT(*), COALESCE(SUM(usd),0) FROM model_calls").fetchone()
    sent = conn.execute("SELECT COUNT(*) FROM transmissions WHERE decision='sent'").fetchone()[0]
    blocked = conn.execute("SELECT COUNT(*) FROM transmissions WHERE decision='blocked'").fetchone()[0]
    ok, bad = translog.verify(conn)
    return Overview(calls, usd, sent, blocked, bool(ok), bad)


@dataclass(frozen=True)
class TaskEvent:
    seq: int
    at: float | None
    kind: str
    detail_json: str | None


@dataclass(frozen=True)
class TaskView:
    task_id: str
    status: str | None          # None when the task has no row
    events: tuple[TaskEvent, ...]


def task_events(conn: sqlite3.Connection, task_id: str, after_seq: int = 0, limit: int | None = 200) -> TaskView:
    """Events with seq > after_seq, oldest first, at most `limit` (None: all)."""
    row = conn.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()
    events = tuple(TaskEvent(r["seq"], r["at"], r["kind"], r["detail_json"]) for r in conn.execute(
        "SELECT * FROM task_events WHERE task_id=? AND seq>? ORDER BY seq LIMIT ?",
        (task_id, after_seq, -1 if limit is None else limit)))
    return TaskView(task_id, row["status"] if row else None, events)


def latest_task(conn: sqlite3.Connection) -> tuple[str | None, int]:
    """(id of the task with the newest event, its highest event seq); (None, 0) when there are no events."""
    r = conn.execute("SELECT task_id, MAX(seq) FROM task_events GROUP BY task_id "
                     "ORDER BY MAX(at) DESC, task_id LIMIT 1").fetchone()
    return (None, 0) if r is None else (r[0], r[1])


@dataclass(frozen=True)
class JobLease:
    job_id: str
    task_id: str
    worker_id: str | None
    state: str
    attempt: int
    epoch: int
    granted_at: float | None


def jobs(conn: sqlite3.Connection, task_id: str | None = None, limit: int = 50) -> tuple[JobLease, ...]:
    q = "SELECT job_id, task_id, worker_id, state, attempt_no, epoch, granted_at FROM job_leases"
    args: tuple = ()
    if task_id:
        q, args = q + " WHERE task_id=?", (task_id,)
    return tuple(JobLease(*r) for r in conn.execute(q + " ORDER BY granted_at DESC, job_id LIMIT ?", (*args, limit)))


@dataclass(frozen=True)
class WorkerRow:
    worker_id: str
    url: str
    fingerprint_prefix: str
    labels: tuple[str, ...]
    enabled: bool
    jobs_running: int


def workers(conn: sqlite3.Connection) -> tuple[WorkerRow, ...]:
    import json
    busy = in_flight_counts(conn)
    return tuple(
        WorkerRow(r[0], r[1], r[2][:FP_SHOWN], tuple(json.loads(r[3])), bool(r[4]), busy.get(r[0], 0))
        for r in conn.execute("SELECT worker_id, endpoint_url, cert_fingerprint, allowed_labels_json, enabled "
                              "FROM workers ORDER BY worker_id"))


@dataclass(frozen=True)
class ExperimentRow:
    id: str
    kind: str
    target: str | None
    created: float
    incumbent: bool
    status: str


def experiments(conn: sqlite3.Connection, kind: str | None = None, target: str | None = None
                ) -> tuple[ExperimentRow, ...]:
    """Newest first. `target` filters the listing to that target (the CLI's promotion history stays in cli.py)."""
    sql, args = "SELECT id, kind, target, created FROM experiments", ()
    conds = []
    if kind is not None:
        conds.append("kind=?")
        args += (kind,)
    if target is not None:
        conds.append("target=?")
        args += (target,)
    if conds:
        sql += " WHERE " + " AND ".join(conds)
    incumbents = {r[0] for r in conn.execute(
        "SELECT d.experiment_id FROM decisions d WHERE d.id = (SELECT MAX(id) FROM decisions "
        "WHERE target = d.target)")}
    out = []
    for r in conn.execute(sql + " ORDER BY created DESC, id", args).fetchall():
        st = conn.execute("SELECT type FROM experiment_events WHERE experiment_id=? AND type IN "
                          "('started','finished','failed','censored') ORDER BY seq DESC LIMIT 1", (r[0],)).fetchone()
        out.append(ExperimentRow(r[0], r[1], r[2], r[3], r[0] in incumbents, st[0] if st else "created"))
    return tuple(out)


# -- DACP (schema v15); empty when the tables are absent ------------------------------------------------------

@dataclass(frozen=True)
class DacpJob:
    job_id: str
    status: str
    task_id: str
    head_round: int | None                       # newest round that has a verified checkpoint
    rounds_by_state: tuple[tuple[str, int], ...]


@dataclass(frozen=True)
class DacpSlot:
    slot: int
    attempt: int
    worker_id: str | None
    state: str
    reason: str
    probe_loss_e6: int | None = None


@dataclass(frozen=True)
class DacpRound:
    lineage: int
    round: int
    state: str
    reason: str
    slots: tuple[DacpSlot, ...]


def _has_tables(conn: sqlite3.Connection, *names: str) -> bool:
    found = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    return all(n in found for n in names)


def dacp_jobs(conn: sqlite3.Connection) -> tuple[DacpJob, ...]:
    if not _has_tables(conn, "dacp_jobs", "dacp_rounds", "dacp_checkpoints"):
        return ()
    out = []
    for job_id, status, task_id in conn.execute(
            "SELECT job_id, status, task_id FROM dacp_jobs ORDER BY created_at DESC, job_id"):
        head = conn.execute("SELECT MAX(round) FROM dacp_checkpoints WHERE job_id=? AND verified=1",
                            (job_id,)).fetchone()[0]
        by_state = tuple((r[0], r[1]) for r in conn.execute(
            "SELECT state, COUNT(*) FROM dacp_rounds WHERE job_id=? GROUP BY state ORDER BY state", (job_id,)))
        out.append(DacpJob(job_id, status, task_id, head, by_state))
    return tuple(out)


def dacp_rounds(conn: sqlite3.Connection, job_id: str, limit: int = 20) -> tuple[DacpRound, ...]:
    """The newest `limit` rounds of one job, newest first, each with its slots."""
    if not _has_tables(conn, "dacp_rounds", "dacp_slots"):
        return ()
    out = []
    for lineage, rnd, state, reason in conn.execute(
            "SELECT lineage, round, state, reason FROM dacp_rounds WHERE job_id=? "
            "ORDER BY round DESC, lineage DESC LIMIT ?", (job_id, limit)):
        slots = tuple(DacpSlot(*r) for r in conn.execute(
            "SELECT slot, attempt, worker_id, state, reason, probe_loss_e6 FROM dacp_slots "
            "WHERE job_id=? AND lineage=? AND round=? ORDER BY slot, attempt", (job_id, lineage, rnd)))
        out.append(DacpRound(lineage, rnd, state, reason, slots))
    return tuple(out)
