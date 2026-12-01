"""Experiment ledger store: schema v9 rows and their hash-chained events (docs/EXPERIMENTS.md 3, 4).

Every ledger row is written together with its event in one transaction (``insert_row``), so the
chain covers the rows: ``verify`` recomputes the chain and checks each row of the five row tables
against the payload of its event. Like ``privacy/translog.py`` this makes silent edits detectable;
it is not proof against someone who controls the machine.

W2.1 owns ``create``, ``link``, ``append``, ``verify`` and the readers. The W2.2 and W2.3 recorders
(contributions, evaluations, decisions) write their rows through ``insert_row``.
"""
from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import time
import uuid
from contextlib import contextmanager

GENESIS = "0" * 64
MAX_DEPTH = 64                      # ancestors an experiment may have (section 3)
MAX_PAYLOAD = 4096                  # bytes of payload_json of a free event (section 3)
MAX_ROW_PAYLOAD = 1 << 20           # a row event carries its stored row (store/db.py v14 CHECK)
MAX_STRING = 256                    # a free event holds identifiers and short names only

KINDS = ("baseline", "dataset", "lora", "routing", "prompt", "rl", "diloco", "group")
PROMOTABLE = ("baseline", "lora", "routing", "prompt", "rl", "diloco")
NO_BASE_MODEL = ("routing", "prompt", "dataset", "group")
NEEDS_BASE_MODEL = ("lora", "rl", "diloco")
NO_TARGET_OK = ("dataset", "group")
ROLES = ("input", "output")

# table -> (event type, key columns); each row of these tables has exactly one event of that type
ROW_EVENTS: dict[str, tuple[str, tuple[str, ...]]] = {
    "experiments": ("created", ("id",)),
    "experiment_artifacts": ("linked", ("experiment_id", "role", "name", "hash")),
    "worker_contributions": ("contribution", ("id",)),
    "evaluations": ("evaluation", ("id",)),
    "decisions": ("decision", ("id",)),
}
_ROW_TYPES = {t: table for table, (t, _) in ROW_EVENTS.items()}
FREE_EVENTS = ("started", "metric", "checkpoint", "finished", "failed", "censored", "note")
EVENT_TYPES = tuple(_ROW_TYPES) + FREE_EVENTS


class LedgerError(ValueError):
    """A ledger write was refused before it reached the database."""


def _canon(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(prev_hash: str, at: float, experiment_id: str, type_: str, payload_json: str) -> str:
    body = json.dumps([at, experiment_id, type_, payload_json], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256((prev_hash + body).encode("utf-8")).hexdigest()


def _is_hash(value: object) -> bool:
    return (isinstance(value, str) and len(value) == 64
            and all(ch in "0123456789abcdef" for ch in value))


def _is_hex(value: object, lengths: tuple[int, ...]) -> bool:
    return (isinstance(value, str) and len(value) in lengths
            and all(ch in "0123456789abcdef" for ch in value))


def _is_target(value: object) -> bool:
    if not isinstance(value, str):
        return False
    head, sep, tail = value.partition(":")
    return bool(sep and head and tail)


@contextmanager
def _tx(conn: sqlite3.Connection):
    """One write transaction, or a savepoint inside the caller's (same pattern as artifacts.index)."""
    nested = conn.in_transaction
    conn.execute("SAVEPOINT experiment_ledger" if nested else "BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        if conn.in_transaction:
            if nested:
                conn.execute("ROLLBACK TO experiment_ledger")
                conn.execute("RELEASE experiment_ledger")
            else:
                conn.execute("ROLLBACK")
        raise
    conn.execute("RELEASE experiment_ledger" if nested else "COMMIT")


# -- events ----------------------------------------------------------------------------------------
def head(conn: sqlite3.Connection) -> str:
    """The newest ``this_hash`` (``GENESIS`` for an empty chain)."""
    row = conn.execute("SELECT this_hash FROM experiment_events ORDER BY seq DESC LIMIT 1").fetchone()
    return row[0] if row else GENESIS


def _write_event(conn: sqlite3.Connection, experiment_id: str, type_: str, payload: dict, *,
                 limit: int = MAX_PAYLOAD) -> int:
    """Append one event; the caller holds the write transaction. Returns its seq. ``limit`` is
    raised to ``MAX_ROW_PAYLOAD`` only for row events (``insert_row``)."""
    try:
        payload_json = _canon(payload)
    except (TypeError, ValueError) as exc:
        raise LedgerError(f"event payload is not canonical JSON: {exc}") from None
    if len(payload_json.encode("utf-8")) > limit:
        raise LedgerError(f"event payload is over {limit} bytes")
    at = float(time.time())
    prev = head(conn)
    this = _digest(prev, at, experiment_id, type_, payload_json)
    cur = conn.execute(
        "INSERT INTO experiment_events(experiment_id,at,type,payload_json,prev_hash,this_hash) "
        "VALUES(?,?,?,?,?,?)", (experiment_id, at, type_, payload_json, prev, this))
    return cur.lastrowid


def _check_short(value, where: str, depth: int = 0) -> None:
    """Identifiers, numbers and short names only: never task text, file contents or paths."""
    if depth > 4:
        raise LedgerError(f"{where}: nested too deeply")
    if value is None or isinstance(value, bool):
        return
    if isinstance(value, int):
        if abs(value) > 2 ** 53:
            raise LedgerError(f"{where}: integer too large")
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise LedgerError(f"{where}: not a finite number")
        return
    if isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            raise LedgerError(f"{where}: not valid Unicode text") from None
        if len(value) > MAX_STRING or any(ch in value for ch in "/\\") or any(
                ord(ch) < 32 or ord(ch) == 127 for ch in value):
            raise LedgerError(f"{where}: only identifiers and short names (no paths, no text)")
        return
    if isinstance(value, (list, tuple)):
        for i, item in enumerate(value):
            _check_short(item, f"{where}[{i}]", depth + 1)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise LedgerError(f"{where}: keys must be strings")
            _check_short(key, f"{where} key", depth + 1)
            _check_short(item, f"{where}.{key}", depth + 1)
        return
    raise LedgerError(f"{where}: unsupported value {type(value).__name__}")


def _check_metric(payload: dict) -> None:
    if set(payload) != {"step", "name", "value"}:
        raise LedgerError('a metric payload is {"step":int,"name":str,"value":number}')
    step, name, value = payload["step"], payload["name"], payload["value"]
    if not isinstance(step, int) or isinstance(step, bool) or step < 0:
        raise LedgerError("metric step must be a non-negative integer")
    if not isinstance(name, str) or not name:
        raise LedgerError("metric name must be a non-empty string")
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value):
        raise LedgerError("metric value must be a finite number")


def append(conn: sqlite3.Connection, experiment_id: str, type_: str, payload: dict | None = None) -> int:
    """Append a free event (``started``, ``metric``, ``checkpoint``, ``finished``, ``failed``,
    ``censored``, ``note``) to an existing experiment; return its seq. Row events (``created``,
    ``linked``, ``contribution``, ``evaluation``, ``decision``) are written only with their rows."""
    if type_ in _ROW_TYPES:
        raise LedgerError(f"{type_!r} events are written only together with their ledger row")
    if type_ not in FREE_EVENTS:
        raise LedgerError(f"unknown event type: {type_!r}")
    payload = {} if payload is None else payload
    if not isinstance(payload, dict):
        raise LedgerError("an event payload is a JSON object")
    _check_short(payload, "payload")
    if type_ == "metric":
        _check_metric(payload)
    with _tx(conn):
        if get(conn, experiment_id) is None:
            raise LedgerError(f"no such experiment: {experiment_id!r}")
        return _write_event(conn, experiment_id, type_, payload)


# Held only by ``records.add_decision``: the single code path that records a decision (section 5).
_DECISION_WRITER = object()


def insert_row(conn: sqlite3.Connection, table: str, values: dict, *, _writer: object = None) -> sqlite3.Row:
    """Insert one ledger row and its event (payload = the row as stored) in one transaction.

    The schema's CHECKs and triggers apply; a refused row writes no event and a failed event write
    leaves no row. ``decisions`` rows are refused here unless written by ``records.add_decision``,
    which re-runs the promotion rule first."""
    if table not in ROW_EVENTS:
        raise LedgerError(f"not a ledger row table: {table!r}")
    if table == "decisions" and _writer is not _DECISION_WRITER:
        raise LedgerError("decisions are recorded only by records.add_decision")
    type_ = ROW_EVENTS[table][0]
    cols = list(values)
    if not cols or any(not c.replace("_", "").isalnum() for c in cols):
        raise LedgerError("bad column names")
    with _tx(conn):
        cur = conn.execute(f"INSERT INTO {table}({','.join(cols)}) VALUES({','.join('?' * len(cols))})",
                           tuple(values[c] for c in cols))
        cur = conn.execute(f"SELECT * FROM {table} WHERE rowid=?", (cur.lastrowid,))
        cur.row_factory = sqlite3.Row
        row = cur.fetchone()
        stored = dict(row)
        _write_event(conn, stored["id"] if table == "experiments" else stored["experiment_id"], type_, stored,
                     limit=MAX_ROW_PAYLOAD)
    return row


# -- experiments -----------------------------------------------------------------------------------
def new_id() -> str:
    """Not content-derived: two runs with the same inputs are still two experiments."""
    return "exp-" + uuid.uuid4().hex


def ancestors(conn: sqlite3.Connection, parent: str | None, *, start: str | None = None) -> list[str]:
    """The parent chain from ``parent`` up to its root; refuses a missing parent, a loop or more
    than ``MAX_DEPTH`` ancestors."""
    chain: list[str] = []
    seen = {start} if start is not None else set()
    current = parent
    while current is not None:
        if current in seen:
            raise LedgerError(f"parent chain loops at {current!r}")
        seen.add(current)
        chain.append(current)
        if len(chain) > MAX_DEPTH:
            raise LedgerError(f"parent chain is deeper than {MAX_DEPTH}")
        row = conn.execute("SELECT parent FROM experiments WHERE id=?", (current,)).fetchone()
        if row is None:
            raise LedgerError(f"no such parent experiment: {current!r}")
        current = row[0]
    return chain


def _artifact(conn: sqlite3.Connection, field: str, value: str, kinds: tuple[str, ...] | None):
    if not _is_hash(value):
        raise LedgerError(f"{field} must be 64 lower-case hex characters")
    row = conn.execute("SELECT kind, created FROM artifacts WHERE hash=?", (value,)).fetchone()
    if row is None:
        raise LedgerError(f"{field} is not an indexed artifact: {value}")
    if kinds is not None and row[0] not in kinds:
        raise LedgerError(f"{field} must be an artifact of kind {' or '.join(kinds)}, not {row[0]}")
    return row


def create(conn: sqlite3.Connection, *, kind: str, code_commit: str, config_hash: str,
           target: str | None = None, parent: str | None = None, base_model_hash: str | None = None,
           dataset_hash: str | None = None, heldout_hash: str | None = None) -> str:
    """Record a new experiment and its ``created`` event; return its id."""
    if kind not in KINDS:
        raise LedgerError(f"unknown experiment kind: {kind!r}")
    if target is None:
        if kind not in NO_TARGET_OK:
            raise LedgerError(f"a {kind} experiment needs a target such as adapter:<name>")
    elif not _is_target(target):
        raise LedgerError(f"target must look like <type>:<name>, got {target!r}")
    if not _is_hex(code_commit, (40, 64)):
        raise LedgerError("code_commit must be a 40 or 64 character lower-case hex commit id")
    if base_model_hash is not None and kind in NO_BASE_MODEL:
        raise LedgerError(f"a {kind} experiment has no base model")
    if base_model_hash is None and kind in NEEDS_BASE_MODEL:
        raise LedgerError(f"a {kind} experiment needs base_model_hash")
    if heldout_hash is None and kind in PROMOTABLE:
        raise LedgerError(f"a {kind} experiment needs a frozen held-out list (heldout_hash)")
    exp_id = new_id()
    with _tx(conn):
        created = float(time.time())
        _artifact(conn, "config_hash", config_hash, ("config",))
        if base_model_hash is not None:
            _artifact(conn, "base_model_hash", base_model_hash, ("weights", "checkpoint"))
        if dataset_hash is not None:
            _artifact(conn, "dataset_hash", dataset_hash, None)
        if heldout_hash is not None:
            row = _artifact(conn, "heldout_hash", heldout_hash, ("dataset",))
            if row[1] > created:
                raise LedgerError("the held-out list was indexed after the experiment was created")
        ancestors(conn, parent, start=exp_id)
        insert_row(conn, "experiments", {
            "id": exp_id, "parent": parent, "kind": kind, "target": target, "code_commit": code_commit,
            "config_hash": config_hash, "base_model_hash": base_model_hash, "dataset_hash": dataset_hash,
            "heldout_hash": heldout_hash, "created": created})
    return exp_id


def link(conn: sqlite3.Connection, experiment_id: str, role: str, name: str, content_hash: str) -> sqlite3.Row:
    """Record that an experiment read (``input``) or wrote (``output``) an indexed artifact. An
    ``output`` link is refused once the experiment has a ``finished`` event: what it produced is fixed
    when it finishes, so nothing can be added later to an output that was evaluated or promoted."""
    if role not in ROLES:
        raise LedgerError("role must be input or output")
    if (not isinstance(name, str) or not 0 < len(name) <= 64
            or any(ch not in "abcdefghijklmnopqrstuvwxyz0123456789._-" for ch in name)):
        raise LedgerError("link name must be a short lower-case name such as adapter or train-split")
    with _tx(conn):
        if get(conn, experiment_id) is None:
            raise LedgerError(f"no such experiment: {experiment_id!r}")
        if role == "output" and conn.execute(
                "SELECT 1 FROM experiment_events WHERE experiment_id=? AND type='finished' LIMIT 1",
                (experiment_id,)).fetchone() is not None:
            raise LedgerError(f"experiment {experiment_id} is finished: no output link may be added")
        _artifact(conn, "hash", content_hash, None)
        return insert_row(conn, "experiment_artifacts", {
            "experiment_id": experiment_id, "role": role, "name": name, "hash": content_hash,
            "at": float(time.time())})


# -- readers ---------------------------------------------------------------------------------------
def get(conn: sqlite3.Connection, experiment_id: str) -> sqlite3.Row | None:
    cur = conn.execute("SELECT * FROM experiments WHERE id=?", (experiment_id,))
    cur.row_factory = sqlite3.Row
    return cur.fetchone()


def links(conn: sqlite3.Connection, experiment_id: str, role: str | None = None) -> list[sqlite3.Row]:
    sql = "SELECT * FROM experiment_artifacts WHERE experiment_id=?"
    args: tuple = (experiment_id,)
    if role is not None:
        sql, args = sql + " AND role=?", args + (role,)
    cur = conn.execute(sql + " ORDER BY at, role, name, hash", args)
    cur.row_factory = sqlite3.Row
    return cur.fetchall()


def events(conn: sqlite3.Connection, experiment_id: str | None = None) -> list[sqlite3.Row]:
    if experiment_id is None:
        cur = conn.execute("SELECT * FROM experiment_events ORDER BY seq")
    else:
        cur = conn.execute("SELECT * FROM experiment_events WHERE experiment_id=? ORDER BY seq",
                           (experiment_id,))
    cur.row_factory = sqlite3.Row
    return cur.fetchall()


# -- verification ----------------------------------------------------------------------------------
def verify(conn: sqlite3.Connection) -> tuple[bool, int | None]:
    """Return ``(ok, first_bad_seq)``.

    Recomputes the chain, then checks that every row of the five row tables equals the payload of
    exactly one event of its type (same experiment). ``first_bad_seq`` is the lowest seq of a broken
    link, an edited event or an event whose row was edited, removed or duplicated; it is ``None``
    with ``ok`` False only when the fault is a row that has no event at all. All reads come from one
    snapshot, so a concurrent writer cannot make an intact ledger look broken."""
    own = not conn.in_transaction
    if own:
        conn.execute("BEGIN")
    try:
        return _verify_snapshot(conn)
    finally:
        if own:
            conn.execute("ROLLBACK")


def _verify_snapshot(conn: sqlite3.Connection) -> tuple[bool, int | None]:
    bad: list[int] = []
    prev = GENESIS
    row_events: dict[str, list[sqlite3.Row]] = {table: [] for table in ROW_EVENTS}
    for ev in events(conn):
        try:      # a value edited in from a SQLite shell (a BLOB, inf) is tampering, not a crash
            digest = _digest(prev, ev["at"], ev["experiment_id"], ev["type"], ev["payload_json"])
        except (TypeError, ValueError):
            digest = None
        if ev["prev_hash"] != prev or ev["this_hash"] != digest:
            bad.append(ev["seq"])
            break
        prev = ev["this_hash"]
    for ev in events(conn):
        table = _ROW_TYPES.get(ev["type"])
        if table is not None:
            row_events[table].append(ev)
    orphan_row = False
    for table, (_, key_cols) in ROW_EVENTS.items():
        cur = conn.execute(f"SELECT * FROM {table}")
        cur.row_factory = sqlite3.Row
        rows = {tuple(r[k] for k in key_cols): dict(r) for r in cur}
        matched: set[tuple] = set()
        for ev in row_events[table]:
            try:
                payload = json.loads(ev["payload_json"])
                key = tuple(payload[k] for k in key_cols)
                stored = rows.get(key)
            except (ValueError, TypeError, KeyError):
                bad.append(ev["seq"])
                continue
            owner = None if stored is None else (stored["id"] if table == "experiments"
                                                  else stored["experiment_id"])
            try:
                same = stored is not None and _canon(stored) == _canon(payload)
            except (TypeError, ValueError):
                same = False
            if key in matched or not same or owner != ev["experiment_id"]:
                bad.append(ev["seq"])
                continue
            matched.add(key)
        if set(rows) - matched:
            orphan_row = True
    if bad:
        return False, min(bad)
    if orphan_row:
        return False, None
    return True, None
