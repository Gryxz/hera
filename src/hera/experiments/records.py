"""W2.2 recorders: worker contributions and evaluations (docs/EXPERIMENTS.md sections 3 and 11).

Both write through ``store.insert_row``, so each row and its event land in one transaction.

- A **worker contribution** records who did a piece of work (worker id, lease or attempt
  reference, input and output artifact hashes). It is data, never evidence: nothing here reads a
  contribution into an evaluation, a verdict or a decision (README rule 5).
- An **evaluation** only cites an oracle receipt. It has no score or verdict of its own; the
  verdict is read by joining ``verdicts`` on ``receipt_id``. The receipt must be bound to the exact
  candidate artifact (``receipts.subject_hash`` equals the evaluation's ``subject_hash``), and that
  artifact must be an ``output`` link of the experiment.
- **Supersession:** evaluations stay append-only; for each ``(experiment, task)`` the newest
  evaluation row (``MAX(id)``) is the one that counts (``newest_per_task``). ``add_evaluation``
  refuses to cite a receipt older than the one already newest for the task, so an old receipt can
  never be recorded later to clear a newer dispute.
"""
from __future__ import annotations

import json
import math
import sqlite3
import time

from . import promotion, store
from .store import LedgerError

CONTRIBUTION_ROLES = ("rollout", "train-shard", "eval-run", "inference")
PURPOSES = ("heldout", "live")
HELDOUT_FORMAT = "hera-heldout/1"
_ID_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._:-")

NEWEST_PER_TASK_SQL = (
    "SELECT e.*, v.verdict AS verdict FROM evaluations e LEFT JOIN verdicts v ON v.receipt_id = e.receipt_id "
    "WHERE e.experiment_id = ? AND e.id = (SELECT MAX(e2.id) FROM evaluations e2 "
    "WHERE e2.experiment_id = e.experiment_id AND e2.task_id = e.task_id) ORDER BY e.task_id")


def _short_id(value: object, field: str, *, max_len: int = 128) -> str:
    if (not isinstance(value, str) or not 0 < len(value) <= max_len
            or any(ch not in _ID_CHARS for ch in value)):
        raise LedgerError(f"{field} must be a short identifier (letters, digits, . _ : -)")
    return value


def _time(value: object, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise LedgerError(f"{field} must be a finite Unix time")
    return float(value)


def _rows(conn: sqlite3.Connection, sql: str, args: tuple) -> list[sqlite3.Row]:
    cur = conn.execute(sql, args)
    cur.row_factory = sqlite3.Row
    return cur.fetchall()


def _need_experiment(conn: sqlite3.Connection, experiment_id: str) -> sqlite3.Row:
    row = store.get(conn, experiment_id) if isinstance(experiment_id, str) else None
    if row is None:
        raise LedgerError(f"no such experiment: {experiment_id!r}")
    return row


# -- worker contributions --------------------------------------------------------------------------
def add_contribution(conn: sqlite3.Connection, experiment_id: str, *, worker_id: str, role: str,
                     input_hash: str, output_hash: str | None = None, lease_id: str | None = None,
                     started: float, finished: float | None = None,
                     receipt_id: str | None = None) -> sqlite3.Row:
    """Record one worker's contribution to an experiment and its ``contribution`` event.

    ``worker_id`` is the ``<id>`` of the artifact origin ``worker:<id>``; ``lease_id`` is the lease
    or attempt reference (no foreign key until v10). ``output_hash`` must be a ``worker-output``
    artifact produced by that worker. ``receipt_id`` is set only when the coordinator re-ran
    verification itself; even then the contribution is advisory and never evidence for a decision."""
    _short_id(worker_id, "worker_id")
    if role not in CONTRIBUTION_ROLES:
        raise LedgerError(f"contribution role must be one of {', '.join(CONTRIBUTION_ROLES)}")
    if lease_id is not None:
        _short_id(lease_id, "lease_id")
    started = _time(started, "started")
    if finished is not None:
        finished = _time(finished, "finished")
        if finished < started:
            raise LedgerError("a contribution cannot finish before it started")
    with store._tx(conn):
        _need_experiment(conn, experiment_id)
        store._artifact(conn, "input_hash", input_hash, None)
        if output_hash is not None:
            store._artifact(conn, "output_hash", output_hash, ("worker-output",))
            origin = conn.execute("SELECT origin FROM artifacts WHERE hash=?", (output_hash,)).fetchone()[0]
            if origin != f"worker:{worker_id}":
                raise LedgerError(f"output_hash was not produced by worker:{worker_id} (origin {origin})")
        if receipt_id is not None:
            _short_id(receipt_id, "receipt_id")
            if conn.execute("SELECT 1 FROM receipts WHERE id=?", (receipt_id,)).fetchone() is None:
                raise LedgerError(f"no such receipt: {receipt_id!r}")
        return store.insert_row(conn, "worker_contributions", {
            "experiment_id": experiment_id, "worker_id": worker_id, "lease_id": lease_id, "role": role,
            "input_hash": input_hash, "output_hash": output_hash, "started": started, "finished": finished,
            "receipt_id": receipt_id})


def contributions(conn: sqlite3.Connection, experiment_id: str) -> list[sqlite3.Row]:
    return _rows(conn, "SELECT * FROM worker_contributions WHERE experiment_id=? ORDER BY id", (experiment_id,))


# -- evaluations -----------------------------------------------------------------------------------
def heldout_tasks(objects, heldout_hash: str) -> frozenset[str]:
    """Task ids of a frozen held-out list ``{"format":"hera-heldout/1","tasks":[...]}`` (section 7).
    ``objects.get`` verifies the content against its hash; anything malformed is refused."""
    try:
        doc = json.loads(objects.get(heldout_hash).decode("utf-8"))
    except Exception as exc:                                # missing, corrupt or not JSON: deny
        raise LedgerError(f"cannot read the held-out list {heldout_hash}: {type(exc).__name__}") from None
    tasks = doc.get("tasks") if isinstance(doc, dict) else None
    if (not isinstance(doc, dict) or doc.get("format") != HELDOUT_FORMAT or not isinstance(tasks, list)
            or not all(isinstance(t, str) and t for t in tasks)):
        raise LedgerError(f"the held-out list {heldout_hash} is not a {HELDOUT_FORMAT} document")
    return frozenset(tasks)


def add_evaluation(conn: sqlite3.Connection, experiment_id: str, *, subject_hash: str, purpose: str,
                   task_id: str, receipt_id: str, objects=None) -> sqlite3.Row:
    """Record that ``receipt_id`` judged ``subject_hash`` (an ``output`` of the experiment) on
    ``task_id``, with its ``evaluation`` event. Nothing but the receipt carries the result.

    Refused unless the receipt exists, has a verdict, has the same ``task_id`` and is bound to this
    exact artifact (``receipts.subject_hash`` set and equal; a receipt written without a subject
    cannot be cited). A ``heldout`` evaluation needs ``objects`` (the artifact store) to read the
    experiment's held-out list, and its task must be in it. A receipt older than the one already
    newest for ``(experiment, task)`` is refused, so it cannot supersede a newer one."""
    if purpose not in PURPOSES:
        raise LedgerError("purpose must be heldout or live")
    _short_id(task_id, "task_id", max_len=256)
    _short_id(receipt_id, "receipt_id")
    with store._tx(conn):
        exp = _need_experiment(conn, experiment_id)
        store._artifact(conn, "subject_hash", subject_hash, None)
        if conn.execute("SELECT 1 FROM experiment_artifacts WHERE experiment_id=? AND role='output' AND hash=?",
                        (experiment_id, subject_hash)).fetchone() is None:
            raise LedgerError("subject_hash is not an output link of the experiment")
        rec = conn.execute("SELECT task_id, subject_hash, created_at FROM receipts WHERE id=?",
                           (receipt_id,)).fetchone()
        if rec is None:
            raise LedgerError("evaluation needs an oracle receipt: no such receipt")
        if conn.execute("SELECT 1 FROM verdicts WHERE receipt_id=?", (receipt_id,)).fetchone() is None:
            raise LedgerError("evaluation needs an oracle receipt with a verdict")
        if rec[0] != task_id:
            raise LedgerError(f"the receipt is for task {rec[0]!r}, not {task_id!r}")
        if rec[1] is None:
            raise LedgerError("the receipt is not bound to an artifact (no subject_hash); re-verify with "
                              "the subject to cite it")
        if rec[1] != subject_hash:
            raise LedgerError("the receipt judged a different artifact than subject_hash")
        if purpose == "heldout":
            if exp["heldout_hash"] is None:
                raise LedgerError("the experiment has no held-out list")
            if objects is None:
                raise LedgerError("a heldout evaluation needs the artifact store to read the held-out list")
            if task_id not in heldout_tasks(objects, exp["heldout_hash"]):
                raise LedgerError(f"task {task_id!r} is not in the experiment's held-out list")
        newest = conn.execute(
            "SELECT r.created_at FROM evaluations e JOIN receipts r ON r.id = e.receipt_id "
            "WHERE e.experiment_id=? AND e.task_id=? ORDER BY e.id DESC LIMIT 1",
            (experiment_id, task_id)).fetchone()
        if newest is not None and rec[2] < newest[0]:
            raise LedgerError("the receipt is older than the newest one already recorded for this task")
        return store.insert_row(conn, "evaluations", {
            "experiment_id": experiment_id, "subject_hash": subject_hash, "purpose": purpose,
            "task_id": task_id, "receipt_id": receipt_id, "at": float(time.time())})


def evaluations(conn: sqlite3.Connection, experiment_id: str) -> list[sqlite3.Row]:
    """Every evaluation of the experiment, superseded ones included, with the cited verdict."""
    return _rows(conn, "SELECT e.*, v.verdict AS verdict FROM evaluations e LEFT JOIN verdicts v "
                       "ON v.receipt_id = e.receipt_id WHERE e.experiment_id=? ORDER BY e.id", (experiment_id,))


def newest_per_task(conn: sqlite3.Connection, experiment_id: str) -> list[sqlite3.Row]:
    """The newest evaluation per ``(experiment, task)`` (section 3, dispute supersession), with the
    verdict of its receipt. ``decide`` reads only these rows."""
    return _rows(conn, NEWEST_PER_TASK_SQL, (experiment_id,))


def disputed_tasks(conn: sqlite3.Connection, experiment_id: str) -> list[str]:
    """Tasks whose newest receipt is ``ORACLE_DISPUTED`` (the section 6 "hold" rule); a task that
    was re-verified after a dispute is not listed."""
    return [r["task_id"] for r in newest_per_task(conn, experiment_id) if r["verdict"] == "ORACLE_DISPUTED"]


# -- decisions (W2.3, docs/EXPERIMENTS.md sections 5 and 6) ---------------------------------------
_STATUS_EVENTS = ("started", "finished", "failed", "censored")
_NAME_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-")


def incumbent(conn: sqlite3.Connection, target: str) -> str | None:
    """The experiment of the target's newest decision; no other table says so (section 3)."""
    row = conn.execute("SELECT experiment_id FROM decisions WHERE target=? ORDER BY id DESC LIMIT 1",
                       (target,)).fetchone()
    return row[0] if row else None


def decisions(conn: sqlite3.Connection, target: str | None = None) -> list[sqlite3.Row]:
    if target is None:
        return _rows(conn, "SELECT * FROM decisions ORDER BY id", ())
    return _rows(conn, "SELECT * FROM decisions WHERE target=? ORDER BY id", (target,))


def is_finished(conn: sqlite3.Connection, experiment_id: str) -> bool:
    """A ``finished`` event and no ``failed`` or ``censored`` one (default-deny)."""
    types = {r[0] for r in conn.execute(
        "SELECT DISTINCT type FROM experiment_events WHERE experiment_id=? AND type IN ('finished','failed','censored')",
        (experiment_id,))}
    return types == {"finished"}


def _has_output(conn: sqlite3.Connection, experiment_id: str) -> bool:
    return conn.execute("SELECT 1 FROM experiment_artifacts WHERE experiment_id=? AND role='output' LIMIT 1",
                        (experiment_id,)).fetchone() is not None


def _passed_heldout(conn: sqlite3.Connection, experiment_id: str) -> bool:
    return any(r["purpose"] == "heldout" and r["verdict"] == "PASS" for r in newest_per_task(conn, experiment_id))


def meets_floor(conn: sqlite3.Connection, experiment_id: str) -> bool:
    """The hard floor no actor passes: an ``output`` link and a passed held-out evaluation (newest
    receipt per task)."""
    return _has_output(conn, experiment_id) and _passed_heldout(conn, experiment_id)


def evidence(conn: sqlite3.Connection, experiment_id: str, objects) -> tuple:
    """``(promotion.Evidence, evaluation ids used)`` for one experiment, from the newest receipt per
    held-out task only. ``objects`` reads the frozen held-out list; unreadable means refused."""
    exp = _need_experiment(conn, experiment_id)
    tasks: frozenset[str] = frozenset()
    if exp["heldout_hash"] is not None:
        if objects is None:
            raise LedgerError("deciding needs the artifact store to read the held-out list")
        tasks = heldout_tasks(objects, exp["heldout_hash"])
    rows = [r for r in newest_per_task(conn, experiment_id) if r["purpose"] == "heldout"]
    ev = promotion.Evidence(lineage=_has_output(conn, experiment_id), finished=is_finished(conn, experiment_id),
                  heldout_hash=exp["heldout_hash"], heldout_tasks=tasks,
                  results=tuple((r["task_id"], r["verdict"]) for r in rows))
    return ev, [r["id"] for r in rows]


def live_results(conn: sqlite3.Connection, experiment_id: str) -> tuple[list[tuple[str, str | None]], list[int]]:
    """Live verdicts (newest receipt per task) in the order they were recorded, with their ids."""
    rows = sorted((r for r in newest_per_task(conn, experiment_id) if r["purpose"] == "live"), key=lambda r: r["id"])
    return [(r["task_id"], r["verdict"]) for r in rows], [r["id"] for r in rows]


def _check_actor(actor: object, action: str, target: str) -> str:
    if not isinstance(actor, str):
        raise LedgerError("actor must be human:<name> or rule:<id>")
    kind, sep, name = actor.partition(":")
    if not sep or kind not in ("human", "rule") or not 0 < len(name) <= 64 or any(ch not in _NAME_CHARS for ch in name):
        raise LedgerError("actor must be human:<name> or rule:<id>")
    if kind == "rule":
        if actor not in promotion.RULES:
            raise LedgerError(f"{actor} is not a registered rule (known: {', '.join(sorted(promotion.RULES))})")
        if promotion.RULES[actor] != action:
            raise LedgerError(f"{actor} records {promotion.RULES[actor]} decisions, not {action}")
        prefix = promotion.RULE_TARGET_PREFIX.get(actor)
        if prefix is not None and not target.startswith(prefix):
            raise LedgerError(f"{actor} decides only {prefix} targets")
    return kind


def add_decision(conn: sqlite3.Connection, action: str, *, actor: str, experiment_id: str | None = None,
                 target: str | None = None, override: bool = False, note: str | None = None, objects=None,
                 thresholds=None) -> sqlite3.Row:
    """The only code path that records a promotion or a rollback (section 5).

    ``promote``: re-runs ``promotion.decide`` on the stored evidence and records only a ``promote``
    result, or a ``human:`` override (``override=True``) of a ``hold`` that meets the floor (an
    output link and a passed held-out evaluation). A target's first promotion is a human override
    of a ``baseline`` experiment. ``reject`` is never overridden.

    ``rollback``: restores ``experiment_id`` (default: the incumbent the current one replaced), which
    must have been promoted for ``target`` before. A ``rule:`` rollback needs ``rollback_due``; a
    ``human:`` may roll back at any time (``overridden`` = 1 when the rule did not call for it).

    Every refusal raises ``LedgerError`` and records nothing."""
    if action not in ("promote", "rollback"):
        raise LedgerError("action must be promote or rollback")
    if not isinstance(override, bool):
        raise LedgerError("override is True or False")
    thresholds = promotion.DEFAULTS if thresholds is None else thresholds
    if not isinstance(thresholds, promotion.Thresholds):
        raise LedgerError("thresholds must be a promotion.Thresholds")
    if note is not None:
        if not isinstance(note, str):
            raise LedgerError("note must be a short string")
        store._check_short(note, "note")
    with store._tx(conn):
        if action == "promote":
            values = _promotion_values(conn, actor=actor, experiment_id=experiment_id, target=target,
                                       override=override, objects=objects, thresholds=thresholds)
        else:
            values = _rollback_values(conn, actor=actor, experiment_id=experiment_id, target=target,
                                      override=override, thresholds=thresholds)
        values.update(action=action, actor=actor, thresholds_json=thresholds.to_json(), note=note,
                      chain_head=store.head(conn), decided_at=float(time.time()))
        return store.insert_row(conn, "decisions", values, _writer=store._DECISION_WRITER)


def _promotion_values(conn, *, actor, experiment_id, target, override, objects, thresholds) -> dict:
    exp = _need_experiment(conn, experiment_id)
    if exp["kind"] not in store.PROMOTABLE or exp["target"] is None:
        raise LedgerError(f"a {exp['kind']} experiment cannot be promoted")
    if target is not None and target != exp["target"]:
        raise LedgerError(f"the experiment's target is {exp['target']}, not {target}")
    target = exp["target"]
    kind = _check_actor(actor, "promote", target)
    current = incumbent(conn, target)
    if current == experiment_id:
        raise LedgerError(f"{experiment_id} is already the incumbent of {target}")
    cand, ids = evidence(conn, experiment_id, objects)
    inc = None
    if current is not None:
        inc, inc_ids = evidence(conn, current, objects)
        ids = ids + inc_ids
    result = promotion.decide(cand, inc, thresholds)
    overridden = 0
    if result.action != promotion.PROMOTE:
        if kind == "rule":
            raise LedgerError(f"refused: decide returned {result.action} ({'; '.join(result.reasons)})")
        if result.action == promotion.REJECT:
            raise LedgerError(f"refused: decide rejected the candidate ({'; '.join(result.reasons)}); "
                              "a reject cannot be overridden")
        if not override:
            raise LedgerError(f"refused: decide returned hold ({'; '.join(result.reasons)}); "
                              "a human may promote it only with an explicit override")
        if current is None and exp["kind"] != "baseline":
            raise LedgerError("a target's first promotion must be a baseline experiment")
        overridden = 1
    elif override:
        raise LedgerError("override is only for a held candidate; decide returned promote")
    if not meets_floor(conn, experiment_id):
        raise LedgerError("promotion needs an output link and a passed held-out evaluation")
    return {"target": target, "experiment_id": experiment_id, "previous_id": current,
            "rule_result_json": result.to_json(), "evidence_json": store._canon(sorted(ids)),
            "overridden": overridden}


def _rollback_values(conn, *, actor, experiment_id, target, override, thresholds) -> dict:
    if not store._is_target(target):
        raise LedgerError("a rollback names its target, such as adapter:<name>")
    if override:
        raise LedgerError("a rollback takes no override; a human may roll back at any time")
    kind = _check_actor(actor, "rollback", target)
    newest = conn.execute("SELECT experiment_id, previous_id FROM decisions WHERE target=? ORDER BY id DESC LIMIT 1",
                          (target,)).fetchone()
    if newest is None:
        raise LedgerError(f"{target} has no incumbent to roll back")
    current, previous = newest
    to = previous if experiment_id is None else experiment_id
    if to is None:
        raise LedgerError(f"{target} has no previous incumbent")
    _need_experiment(conn, to)
    if to == current:
        raise LedgerError(f"{to} is already the incumbent of {target}")
    if conn.execute("SELECT 1 FROM decisions WHERE target=? AND experiment_id=? AND action='promote'",
                    (target, to)).fetchone() is None:
        raise LedgerError(f"{to} was never promoted for {target}")
    live_new, new_ids = live_results(conn, current)
    live_prev, prev_ids = live_results(conn, to)
    result = promotion.rollback_result(live_new, live_prev, thresholds)
    if kind == "rule" and not result["rollback_due"]:
        raise LedgerError("refused: rollback_due is false (the live pass rate did not drop beyond the margin)")
    return {"target": target, "experiment_id": to, "previous_id": current,
            "rule_result_json": store._canon(result), "evidence_json": store._canon(sorted(new_ids + prev_ids)),
            "overridden": 0 if result["rollback_due"] else 1}


# -- usable (section 5 rule 6) ---------------------------------------------------------------------
EVALUATION_PURPOSE = "evaluation"
# the only module allowed to pass purpose="evaluation" (W5.B3; a static test checks every caller)
EVALUATION_CALLERS = ("src/hera/train/evaluate.py",)


def usable(conn: sqlite3.Connection, content_hash: str, purpose: str, experiment_id: str | None = None,
           task_id: str | None = None, *, objects=None) -> bool:
    """May ``content_hash`` (an adapter, prompt or rule table) be loaded for ``purpose``? Never raises;
    anything uncertain is False (README rule 4).

    - ``purpose="evaluation"`` (only from the W5.B3 evaluation module, in a scratch worktree whose
      output is never applied): ``content_hash`` is an ``output`` of ``experiment_id``, that
      experiment is ``finished``, and ``task_id`` is in its frozen held-out list (read through
      ``objects``).
    - any other purpose: ``content_hash`` is an ``output`` of an experiment (``experiment_id`` if
      given) that is the incumbent of its target and meets the floor (a passed held-out evaluation)."""
    try:
        if not isinstance(purpose, str) or not purpose or not store._is_hash(content_hash):
            return False
        if purpose == EVALUATION_PURPOSE:
            if not isinstance(experiment_id, str) or not isinstance(task_id, str) or objects is None:
                return False
            exp = store.get(conn, experiment_id)
            if exp is None or exp["heldout_hash"] is None or not is_finished(conn, experiment_id):
                return False
            if conn.execute("SELECT 1 FROM experiment_artifacts WHERE experiment_id=? AND role='output' AND hash=?",
                            (experiment_id, content_hash)).fetchone() is None:
                return False
            return task_id in heldout_tasks(objects, exp["heldout_hash"])
        if experiment_id is not None and not isinstance(experiment_id, str):
            return False
        producers = [r[0] for r in conn.execute(
            "SELECT DISTINCT a.experiment_id FROM experiment_artifacts a WHERE a.role='output' AND a.hash=?",
            (content_hash,))]
        for exp_id in sorted(producers):
            if experiment_id is not None and exp_id != experiment_id:
                continue
            exp = store.get(conn, exp_id)
            if exp is None or exp["target"] is None:
                continue
            if incumbent(conn, exp["target"]) == exp_id and _passed_heldout(conn, exp_id):
                return True
        return False
    except (LedgerError, sqlite3.Error):
        return False
