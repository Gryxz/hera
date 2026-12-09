"""Artifact garbage collection (docs/ARTIFACTS.md section 8).

``plan()`` only reads. ``apply()`` deletes the candidates ``plan()`` found: for each object it re-checks
the roots, deletes the index row (a foreign-key or trigger refusal skips that candidate) and unlinks the
file in one transaction that also holds the store's objects lock (see ``apply``).

Roots, never removed: pinned artifacts; artifacts named by any ``index.REFERENCING_TABLES`` column; any
object or ``*.tmp`` / ``*.part`` file whose mtime is younger than the grace period; and every member
of a root tree, recursively through members that are themselves manifests. A command output record
(docs/INFERENCE.md section 5: the accepted job result that ``job_results.output_manifest_hash`` names)
keeps its tree as a member, read like any other, and its stdout and stderr as leaves: byte streams that
are kept but never read as trees (GC-4).
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import index, manifest
from .store import LocalArtifactStore, objects_lock

GRACE_SECONDS = 24 * 3600
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_HEX62 = re.compile(r"[0-9a-f]{62}")
_HEX64 = re.compile(r"[0-9a-f]{64}")
# The command output record as hera.dhca.dispatch.parse_record reads it (canonical JSON, so it starts
# with the "exit" key). Kept here so that gc does not import the dispatcher.
_RECORD_KEYS = frozenset({"exit", "stderr", "stdout", "timed_out", "tree", "truncated"})
_RECORD_CAP_BYTES = 64 * 1024


class GcError(RuntimeError):
    """gc cannot build a complete root set."""


@dataclass
class Candidate:
    kind: str                 # "indexed" | "unindexed" | "temp"
    ident: str                # hash, or the file name for a temp file
    path: Path
    size: int


@dataclass
class Plan:
    candidates: list[Candidate] = field(default_factory=list)
    kept_roots: int = 0
    now: float | None = None          # the clock and grace plan() used; apply() re-checks with them
    grace: float = GRACE_SECONDS
    roots: frozenset = frozenset()            # the root closure plan() computed
    store: LocalArtifactStore | None = None
    leaves: frozenset = frozenset()           # the roots plan() kept as byte streams without reading them

    @property
    def total_bytes(self) -> int:
        return sum(c.size for c in self.candidates)


def _referenced(conn: sqlite3.Connection) -> set[str]:
    out: set[str] = set()
    for table, column in index.REFERENCING_TABLES:
        if not (_NAME.fullmatch(table) and _NAME.fullmatch(column)):
            raise ValueError(f"bad REFERENCING_TABLES entry: {(table, column)!r}")
        # an unreadable table raises: gc must not run with an incomplete root set
        for (h,) in conn.execute(f'SELECT DISTINCT "{column}" FROM "{table}" WHERE "{column}" IS NOT NULL'):
            out.add(h)
    return out


def _ids(*values) -> list[str]:
    return [h for h in values if type(h) is str and _HEX64.fullmatch(h)]


def _record_outputs(data: bytes) -> tuple[list[str], list[str]]:
    """([tree], [stdout, stderr]) if ``data`` is a command output record, else ([], [])."""
    if len(data) > _RECORD_CAP_BYTES or not data.startswith(b'{"exit":'):
        return [], []
    try:
        obj = json.loads(data)
    except (ValueError, RecursionError):
        return [], []
    if type(obj) is not dict or set(obj) != _RECORD_KEYS:
        return [], []
    return _ids(obj["tree"]), _ids(obj["stdout"], obj["stderr"])


def _members(store: LocalArtifactStore, h: str) -> tuple[list[str], list[str]]:
    """(members, leaves) of a stored object, read without re-hashing. Members are read in turn: those
    of a tree manifest, or a command output record's tree. Leaves are a record's stdout and stderr,
    which the record names as byte streams: kept, never read as trees (GC-4). Else ([], [])."""
    try:
        path = store.object_path(h)
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode):
            return [], []
        if st.st_size > manifest.MAX_MANIFEST_BYTES:
            with open(path, "rb") as fh:
                head = fh.read(12)
            if head == b'{"entries":[':            # how every canonical manifest starts
                raise GcError(f"tree manifest {h} is over the size limit; refusing to collect")
            return [], []
        data = path.read_bytes()
    except (OSError, ValueError):
        return [], []
    if b"hera-tree/" not in data:
        return _record_outputs(data)
    try:
        return [e["sha256"] for e in manifest.parse_manifest(data)], []
    except manifest.TreeError:
        return [], []


def _objects(store: LocalArtifactStore):
    """(hash, path, lstat) of every regular object file on disk."""
    for fan in sorted(store.objects_dir.iterdir()):
        if len(fan.name) != 2 or not fan.is_dir() or fan.is_symlink():
            continue
        for f in sorted(fan.iterdir()):
            if _HEX62.fullmatch(f.name):
                try:
                    st = os.lstat(f)
                except FileNotFoundError:
                    continue  # removed after the listing, for example by gc --apply in another process
                if stat.S_ISREG(st.st_mode):
                    yield fan.name + f.name, f, st


def plan(conn: sqlite3.Connection, store: LocalArtifactStore, *, now: float | None = None,
         grace: float = GRACE_SECONDS) -> Plan:
    now = time.time() if now is None else now
    on_disk = {h: (p, st) for h, p, st in _objects(store)}
    indexed = {r[0]: r[1] for r in conn.execute("SELECT hash, size FROM artifacts")}
    roots = {r[0] for r in conn.execute("SELECT DISTINCT hash FROM artifact_pins")}
    roots |= _referenced(conn)
    roots |= {h for h, (_, st) in on_disk.items() if now - st.st_mtime < grace}
    roots, read = _closure(store, roots)
    result = Plan(kept_roots=len(roots), now=now, grace=grace, roots=frozenset(roots), store=store,
                  leaves=frozenset(roots - read))
    for h in sorted(set(indexed) | set(on_disk)):
        if h in roots:
            continue
        if h in on_disk:
            path, st = on_disk[h]
            result.candidates.append(Candidate("indexed" if h in indexed else "unindexed", h, path, st.st_size))
        else:   # indexed, file already gone: drop the stale row
            result.candidates.append(Candidate("indexed", h, store.object_path(h), indexed[h]))
    for f in sorted(store.tmp_dir.iterdir()):
        if f.suffix not in (".tmp", ".part"):
            continue
        try:
            st = os.lstat(f)
        except FileNotFoundError:
            continue  # A writer can publish or discard a temporary file after the listing.
        if stat.S_ISREG(st.st_mode) and now - st.st_mtime >= grace:
            result.candidates.append(Candidate("temp", f.name, f, st.st_size))
    return result


def _still_unrooted(conn: sqlite3.Connection, c: Candidate, now: float, grace: float) -> str | None:
    """Inside the write lock: why a candidate became a root since plan(), or None."""
    if c.kind == "unindexed" and conn.execute("SELECT 1 FROM artifacts WHERE hash=?", (c.ident,)).fetchone():
        return "indexed since gc plan"
    if conn.execute("SELECT 1 FROM artifact_pins WHERE hash=? LIMIT 1", (c.ident,)).fetchone():
        return "pinned since gc plan"
    for table, column in index.REFERENCING_TABLES:
        if not (_NAME.fullmatch(table) and _NAME.fullmatch(column)):
            raise ValueError(f"bad REFERENCING_TABLES entry: {(table, column)!r}")
        if conn.execute(f'SELECT 1 FROM "{table}" WHERE "{column}"=? LIMIT 1', (c.ident,)).fetchone():
            return f"referenced from {table}.{column} since gc plan"
    try:
        st = os.lstat(c.path)
    except FileNotFoundError:
        return None
    if max(now, time.time()) - st.st_mtime < grace:
        return "written again since gc plan"
    return None


def _closure(store: LocalArtifactStore, start) -> tuple[set[str], set[str]]:
    """(kept, read): ``start`` and everything it keeps (``_members``), and the part of that read for
    members. An object kept as a leaf is still read where it is also a start or a member."""
    kept, read = set(start), set()
    stack = list(kept)
    while stack:
        h = stack.pop()
        if h in read:
            continue
        read.add(h)
        members, leaves = _members(store, h)
        kept.update(members, leaves)
        stack.extend(m for m in members if m not in read)
    return kept, read


def _read_by_plan(plan_: Plan, h: str) -> bool:
    return h in plan_.roots and h not in plan_.leaves


def _new_db_roots(conn: sqlite3.Connection, plan_: Plan) -> frozenset:
    """Pinned or referenced now, but not read as a root when plan() ran (not a root then, or a leaf)."""
    cur = {r[0] for r in conn.execute("SELECT DISTINCT hash FROM artifact_pins")} | _referenced(conn)
    return frozenset(h for h in cur if not _read_by_plan(plan_, h))


def apply(conn: sqlite3.Connection, plan_: Plan) -> tuple[list[Candidate], list[tuple[Candidate, str]]]:
    """Delete the planned candidates; return (removed, skipped with reason).

    An object (indexed or not) is re-checked, its index row deleted and its file unlinked while
    holding both the database write lock and the store's objects lock, all before COMMIT. So a
    concurrent put() (which renews the mtime under the objects lock) or a record()/pin made after
    plan() keeps it, and no record() can commit between the row delete and the unlink."""
    removed, skipped = [], []
    now = time.time() if plan_.now is None else plan_.now
    cache: dict = {}
    fresh: set[str] = set()
    if plan_.store is not None:                   # objects written since plan(): a received tree manifest
        wall = max(now, time.time())
        fresh = {h for h, _p, st in _objects(plan_.store)
                 if wall - st.st_mtime < plan_.grace and not _read_by_plan(plan_, h)}
    for c in plan_.candidates:
        if c.kind in ("unindexed", "indexed"):
            reason = None
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    # <root>/sha256/<2 hex>/<62 hex>: the lock lives at the store root
                    with objects_lock(c.path.parent.parent.parent):
                        reason = _still_unrooted(conn, c, now, plan_.grace)
                        if reason is None and plan_.store is not None:
                            key = _new_db_roots(conn, plan_)
                            if key not in cache:
                                cache[key] = _closure(plan_.store, key | fresh)[0]
                            if c.ident in cache[key]:
                                reason = "member of a tree rooted since gc plan"
                        if reason is None and c.kind == "indexed":
                            conn.execute("DELETE FROM artifacts WHERE hash=?", (c.ident,))
                        if reason is None:
                            try:
                                os.unlink(c.path)
                            except FileNotFoundError:
                                pass
                            except OSError as exc:
                                reason = str(exc)
                    # an indexed object whose file stayed keeps its row too
                    conn.execute("ROLLBACK" if reason is not None and c.kind == "indexed" else "COMMIT")
                except BaseException:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
            except (sqlite3.Error, OSError) as exc:
                reason = str(exc)
            if reason is None:
                removed.append(c)
            else:
                skipped.append((c, reason))
            continue
        try:
            st = os.lstat(c.path)
            if not stat.S_ISREG(st.st_mode):
                skipped.append((c, "not a regular file"))
                continue
            if max(now, time.time()) - st.st_mtime < plan_.grace:
                skipped.append((c, "written again since gc plan"))
                continue
            os.unlink(c.path)
        except FileNotFoundError:
            pass
        except OSError as exc:
            skipped.append((c, str(exc)))
            continue
        removed.append(c)
    return removed, skipped
