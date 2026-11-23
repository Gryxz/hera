"""Read-only ledger accessor (SEC.1b; docs/EXPERIMENTS.md sections 3, 5 and 7).

The ledger reads that advice code needs (``decide/`` loads its policy through ``incumbent`` and
``usable``) and nothing that writes. This module imports ``experiments.store`` only, so a module
that imports ``read`` holds no path to the recorders (``records.add_decision`` and friends) or to
``promotion.decide``: ``tests/test_authority_isolation.py`` (SEC.1 rule 1) refuses any import chain
from ``decide/`` to ``experiments.records`` or ``experiments.promotion``.

``records`` re-exports every public name here, so ``records.incumbent`` and ``records.usable`` (and
``hera.experiments.incumbent``/``usable``) are these same functions.
"""
from __future__ import annotations

import json
import sqlite3

from . import store
from .store import LedgerError

HELDOUT_FORMAT = "hera-heldout/1"

NEWEST_PER_TASK_SQL = (
    "SELECT e.*, v.verdict AS verdict FROM evaluations e LEFT JOIN verdicts v ON v.receipt_id = e.receipt_id "
    "WHERE e.experiment_id = ? AND e.id = (SELECT MAX(e2.id) FROM evaluations e2 "
    "WHERE e2.experiment_id = e.experiment_id AND e2.task_id = e.task_id) ORDER BY e.task_id")


def _rows(conn: sqlite3.Connection, sql: str, args: tuple) -> list[sqlite3.Row]:
    cur = conn.execute(sql, args)
    cur.row_factory = sqlite3.Row
    return cur.fetchall()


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


def newest_per_task(conn: sqlite3.Connection, experiment_id: str) -> list[sqlite3.Row]:
    """The newest evaluation per ``(experiment, task)`` (section 3, dispute supersession), with the
    verdict of its receipt. ``decide`` reads only these rows."""
    return _rows(conn, NEWEST_PER_TASK_SQL, (experiment_id,))


def incumbent(conn: sqlite3.Connection, target: str) -> str | None:
    """The experiment of the target's newest decision; no other table says so (section 3)."""
    row = conn.execute("SELECT experiment_id FROM decisions WHERE target=? ORDER BY id DESC LIMIT 1",
                       (target,)).fetchone()
    return row[0] if row else None


def is_finished(conn: sqlite3.Connection, experiment_id: str) -> bool:
    """A ``finished`` event and no ``failed`` or ``censored`` one (default-deny)."""
    types = {r[0] for r in conn.execute(
        "SELECT DISTINCT type FROM experiment_events WHERE experiment_id=? AND type IN ('finished','failed','censored')",
        (experiment_id,))}
    return types == {"finished"}


def _passed_heldout(conn: sqlite3.Connection, experiment_id: str) -> bool:
    return any(r["purpose"] == "heldout" and r["verdict"] == "PASS" for r in newest_per_task(conn, experiment_id))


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
