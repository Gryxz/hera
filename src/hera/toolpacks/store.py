"""Tool pack store (TP.2): import, load, decide and the usable check (docs/TOOLS.md sections 4, 6, 10).

A pack's bytes are its canonical form, stored with ``LocalArtifactStore.put`` and indexed as an
artifact of kind ``config``, origin ``local:toolpack``, label ``sensitive``. The ``tool_packs`` row says
which artifacts are packs; ``tool_pack_decisions`` is append-only and its row with the greatest ``id``
(never the greatest ``decided_at``) is the pack's state. Loading always re-hashes the object and parses
it again strictly, so a corrupt stored pack is never offered.

This is the only module that may write ``tool_packs`` or ``tool_pack_decisions`` (a static test checks
all of ``src/hera``), and only ``hera/cli.py`` may import ``import_pack`` or ``decide``.
"""
from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass

from ..artifacts import index
from ..artifacts.store import ArtifactCorrupt, ArtifactNotFound, LocalArtifactStore, check_id
from . import pack as P

KIND = "config"
ORIGIN = "local:toolpack"
MAX_DECIDER_CHARS = 80
MAX_NOTE_CHARS = 500


class PackNotFound(ValueError):
    """No ``tool_packs`` row for that hash."""


class PackCorrupt(Exception):
    """The stored object is missing, does not hash to its key, or is not a strict canonical pack."""


@dataclass(frozen=True)
class StoredPack:
    hash: str
    name: str
    kind: str
    host: str | None
    imported_at: float


@dataclass(frozen=True)
class Decision:
    id: int
    pack_hash: str
    decision: str                       # approved | rejected
    decider: str
    note: str | None
    may_leave_machine: bool | None
    decided_at: float

    def to_pack_decision(self) -> P.PackDecision:
        """For ``pack.render``'s approval footer."""
        return P.PackDecision(self.decision, self.decider, self.note, self.may_leave_machine)


def _store(store) -> LocalArtifactStore:
    return store if store is not None else LocalArtifactStore()


def _line(value, field: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field}: must be a non-empty string")
    if len(value) > limit:
        raise ValueError(f"{field}: at most {limit} characters")
    if not value.isprintable():
        raise ValueError(f"{field}: must be one line of printable text")
    return value


def _host(p: P.ToolPack) -> str | None:
    return p.http.host if p.http is not None else None


def _stored(row) -> StoredPack:
    return StoredPack(row[0], row[1], row[2], row[3], row[4])


def _decision(row) -> Decision:
    return Decision(row[0], row[1], row[2], row[3], row[4], None if row[5] is None else bool(row[5]), row[6])


# ---- import and load ---------------------------------------------------------------------------------
def import_pack(conn: sqlite3.Connection, p: P.ToolPack | bytes, *, store=None) -> str:
    """Store a pack (a parsed pack, or the bytes of a pack file, parsed strictly) and return its hash.
    Importing the same content again changes nothing: one object, one index row, one ``tool_packs`` row."""
    if isinstance(p, (bytes, bytearray)):
        p = P.parse_pack(bytes(p))
    if not isinstance(p, P.ToolPack):
        raise TypeError("import_pack takes a ToolPack or the bytes of a pack file")
    st = _store(store)
    data = P.canonical_bytes(p)
    h = P.pack_hash(p)
    if st.put(data) != h:                               # cannot happen: put hashes the same bytes
        raise PackCorrupt("stored pack does not hash to its canonical form")
    nested = conn.in_transaction
    conn.execute("SAVEPOINT toolpack_import" if nested else "BEGIN IMMEDIATE")
    try:
        index.record(conn, st, h, kind=KIND, label=None, origin=ORIGIN)
        row = conn.execute("SELECT hash, name, kind, host, imported_at FROM tool_packs WHERE hash=?",
                           (h,)).fetchone()
        if row is None:
            conn.execute("INSERT INTO tool_packs(hash, name, kind, host, imported_at) VALUES (?,?,?,?,?)",
                         (h, p.name, p.kind, _host(p), time.time()))
        elif (row[1], row[2], row[3]) != (p.name, p.kind, _host(p)):
            raise PackCorrupt("tool_packs row differs from the pack's content")
    except BaseException:
        if conn.in_transaction:
            if nested:
                conn.execute("ROLLBACK TO toolpack_import")
                conn.execute("RELEASE toolpack_import")
            else:
                conn.execute("ROLLBACK")
        raise
    conn.execute("RELEASE toolpack_import" if nested else "COMMIT")
    return h


def stored(conn: sqlite3.Connection, h: str) -> StoredPack:
    """The ``tool_packs`` row. PackNotFound if the hash was never imported."""
    row = conn.execute("SELECT hash, name, kind, host, imported_at FROM tool_packs WHERE hash=?",
                       (check_id(h),)).fetchone()
    if row is None:
        raise PackNotFound("unknown tool pack: import it with `hera tool import FILE`")
    return _stored(row)


def get_pack(conn: sqlite3.Connection, h: str, *, store=None) -> P.ToolPack:
    """The stored pack, re-hashed and parsed again strictly. PackNotFound if never imported;
    PackCorrupt if the object is missing, altered or not exactly the canonical form of its row."""
    row = stored(conn, h)
    try:
        data = _store(store).get(row.hash)                  # re-hashes the object
    except (ArtifactCorrupt, ArtifactNotFound):
        raise PackCorrupt("stored tool pack is missing or does not match its hash") from None
    try:
        p = P.parse_canonical(data)
    except ValueError:
        raise PackCorrupt("stored tool pack is not a valid pack") from None
    if P.canonical_bytes(p) != data or (p.name, p.kind, _host(p)) != (row.name, row.kind, row.host):
        raise PackCorrupt("stored tool pack is not the canonical form of its row")
    return p


# ---- decisions -----------------------------------------------------------------------------------------
def latest_decision(conn: sqlite3.Connection, h: str) -> Decision | None:
    """The decision with the greatest id (MAX(id)), never the latest ``decided_at``."""
    h = check_id(h)
    row = conn.execute(
        "SELECT id, pack_hash, decision, decider, note, may_leave_machine, decided_at FROM tool_pack_decisions "
        "WHERE id = (SELECT MAX(id) FROM tool_pack_decisions WHERE pack_hash=?)", (h,)).fetchone()
    return _decision(row) if row is not None else None


def state(conn: sqlite3.Connection, h: str) -> tuple[str, Decision | None]:
    """``("none", None)`` before any decision, else ``("approved" | "rejected", the latest decision)``."""
    d = latest_decision(conn, h)
    return (P.NOT_APPROVED, None) if d is None else (d.decision, d)


def decisions(conn: sqlite3.Connection, h: str) -> list[Decision]:
    """Every decision of a pack, oldest first."""
    return [_decision(r) for r in conn.execute(
        "SELECT id, pack_hash, decision, decider, note, may_leave_machine, decided_at FROM tool_pack_decisions "
        "WHERE pack_hash=? ORDER BY id", (check_id(h),))]


def decide(conn: sqlite3.Connection, h: str, decision: str, decider: str, *, note: str | None = None,
           may_leave_machine: bool | None = None, store=None) -> Decision:
    """Append a decision; the latest counts and every one stays on record. The decider is a person
    (``human:<name>``). An approval needs an explicit ``may_leave_machine`` (an http pack only True) and
    is refused if the stored object fails to load; a rejection needs a note and carries no flag."""
    h = check_id(h)
    if decision not in (P.APPROVED, P.REJECTED):
        raise ValueError("decision: must be 'approved' or 'rejected'")
    if not isinstance(decider, str) or not decider.startswith("human:") or not decider[len("human:"):].strip():
        raise ValueError("decider: must be a person, written human:<name>")
    _line(decider, "decider", MAX_DECIDER_CHARS)
    row = stored(conn, h)
    if decision == P.APPROVED:
        if not isinstance(may_leave_machine, bool):
            raise ValueError("may_leave_machine: an approval must say yes or no")
        if row.kind == "http" and not may_leave_machine:
            raise ValueError(f"may_leave_machine: an http tool sends its arguments to {row.host}; only yes")
        get_pack(conn, h, store=store)                       # PackCorrupt: never approve a bad object
        if note is not None:
            note = _line(note, "note", MAX_NOTE_CHARS)
    else:
        if may_leave_machine is not None:
            raise ValueError("may_leave_machine: only an approval records it")
        note = _line(note, "note", MAX_NOTE_CHARS)
    cur = conn.execute(
        "INSERT INTO tool_pack_decisions(pack_hash, decision, decider, note, may_leave_machine, decided_at) "
        "VALUES (?,?,?,?,?,?)",
        (h, decision, decider, note, None if may_leave_machine is None else int(may_leave_machine), time.time()))
    return _decision(conn.execute(
        "SELECT id, pack_hash, decision, decider, note, may_leave_machine, decided_at FROM tool_pack_decisions "
        "WHERE id=?", (cur.lastrowid,)).fetchone())


def usable(conn: sqlite3.Connection, h: str, *, store=None) -> bool:
    """True only if the latest decision is an approval and the stored pack loads (re-hashed, strict).
    Checked at every call, so a pack rejected or corrupted mid-task stops working at its next call."""
    try:
        d = latest_decision(conn, h)
        if d is None or d.decision != P.APPROVED:
            return False
        get_pack(conn, h, store=store)
    except (ValueError, PackCorrupt):
        return False
    return True


# ---- lookups --------------------------------------------------------------------------------------------
def list_packs(conn: sqlite3.Connection, name: str | None = None) -> list[StoredPack]:
    """Imported packs, oldest import first; only those named ``name`` when given."""
    sql = "SELECT hash, name, kind, host, imported_at FROM tool_packs"
    rows = conn.execute(sql + (" WHERE name=?" if name is not None else "") + " ORDER BY imported_at, rowid",
                        (name,) if name is not None else ())
    return [_stored(r) for r in rows]


def latest_imported(conn: sqlite3.Connection, name: str) -> str | None:
    """Hash of the pack of that name imported most recently (importing old content again does not move it)."""
    packs = list_packs(conn, name)
    return packs[-1].hash if packs else None


def approved_by_name(conn: sqlite3.Connection, name: str) -> str | None:
    """The pack of that name whose latest decision is an approval, the most recently approved (greatest
    decision id) if there are several; None if there is none."""
    best: tuple[int, str] | None = None
    for sp in list_packs(conn, name):
        d = latest_decision(conn, sp.hash)
        if d is not None and d.decision == P.APPROVED and (best is None or d.id > best[0]):
            best = (d.id, sp.hash)
    return best[1] if best else None
