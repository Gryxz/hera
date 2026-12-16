"""Recording and labelling coordinator-written artifacts (design DR6: public only in M1).

Default-deny: every parent must already be labelled `public`; a scanner finding makes an artifact unsendable.
Nothing here changes `privacy/`.
"""
from __future__ import annotations

import fnmatch
import json
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Callable, Sequence

from hera.artifacts import index
from hera.dacp import records, tensorfile
from hera.dhca import transfer
from hera.privacy.labels import LabelStore
from hera.types import Label, RepoClass

ORIGIN = "local:dacp"
_IMPORT_ORIGIN = "local:dacp-import"
_PREFIX = "artifact:"

_scan_observer: ContextVar[tuple[Callable[[], int], Callable[[int], None]] | None] = ContextVar(
    "dacp_scan_observer", default=None)


@contextmanager
def measure_scans(clock_ms: Callable[[], int], record: Callable[[int], None]):
    """Observe elapsed time for each outermost scan operation within this scope."""
    token = _scan_observer.set((clock_ms, record))
    try:
        yield
    finally:
        _scan_observer.reset(token)


@contextmanager
def _measured_scan(enabled: bool = True):
    observer = _scan_observer.get() if enabled else None
    if observer is None:
        yield
        return
    clock_ms, record = observer
    start = clock_ms()
    token = _scan_observer.set(None)
    try:
        yield
    finally:
        _scan_observer.reset(token)
        record(max(0, clock_ms() - start))


class LabelRefused(ValueError):
    """A parent or an input is not labelled `public` (or not labelled at all)."""


class Unsendable(Exception):
    """A scanner found restricted content in the stored artifact."""

    def __init__(self, content_hash: str) -> None:
        super().__init__(f"artifact {content_hash} has restricted findings and may not leave the machine")
        self.content_hash = content_hash


def blocked_by(gateway) -> Callable[[bytes], bool]:
    def is_blocked(data: bytes) -> bool:
        found = [str(n) for s in gateway.scanners for n in s(data)]
        return bool(found) and bool(gateway.blocking(found))
    return is_blocked


def _public_parents(conn, parents: Sequence[str]) -> list[Label]:
    labels = LabelStore(conn)
    out = []
    for pid in parents:
        label = labels.get(pid) if isinstance(pid, str) and pid.startswith(_PREFIX) else None
        if label is None or label.repo_class is not RepoClass.PUBLIC:
            raise LabelRefused("a parent is not labelled public")
        out.append(label)
    return out


def _in_transaction(conn, body):
    nested = conn.in_transaction
    conn.execute("SAVEPOINT dacp_label" if nested else "BEGIN IMMEDIATE")
    try:
        result = body()
    except BaseException:
        if conn.in_transaction:
            if nested:
                conn.execute("ROLLBACK TO dacp_label")
                conn.execute("RELEASE dacp_label")
            else:
                conn.execute("ROLLBACK")
        raise
    conn.execute("RELEASE dacp_label" if nested else "COMMIT")
    return result


def _write_label(conn, store, h: str, *, kind: str, origin: str, parent_labels: Sequence[Label],
                 extra_derived: Sequence[str] = ()) -> None:
    row = index.record(conn, store, h, kind=kind, label=RepoClass.PUBLIC, origin=origin)
    labels = LabelStore(conn)
    lid = index.label_id(h)
    old = labels.get(lid)
    findings = set(old.restricted_findings if old else ())
    for p in parent_labels:
        findings.update(p.restricted_findings)
    derived = list(old.derived_from if old else ())
    derived += [d for d in [*(p.artefact_id for p in parent_labels), *extra_derived] if d not in derived]
    labels.put(Label(lid, RepoClass(row["label"]), h, tuple(sorted(findings)), tuple(dict.fromkeys(derived))))


def record_public(conn, store, data: bytes, *, kind: str, parents: Sequence[str]) -> str:
    parent_labels = _public_parents(conn, parents)      # refused before a byte is stored

    def body() -> str:
        h = store.put(bytes(data))
        _write_label(conn, store, h, kind=kind, origin=ORIGIN, parent_labels=parent_labels)
        return h
    return _in_transaction(conn, body)


def record_root(conn, store, h: str, *, kind: str, declared_public_by: str) -> None:
    if not isinstance(declared_public_by, str) or not fnmatch.fnmatchcase(declared_public_by, "human:?*"):
        raise ValueError("declared_public_by must be human:<name>")
    _in_transaction(conn, lambda: _write_label(
        conn, store, h, kind=kind, origin=_IMPORT_ORIGIN, parent_labels=(),
        extra_derived=("dacp-import:" + declared_public_by,)))


def scan(conn, store, gateway, h: str) -> None:
    with _measured_scan():
        label = transfer.scan_artifact(conn, store, h, scanners=gateway.scanners, blocking=gateway.blocking,
                                       clock=gateway.clock)
        stored = LabelStore(conn).get(index.label_id(h)) or label
        if stored.restricted_findings:
            raise Unsendable(h)


_scan = scan          # `put_tensors` has a keyword of the same name


def put_record(conn, store, gateway, rec, *, kind: str, parents: Sequence[str], start_salt: int = 0):
    with _measured_scan():
        data, salted = records.encode_clean(rec, blocked_by(gateway), start_salt=start_salt)
        h = record_public(conn, store, data, kind=kind, parents=parents)
        scan(conn, store, gateway, h)
        return h, salted


def _not_indexed(conn, is_blocked: Callable[[bytes], bool], parents: Sequence[str],
                 reuse: bool) -> Callable[[bytes], bool]:
    """The no-alias rule (T37): also refuse a salt whose hash is already indexed, so a new file never takes over
    the origin and label of a byte-identical object. With `reuse`, a `local:dacp` object whose label already lists
    every requested parent is the one exception (a re-put after a restart, which changes no label)."""
    wanted = set(parents)

    def refused(quoted_digest: bytes) -> bool:
        if is_blocked(quoted_digest):
            return True
        h = json.loads(quoted_digest)
        row = index.get(conn, h)
        if row is None:
            return False
        if not reuse or row["origin"] != ORIGIN:
            return True
        label = LabelStore(conn).get(index.label_id(h))
        return label is None or not wanted <= set(label.derived_from)
    return refused


def put_tensors(conn, store, gateway, tensors, *, kind: str, parents: Sequence[str], scan: bool = True,
                fresh: bool = False, reuse: bool = True) -> str:
    """Store and label a tensor file. `scan=False` is for a file that never leaves this machine (an evaluation
    candidate): it stays unscanned, and the transfer layer refuses every unscanned artifact, so it cannot be sent
    until `labels.scan` has passed it. Everything that is sent to a worker or a mirror keeps the default.

    `fresh=True` is for a file the coordinator derives from worker data or writes once per job (T37): it takes the
    first salt whose hash is neither scanner-blocked nor already indexed (`_not_indexed`; `reuse=False` also refuses
    the restart exception)."""
    with _measured_scan(scan):
        is_blocked = blocked_by(gateway)
        if fresh:
            is_blocked = _not_indexed(conn, is_blocked, parents, reuse)
        data, _salt = tensorfile.encode_clean(tensors, is_blocked)
        h = record_public(conn, store, data, kind=kind, parents=parents)
        if scan:
            _scan(conn, store, gateway, h)
        return h


def require_public(conn, hashes: Sequence[str]) -> None:
    for h in hashes:
        row = index.get(conn, h)
        if row is None or row["label"] != RepoClass.PUBLIC.value:
            raise LabelRefused(f"artifact {h} is not indexed as public")
