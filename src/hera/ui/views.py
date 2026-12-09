"""Read-only views over the state store (UX-T02).

Each function takes a connection and returns frozen dataclasses (or tuples of them) holding only str, int,
float, bool, None and tuples. The CLI commands and the interfaces format these; none of them writes, and none
selects a column that holds a secret. An empty store gives empty tuples and zero counts."""
from __future__ import annotations

import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass

from ..dacp import store as dacp_store
from ..dacp.verify import REASONS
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
    if task_id is not None:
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


_DACP_REASONS = frozenset((*REASONS, "regress", "drift"))


def _reason(value: str) -> str:
    return value if not value or value in _DACP_REASONS else "other"


@dataclass(frozen=True)
class DacpRoundSummary:
    lineage: int
    round: int
    state: str
    reason: str
    accepted: int
    rejected: int


@dataclass(frozen=True)
class DacpWorkerSummary:
    worker_id: str
    delivered: int
    accepted: int
    rejected_by_reason: tuple[tuple[str, int], ...]
    dropped: int


@dataclass(frozen=True)
class DacpDetail:
    job_id: str
    status: str
    head_round: int | None
    head_lineage: int | None
    rounds: tuple[DacpRoundSummary, ...]
    workers: tuple[DacpWorkerSummary, ...]
    steps_total: int | None
    wire_bytes_total: int
    bytes_per_step: int | None
    probe_loss: tuple[tuple[int, int], ...]
    heldout: tuple[tuple[int, int, int], ...]


def _has_tables(conn: sqlite3.Connection, *names: str) -> bool:
    found = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    return all(n in found for n in names)


def _dacp_head(conn: sqlite3.Connection, job_id: str):
    # An active rollback pins an earlier head. Otherwise use canonical verified ordering.
    return conn.execute(
        "SELECT checkpoint_hash,round,lineage FROM dacp_checkpoints c WHERE job_id=? AND verified=1 "
        "ORDER BY EXISTS(SELECT 1 FROM artifact_pins p WHERE p.name=? AND p.hash=c.checkpoint_hash) DESC, "
        "round DESC,lineage DESC,checkpoint_hash ASC LIMIT 1",
        (job_id, f"dacp:{job_id}:head")).fetchone()


def dacp_jobs(conn: sqlite3.Connection, *, limit: int | None = None) -> tuple[DacpJob, ...]:
    if not _has_tables(conn, "dacp_jobs", "dacp_rounds", "dacp_checkpoints"):
        return ()
    out = []
    for job_id, status, task_id in conn.execute(
            "SELECT job_id, status, task_id FROM dacp_jobs ORDER BY created_at DESC, job_id LIMIT ?",
            (-1 if limit is None else limit,)):
        head = _dacp_head(conn, job_id)
        by_state = tuple((r[0], r[1]) for r in conn.execute(
            "SELECT state, COUNT(*) FROM dacp_rounds WHERE job_id=? GROUP BY state ORDER BY state", (job_id,)))
        out.append(DacpJob(job_id, status, task_id, head[1] if head else None, by_state))
    return tuple(out)


def dacp_rounds(conn: sqlite3.Connection, job_id: str, limit: int = 20) -> tuple[DacpRound, ...]:
    """The newest `limit` rounds of one job, newest first, each with its slots."""
    if not _has_tables(conn, "dacp_rounds", "dacp_slots"):
        return ()
    out = []
    for lineage, rnd, state, reason in conn.execute(
            "SELECT lineage, round, state, reason FROM dacp_rounds WHERE job_id=? "
            "ORDER BY round DESC, lineage DESC LIMIT ?", (job_id, limit)):
        slots = tuple(DacpSlot(slot, attempt, worker, s_state, _reason(s_reason), loss)
                      for slot, attempt, worker, s_state, s_reason, loss in conn.execute(
            "SELECT slot, attempt, worker_id, state, reason, probe_loss_e6 FROM dacp_slots "
            "WHERE job_id=? AND lineage=? AND round=? ORDER BY slot, attempt", (job_id, lineage, rnd)))
        out.append(DacpRound(lineage, rnd, state, _reason(reason), slots))
    return tuple(out)


def _dacp_workers(conn: sqlite3.Connection, job_id: str) -> tuple[DacpWorkerSummary, ...]:
    counts: dict[str, Counter] = defaultdict(Counter)
    rejects: dict[str, Counter] = defaultdict(Counter)
    for worker, state, reason, has_delta in conn.execute(
            "SELECT worker_id,state,reason,delta_hash IS NOT NULL FROM dacp_slots "
            "WHERE job_id=? AND worker_id IS NOT NULL AND worker_id<>'local'", (job_id,)):
        totals = counts[worker]
        totals["delivered"] += has_delta or state in ("DELIVERED", "SCREENED", "ACCEPTED", "REJECTED")
        totals[state] += 1
        if state == "REJECTED":
            rejects[worker][_reason(reason) or "other"] += 1
    return tuple(DacpWorkerSummary(worker, totals["delivered"], totals["ACCEPTED"],
                                   tuple(sorted(rejects[worker].items())), totals["DROPPED"])
                 for worker, totals in sorted(counts.items()))


def _dacp_metrics(conn: sqlite3.Connection, experiment_id: str) -> tuple[tuple, tuple]:
    by_name: dict[str, dict[int, int]] = defaultdict(dict)
    for step, name, value in conn.execute(
            "SELECT json_extract(payload_json,'$.step'), json_extract(payload_json,'$.name'), "
            "json_extract(payload_json,'$.value') FROM experiment_events WHERE experiment_id=? AND type='metric' "
            "AND json_extract(payload_json,'$.name') IN ('probe_loss_e6','heldout_correct','heldout_n') "
            "ORDER BY seq", (experiment_id,)):
        if type(step) is int and type(value) is int and step >= 0 and value >= 0:
            by_name[name][step] = value
    probe = tuple(sorted(by_name["probe_loss_e6"].items()))
    sizes = by_name["heldout_n"]
    heldout = tuple((step, correct, sizes[step])
                    for step, correct in sorted(by_name["heldout_correct"].items())
                    if step in sizes and correct <= sizes[step])
    return probe, heldout


def dacp_detail(conn: sqlite3.Connection, job_id: str) -> DacpDetail | None:
    """Read one DACP job's display data from the tables and experiment ledger."""
    if not _has_tables(conn, "dacp_jobs", "dacp_rounds", "dacp_slots", "dacp_checkpoints"):
        return None
    job = conn.execute("SELECT status,task_id,experiment_id FROM dacp_jobs WHERE job_id=?", (job_id,)).fetchone()
    if job is None:
        return None
    status, task_id, experiment_id = job
    head = _dacp_head(conn, job_id)
    head_round = head[1] if head else None
    head_lineage = head[2] if head else None
    steps = 0 if not head_round else None
    if head_round:
        metric = conn.execute(
            "SELECT json_extract(payload_json,'$.steps_total') FROM experiment_events WHERE experiment_id=? "
            "AND type='checkpoint' AND json_extract(payload_json,'$.hash')=? ORDER BY seq DESC LIMIT 1",
            (experiment_id, head[0])).fetchone()
        if metric is not None and type(metric[0]) is int and metric[0] >= 0:
            steps = metric[0]
    wire = dacp_store.wire_bytes(conn, job_id, task_id)
    summaries = []
    for rnd in dacp_rounds(conn, job_id):
        # Attempts are sorted ascending, so only the last state of each slot counts here.
        states = Counter({slot.slot: slot.state for slot in rnd.slots}.values())
        summaries.append(DacpRoundSummary(rnd.lineage, rnd.round, rnd.state, rnd.reason,
                                         states["ACCEPTED"], states["REJECTED"]))
    probe, heldout = _dacp_metrics(conn, experiment_id)
    return DacpDetail(job_id, status, head_round, head_lineage, tuple(summaries), _dacp_workers(conn, job_id),
                      steps, wire, wire // steps if steps else steps, probe, heldout)
