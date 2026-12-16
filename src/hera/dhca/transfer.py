"""DHCA artifact transfer v1 between coordinator and worker (docs/DHCA-v2.md section 5, unit W4.5).

Coordinator side only: every byte goes out as a labelled `Gateway.send` to a worker-kind destination
(`purpose="dhca:<kind>"`, `envelope=protocol.envelope`), so the gateway's labels, scanners, gate and
transmission log see every request. Nothing here opens a connection.

- **Slices.** 1 MiB (`protocol.SLICE_BYTES`), the last may be shorter. `upload` asks `blob/has`
  first (present: skip; absent: resume from the committed `.part` size) and then sends `blob/put`
  slices from that offset; a `bad_offset` reply moves to the worker's committed size. `download`
  pulls `blob/get` slices into the coordinator's own `tmp/<hash>.part`, appending only at its
  current size, and ends with `adopt_part(expected, size)`: size, then SHA-256, else the `.part`
  is deleted and `TransferCorrupt` raised. A transport error raises `TransferInterrupted`; calling
  again resumes. An empty artifact has no slice: after the checks below, `upload` sends only
  `blob/has`, which a worker answers present after storing the empty object itself, and `download`
  stores it here without a request (DHCA-4).
- **Before any byte** (`upload`, in this order, nothing sent and nothing logged on refusal): the
  artifact is indexed and labelled (`artifact:<hash>` row with a class), its `scanned_at` is set,
  it is not sensitive, its hash is in `allowed_hashes`, no label in its lineage is a hidden check
  or a receipt, its stored bytes verify and contain no hidden check file and no stored receipt,
  and the gate permits the destination for the artifact label and for every slice label.
- **Slice labels.** `label_slice` reads the slice from the store itself, names it
  `slice:<hash>:<offset>` and derives it from `artifact:<hash>` only (same class and findings).
- **Whole-artifact scan.** `scan_artifact` runs the gateway's scanners over the whole object in
  windows of one slice plus the previous `SCAN_OVERLAP` bytes, so every slice lies inside one
  window and any finding shorter than the overlap that crosses a slice boundary is seen. Blocking
  findings go into the `artifact:<hash>` label, which every slice inherits, and `scanned_at` is set
  in the same transaction.
- **Hidden checks and receipts.** A hidden check file (frozen check store, `checks.visibility =
  'hidden'`) or a stored receipt (`receipts.receipt_json`, as UTF-8 bytes, so a non-ASCII receipt
  is matched too) found anywhere inside an artifact's bytes makes it sensitive and adds
  `hidden-check:<checkset>:<check_id>` / `receipt:<id>` to its label's `derived_from`; the gateway
  then refuses every slice whatever the grants, and `upload` refuses before `blob/has`. Only
  verbatim copies are recognised: compressed or re-encoded content is not.
- **`allowed_hashes`** for one worker: indexed, scanned, non-sensitive artifacts whose class the
  worker's configured `allowed_labels` lists and whose label the gate permits for its destination
  now, never another worker's outputs; plus the outputs that worker itself reported in a
  `ResultReply` for a job it holds.

Throughput and binary-slice scanner findings on real weights are owner-validation items (OVP).
"""
from __future__ import annotations

import json
import os
import sqlite3
import stat
import time
from collections.abc import Iterable, Sequence, Set
from dataclasses import dataclass
from typing import Callable

from ..artifacts import index
from ..artifacts.store import ArtifactCorrupt, ArtifactNotFound, check_id
from ..oracle import checkstore
from ..privacy.gate import permitted_destinations
from ..privacy.gateway import (HIDDEN_CHECK_PREFIX, NEVER_LEAVES, NEVER_LEAVES_PREFIXES, RECEIPT_PREFIX,
                               Gateway, Segment)
from ..privacy.grants import GrantStore
from ..privacy.labels import LabelStore, content_hash
from ..types import Grant, Label, RepoClass
from . import protocol as P

SLICE = P.SLICE_BYTES                   # 1,048,576
SCAN_OVERLAP = 64 * 1024                # bytes of the previous slice scanned again with each slice
SLICE_ID_PREFIX = "slice:"
MAX_BAD_OFFSETS = 4                     # resume moves per upload before giving up
BAD_RESUME = "the worker's committed size cannot be resumed from"
_LINEAGE_LIMIT = 4096
# lease states in which a worker holds a job (schema v12 `job_leases`)
_HELD = frozenset({"OFFERED", "OFFERED_UNSURE", "RUNNING", "COLLECTING", "ACCEPTED"})
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_REPLY = {"blob/has": P.BlobHasReply, "blob/put": P.BlobPutReply, "blob/get": P.BlobGetReply}


class TransferError(Exception):
    """A transfer did not complete; nothing was adopted."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class TransferRefused(TransferError):
    """Refused by a privacy rule (before any byte) or blocked by the gateway."""


class TransferInterrupted(TransferError):
    """The connection failed; the committed slices stay and calling again resumes."""


class TransferCorrupt(TransferError):
    """Received or committed bytes did not verify against the expected size and hash."""


@dataclass(frozen=True)
class UploadResult:
    hash: str
    size: int
    skipped: bool                       # the worker already had it (blob/has present)
    resumed_from: int                   # committed size the upload started from
    slices_sent: int


# ---------------------------------------------------------------- pure helpers

def slices(size: int) -> list[tuple[int, int]]:
    """`(offset, length)` of every slice of an object of `size` bytes; the last may be shorter."""
    if type(size) is not int or size < 0:
        raise ValueError("size must be a non-negative integer")
    return [(off, min(SLICE, size - off)) for off in range(0, size, SLICE)]


def _slice_id(h: str, offset: int) -> str:
    return f"{SLICE_ID_PREFIX}{h}:{offset}"


# ---------------------------------------------------------------- reading the store

def _open_object(artifacts, h: str) -> int:
    try:
        fd = os.open(artifacts.object_path(h), os.O_RDONLY | _NOFOLLOW | _CLOEXEC)
    except FileNotFoundError:
        raise ArtifactNotFound(h) from None
    except OSError as e:
        raise ArtifactCorrupt(f"artifact {h} cannot be opened: {e}") from None
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ArtifactCorrupt(f"artifact {h} is not a regular file")
    return fd


def _read_slice(artifacts, h: str, offset: int) -> bytes:
    fd = _open_object(artifacts, h)
    try:
        size = os.fstat(fd).st_size
        if offset >= size:
            raise ValueError("slice offset is at or past the end of the artifact")
        n = min(SLICE, size - offset)
        parts, got = [], 0
        while got < n:
            block = os.pread(fd, n - got, offset + got)
            if not block:
                raise ArtifactCorrupt(f"artifact {h} shrank while being read")
            parts.append(block)
            got += len(block)
    finally:
        os.close(fd)
    return b"".join(parts)


@dataclass(frozen=True)
class _Pass:
    size: int
    slice_hashes: tuple[str, ...]
    findings: frozenset[str]
    never_leaving: frozenset[str]


def _whole_pass(artifacts, h: str, *, scanners: Sequence[Callable] = (),
                needles: dict[bytes, tuple[str, ...]] | None = None) -> _Pass:
    """One verified read of the whole object, slice by slice: slice hashes, scanner findings over
    windows (previous `SCAN_OVERLAP` bytes + slice), and the ids of embedded never-leaving content.
    Raises `ArtifactCorrupt` if the object does not hash to `h`."""
    needles = needles or {}
    longest = max((len(n) for n in needles), default=0)
    keep = max(SCAN_OVERLAP if scanners else 0, longest - 1, 0)
    hashes, findings, found, size, tail = [], set(), set(), 0, b""
    with artifacts.open(h) as f:          # the verifying reader raises at a bad end
        while True:
            block = f.read(SLICE)
            if not block:
                break
            size += len(block)
            hashes.append(content_hash(block))
            window = tail + block
            for scanner in scanners:
                findings.update(str(n) for n in scanner(window))
            for needle, ids in needles.items():
                if needle in window:
                    found.update(ids)
            tail = window[-keep:] if keep else b""
    return _Pass(size, tuple(hashes), frozenset(findings), frozenset(found))


# ---------------------------------------------------------------- hidden checks and receipts

def never_leaving_content(conn: sqlite3.Connection) -> dict[bytes, tuple[str, ...]]:
    """Bytes of every hidden check file and stored receipt, mapped to their ids
    (`hidden-check:<checkset>:<check_id>`, `receipt:<id>`). Check files are read from the frozen
    check store after `verify_integrity`; any check set that cannot be read refuses (fail closed)."""
    out: dict[bytes, list[str]] = {}
    sets = [r[0] for r in conn.execute(
        "SELECT DISTINCT checkset_hash FROM checks WHERE visibility='hidden' ORDER BY checkset_hash")]
    for csh in sets:
        try:
            cs = checkstore.load(conn, csh)
            checkstore.verify_integrity(cs)
            root = checkstore.hidden_dir(cs)
            by_file: dict[str, list[str]] = {}
            for c in cs.checks:
                if c.visibility == "hidden":
                    by_file.setdefault(c.relpath, []).append(c.check_id)
            for rel in sorted(by_file):
                data = (root / rel).read_bytes()
                if content_hash(data) != cs.files[rel]:
                    raise checkstore.CheckStoreTampered("hidden check changed")
                if data:
                    out.setdefault(data, []).extend(
                        f"{HIDDEN_CHECK_PREFIX}{csh}:{cid}" for cid in sorted(by_file[rel]))
        except (KeyError, ValueError, OSError, checkstore.CheckStoreTampered):
            raise TransferRefused("hidden checks could not be read") from None
    for rid, text in conn.execute("SELECT id, receipt_json FROM receipts ORDER BY id"):
        data = text.encode("utf-8") if isinstance(text, str) else bytes(text or b"")
        if data:
            out.setdefault(data, []).append(f"{RECEIPT_PREFIX}{rid}")
    return {k: tuple(v) for k, v in out.items()}


def _never_leaves_lineage(labels: LabelStore, label: Label) -> bool:
    """True if the label or any label it derives from, at any depth, is a hidden check or a
    receipt (the gateway's rule); an over-long or unjudgeable lineage counts as True."""
    seen: set[str] = set()
    todo = [label.artefact_id, *label.derived_from]
    while todo:
        aid = todo.pop()
        if not isinstance(aid, str) or aid.startswith(NEVER_LEAVES_PREFIXES):
            return True
        if aid in seen:
            continue
        seen.add(aid)
        if len(seen) > _LINEAGE_LIMIT:
            return True
        parent = labels.get(aid)
        if parent is not None:
            todo.extend(parent.derived_from)
    return False


def _transaction(conn: sqlite3.Connection, name: str, body: Callable[[], object]):
    nested = conn.in_transaction
    conn.execute(f"SAVEPOINT {name}" if nested else "BEGIN IMMEDIATE")
    try:
        result = body()
    except BaseException:
        if conn.in_transaction:
            if nested:
                conn.execute(f"ROLLBACK TO {name}")
                conn.execute(f"RELEASE {name}")
            else:
                conn.execute("ROLLBACK")
        raise
    conn.execute(f"RELEASE {name}" if nested else "COMMIT")
    return result


def _relabel(conn: sqlite3.Connection, artifacts, h: str, *, findings: Iterable[str] = (),
             never_leaving: Iterable[str] = (), scanned_at: float | None = None) -> Label:
    """Add findings and never-leaving parents to `artifact:<h>` (never-leaving content also raises
    the class to sensitive through `index.record`); optionally set `scanned_at`. One transaction."""
    never_leaving = sorted(set(never_leaving))
    labels = LabelStore(conn)
    lid = index.label_id(h)

    def body() -> Label:
        row = index.get(conn, h)
        if row is None:
            raise ValueError("artifact is not indexed")
        if never_leaving:
            index.record(conn, artifacts, h, kind=row["kind"], label=RepoClass.SENSITIVE, origin=row["origin"])
        old = labels.get(lid)
        cls = index.label_of(conn, h)
        label = Label(lid, cls, h,
                      tuple(sorted(set(old.restricted_findings if old else ()) | set(findings))),
                      tuple(dict.fromkeys([*(old.derived_from if old else ()), *never_leaving])))
        labels.put(label)
        if scanned_at is not None:
            conn.execute("UPDATE artifacts SET scanned_at=? WHERE hash=?", (scanned_at, h))
        return label
    return _transaction(conn, "dhca_relabel", body)


# ---------------------------------------------------------------- whole-artifact scan

def scan_artifact(conn: sqlite3.Connection, artifacts, content_hash_: str, *, scanners: Sequence[Callable],
                  blocking: Callable[[list], list] = list,
                  clock: Callable[[], float] = time.time) -> Label:
    """Scan an indexed artifact whole (in windows, see module doc) and set its `scanned_at`.

    Pass the gateway's `scanners` and `blocking`. Findings that block are stored in the
    `artifact:<hash>` label (so every slice inherits them); embedded hidden checks or receipts
    make the artifact sensitive and are named in `derived_from`. Fails closed: no scanners, a
    scanner error or bytes that do not verify raise and write nothing."""
    h = check_id(content_hash_)
    scanners = tuple(scanners)
    if not scanners:
        raise ValueError("no scanners configured: an artifact is never marked scanned without one")
    if index.get(conn, h) is None:
        raise ValueError("artifact is not indexed")
    result = _whole_pass(artifacts, h, scanners=scanners, needles=never_leaving_content(conn))
    found = sorted(result.findings)
    blocked = sorted({str(n) for n in blocking(found)}) if found else []
    return _relabel(conn, artifacts, h, findings=blocked, never_leaving=result.never_leaving,
                    scanned_at=float(clock()))


# ---------------------------------------------------------------- slice labels

def label_slice(labels: LabelStore, artifacts, content_hash_: str, offset: int) -> tuple[Label, bytes]:
    """Label one stored slice of an artifact and return `(label, bytes)`.

    The bytes are read here from the store (never supplied by the caller): `offset` must be a
    multiple of 1 MiB and below the object size, the length is `min(1 MiB, size - offset)`. The id
    is `slice:<hash>:<offset>`; class and findings are those of `artifact:<hash>`, from which alone
    it derives. Malformed hash or bad offset → `ValueError`; unindexed, unlabelled or unscanned
    artifact → `TransferRefused`. Send the returned label's id with exactly the returned bytes."""
    h = check_id(content_hash_)
    if type(offset) is not int or offset < 0 or offset % SLICE:
        raise ValueError(f"slice offset must be a non-negative multiple of {SLICE}")
    row = index.get(labels.conn, h)
    if row is None:
        raise TransferRefused("unlabelled artifact")
    if row["scanned_at"] is None:
        raise TransferRefused("artifact not scanned")
    parent = labels.get(index.label_id(h))
    if parent is None or parent.repo_class is None or parent.content_hash != h:
        raise TransferRefused("unlabelled artifact")
    data = _read_slice(artifacts, h, offset)
    label = Label(_slice_id(h, offset), parent.repo_class, content_hash(data),
                  tuple(parent.restricted_findings), (index.label_id(h),))
    labels.put(label)
    return label, data


# ---------------------------------------------------------------- allowed hashes

def _worker_classes(conn: sqlite3.Connection, worker_id: str) -> set[str] | None:
    row = conn.execute("SELECT allowed_labels_json, enabled FROM workers WHERE worker_id=?",
                       (worker_id,)).fetchone()
    if row is None or row[1] != 1:
        return None
    try:
        classes = json.loads(row[0])
    except ValueError:
        return None
    return {c for c in classes if isinstance(c, str)} - {RepoClass.SENSITIVE.value}


def allowed_hashes(conn: sqlite3.Connection, gateway: Gateway, worker_id: str, *,
                   destination: str | None = None,
                   reported: Iterable[P.ResultReply] = ()) -> frozenset[str]:
    """The artifact hashes a control message to `worker_id` may name (section 5 rule 2).

    Indexed artifacts that are scanned, not sensitive, of a class in the worker's `allowed_labels`,
    not another worker's output, with no hidden check or receipt in their lineage, and whose label
    the gate permits for `destination` (default: `worker_id`) now; plus every hash in a
    `ResultReply` from this worker for a job it holds at that epoch, unless that hash is indexed as
    a sensitive artifact, as anything not this worker's own output, or with a never-leaving lineage.
    An unknown or disabled worker, or a destination that is not a worker destination: empty."""
    P.WORKER_ID.check(worker_id, "worker_id")
    dest = worker_id if destination is None else destination
    d = gateway.destinations.get(dest)
    classes = _worker_classes(conn, worker_id)
    if classes is None or d is None or d.worker is None:
        return frozenset()
    own = f"worker:{worker_id}"
    labels = gateway.labels
    now = gateway.clock()
    grants = gateway.grants.all()
    names = set(gateway.destinations)
    out: set[str] = set()
    for h, cls, origin, scanned in conn.execute(
            "SELECT hash, label, origin, scanned_at FROM artifacts ORDER BY hash").fetchall():
        if scanned is None or cls not in classes or (origin.startswith("worker:") and origin != own):
            continue
        lab = labels.get(index.label_id(h))
        if lab is None or lab.repo_class is None or lab.repo_class.value != cls or lab.content_hash != h:
            continue
        if _never_leaves_lineage(labels, lab):
            continue
        if dest in permitted_destinations([lab], grants, names, now):
            out.add(h)
    for reply in reported:
        if not isinstance(reply, P.ResultReply) or reply.status != "ok":
            continue
        lease = conn.execute("SELECT worker_id, epoch, state FROM job_leases WHERE job_id=?",
                             (reply.job_id,)).fetchone()
        if lease is None or lease[0] != worker_id or lease[1] != reply.epoch or lease[2] not in _HELD:
            continue
        for h in (reply.output_manifest_hash, *(o.hash for o in reply.outputs)):
            row = index.get(conn, h)
            if row is not None:
                if row["origin"] != own or row["label"] == RepoClass.SENSITIVE.value:
                    continue
                lab = labels.get(index.label_id(h))
                if lab is not None and _never_leaves_lineage(labels, lab):
                    continue
            out.add(h)
    return frozenset(out)


# ---------------------------------------------------------------- owner grant helper

def grant_hashes(artifacts, content_hash_: str) -> frozenset[str]:
    """The artifact hash plus every slice hash, from one verified read of the stored file."""
    h = check_id(content_hash_)
    return frozenset({h, *_whole_pass(artifacts, h).slice_hashes})


def create_owner_grant(conn: sqlite3.Connection, artifacts, content_hash_: str, *,
                       destinations: Iterable[str], purpose: str, expires_at: float) -> Grant:
    """One owner grant naming the artifact hash and all its slice hashes (section 5 rule 3).

    For a person's local command only, never a model tool. Personal and proprietary only:
    a public artifact needs no grant and a sensitive one never leaves."""
    h = check_id(content_hash_)
    row = index.get(conn, h)
    if row is None:
        raise ValueError("artifact is not indexed")
    if row["label"] not in (RepoClass.PERSONAL.value, RepoClass.PROPRIETARY.value):
        raise ValueError(f"a {row['label']} artifact takes no transfer grant")
    return GrantStore(conn).create(content_hashes=grant_hashes(artifacts, h), destinations=list(destinations),
                                   purpose=purpose, expires_at=expires_at)


# ---------------------------------------------------------------- one exchange through the gateway

def _exchange(gateway: Gateway, destination: str, msg, allowed: Set[str],
              body: tuple[Label, bytes] | None = None):
    """Send one request (control header labelled by `label_control`, optional slice segment) and
    strictly decode the reply; it must be the reply kind for the request and name the same hash."""
    header = P.encode(msg)
    try:
        control = P.label_control(gateway.labels, header, allowed_hashes=allowed)
    except P.HashNotAllowed:
        raise TransferRefused("artifact hash not allowed for this worker") from None
    segments = [Segment(control.artefact_id, header)]
    if body is not None:
        segments.append(Segment(body[0].artefact_id, body[1]))
    r = gateway.send(destination, segments, purpose="dhca:" + msg.KIND, envelope=P.envelope)
    if not r.sent:
        if r.transport_error:
            raise TransferInterrupted(r.reason)
        raise TransferRefused(r.reason)
    if r.status != 200:
        raise TransferError(f"worker answered HTTP {r.status}")
    try:
        reply, data = P.unframe(r.body)
    except P.ProtocolError:
        if _bad_committed_field(r.body):
            raise TransferError(BAD_RESUME) from None
        raise TransferError("malformed worker reply") from None
    if type(reply) is not _REPLY[msg.KIND] or reply.hash != msg.hash:
        raise TransferError("unexpected worker reply")
    return reply, data


def _resumable(committed: object, size: int) -> bool:
    """A committed size an upload may resume from: a whole number of slices below `size`."""
    return type(committed) is int and 0 <= committed < size and committed % SLICE == 0


def _bad_committed_field(body: object) -> bool:
    """For a reply the strict codec refused: is it a blob/has or blob/put reply whose only fault
    may be its `committed` value (negative, not whole slices, not an integer)? Read leniently, for
    the refusal reason only; nothing from it is used."""
    try:
        head = bytes(body).split(b"\n", 1)[0]
        obj = json.loads(head.decode("ascii"))
    except (TypeError, ValueError, RecursionError):
        return False
    if type(obj) is not dict or obj.get("kind") not in ("blob/has/reply", "blob/put/reply") \
            or "committed" not in obj:
        return False
    c = obj["committed"]
    return not (type(c) is int and c >= 0 and c % SLICE == 0)


def _has(gateway: Gateway, destination: str, h: str, allowed: Set[str]) -> P.BlobHasReply:
    return _exchange(gateway, destination, P.BlobHasRequest(hash=h), allowed)[0]


# ---------------------------------------------------------------- upload (coordinator → worker)

def _preflight(gateway: Gateway, artifacts, h: str, destination: str, allowed: Set[str]) -> _Pass:
    """Every privacy check of an upload, before any byte (see module doc). Returns the verified
    whole-file pass (size and slice hashes)."""
    conn, labels = gateway.conn, gateway.labels
    d = gateway.destinations.get(destination)
    if d is None or d.worker is None:
        raise TransferRefused("not a worker destination")
    row = index.get(conn, h)
    lab = labels.get(index.label_id(h))
    if row is None or lab is None or lab.repo_class is None or lab.content_hash != h:
        raise TransferRefused("unlabelled artifact")
    if row["scanned_at"] is None:
        raise TransferRefused("artifact not scanned")
    if _never_leaves_lineage(labels, lab):
        raise TransferRefused(NEVER_LEAVES)
    if lab.repo_class is RepoClass.SENSITIVE:
        raise TransferRefused("sensitive artifacts never leave")
    if isinstance(allowed, (str, bytes)) or not isinstance(allowed, Set) or h not in allowed:
        raise TransferRefused("artifact hash not allowed for this worker")
    try:
        result = _whole_pass(artifacts, h, needles=never_leaving_content(conn))
    except (ArtifactCorrupt, ArtifactNotFound):
        raise TransferRefused("stored artifact does not verify") from None
    if result.never_leaving:
        _relabel(conn, artifacts, h, never_leaving=result.never_leaving)
        raise TransferRefused(NEVER_LEAVES)
    now = gateway.clock()
    grants = gateway.grants.all()
    names = set(gateway.destinations)
    candidates = [lab] + [Label(_slice_id(h, off), lab.repo_class, sh, lab.restricted_findings,
                                (lab.artefact_id,))
                          for (off, _n), sh in zip(slices(result.size), result.slice_hashes)]
    for c in candidates:
        if destination not in permitted_destinations([c], grants, names, now):
            raise TransferRefused("destination not permitted for these labels")
    return result


def upload(gateway: Gateway, artifacts, content_hash_: str, *, destination: str,
           allowed: Set[str]) -> UploadResult:
    """Send a stored artifact to a worker in 1 MiB `blob/put` slices, resuming from the worker's
    committed `.part` size. Every privacy check runs first (`_preflight`); then `blob/has`. The
    worker adopts the object when its bytes hash to the name; a final `blob/has` confirms it."""
    h = check_id(content_hash_)
    pre = _preflight(gateway, artifacts, h, destination, allowed)
    size = pre.size
    first = _has(gateway, destination, h, allowed)
    if first.present:
        if first.size != size:
            raise TransferCorrupt("the worker holds an object of another size under this hash")
        return UploadResult(h, size, True, 0, 0)
    if not size:                        # nothing to slice: a worker stores the empty object when asked
        raise TransferError("the worker does not hold the empty object")
    offset = first.committed
    if not _resumable(offset, size):
        raise TransferError(BAD_RESUME)
    start, sent, moves = offset, 0, 0
    while offset < size:
        label, data = label_slice(gateway.labels, artifacts, h, offset)
        if label.content_hash != pre.slice_hashes[offset // SLICE]:
            raise TransferCorrupt("stored artifact changed during the transfer")
        msg = P.BlobPutRequest(hash=h, offset=offset, length=len(data), slice_sha256=label.content_hash)
        reply, _ = _exchange(gateway, destination, msg, allowed, (label, data))
        end = offset + len(data)
        if reply.status == "ok":
            sent += 1
            if reply.committed == end and end < size:
                offset = end
                continue
            if reply.committed == 0:    # adopted (or already present): the final blob/has checks it
                break
            raise TransferError("unexpected committed size in the worker's reply")
        if reply.status == "bad_offset":
            moves += 1
            c = reply.committed
            if moves > MAX_BAD_OFFSETS or not _resumable(c, size):
                raise TransferError(BAD_RESUME)
            offset = c
            continue
        if reply.status == "bad_slice":
            raise TransferCorrupt("the worker's copy did not verify")
        raise TransferRefused("the worker refused the slice")
    last = _has(gateway, destination, h, allowed)
    if not last.present or last.size != size:
        raise TransferCorrupt("the worker did not adopt the object")
    return UploadResult(h, size, False, start, sent)


# ---------------------------------------------------------------- download (worker → coordinator)

def _local_committed(part, size: int) -> int:
    """Committed size of the coordinator's `.part`: cut to whole slices; one larger than the
    expected object is discarded."""
    try:
        st = os.lstat(part)
    except FileNotFoundError:
        return 0
    if not stat.S_ISREG(st.st_mode):
        raise TransferCorrupt("partial download is not a regular file")
    if st.st_size == size:
        return size                     # complete but not adopted yet: adoption checks it
    if st.st_size > size:
        os.unlink(part)
        return 0
    whole = st.st_size - st.st_size % SLICE
    if whole != st.st_size:
        fd = os.open(part, os.O_WRONLY | _NOFOLLOW | _CLOEXEC)
        try:
            os.ftruncate(fd, whole)
            os.fsync(fd)
        finally:
            os.close(fd)
    return whole


def _append(part, offset: int, data: bytes) -> None:
    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_APPEND | _NOFOLLOW | _CLOEXEC, 0o600)
    try:
        if os.fstat(fd).st_size != offset:
            raise TransferCorrupt("partial download changed under the transfer")
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
        os.fsync(fd)
    finally:
        os.close(fd)


def download(gateway: Gateway, artifacts, content_hash_: str, size: int, *, destination: str,
             allowed: Set[str]) -> str:
    """Fetch a worker's object into this store by `blob/get` slices and adopt it.

    `content_hash_` and `size` come from the worker's result descriptor (never from the slice
    replies). Resumes from the coordinator's `tmp/<hash>.part`; the end is `adopt_part(hash,
    size)`, so a wrong size or content deletes the `.part` and raises `TransferCorrupt`. The
    object is not indexed here: see `record_worker_output`."""
    h = check_id(content_hash_)
    if type(size) is not int or size < 0:
        raise ValueError("size must be a non-negative integer")
    if isinstance(allowed, (str, bytes)) or not isinstance(allowed, Set) or h not in allowed:
        raise TransferRefused("artifact hash not allowed for this worker")
    d = gateway.destinations.get(destination)
    if d is None or d.worker is None:
        raise TransferRefused("not a worker destination")
    if artifacts.has(h):
        return h
    if size == 0:
        if h != content_hash(b""):
            raise TransferCorrupt("an empty object has another hash")
        return artifacts.put(b"")
    part = artifacts.tmp_dir / f"{h}.part"
    offset = _local_committed(part, size)
    while offset < size:
        length = min(SLICE, size - offset)
        reply, data = _exchange(gateway, destination, P.BlobGetRequest(hash=h, offset=offset, length=length),
                                allowed)
        if reply.status == "absent":
            raise TransferError("the worker does not hold this object")
        if reply.status != "ok" or reply.offset != offset or reply.length != length or len(data) != length:
            _discard(part)
            raise TransferCorrupt("the worker's object is not the reported size")
        _append(part, offset, data)
        offset += length
    try:
        artifacts.adopt_part(h, size)
    except ArtifactCorrupt:
        raise TransferCorrupt("downloaded bytes do not match the expected size and hash") from None
    return h


def _discard(part) -> None:
    try:
        os.unlink(part)
    except FileNotFoundError:
        pass


def record_worker_output(conn: sqlite3.Connection, artifacts, content_hash_: str, *, worker_id: str,
                         label_inputs: Sequence[str]) -> Label:
    """Index a downloaded worker output as `worker-output`, origin `worker:<worker_id>`, labelled
    with the strictest class of the job's input labels (findings united, `derived_from` = those
    ids). `scanned_at` stays NULL: it is scanned before it is ever sent to a worker."""
    h = check_id(content_hash_)
    P.WORKER_ID.check(worker_id, "worker_id")
    if isinstance(label_inputs, str):
        raise TypeError("label_inputs is a sequence of label ids")
    labels = LabelStore(conn)
    parents = [labels.get(i) if isinstance(i, str) else None for i in label_inputs]
    if not parents or any(p is None or p.repo_class is None for p in parents):
        raise TransferRefused("unlabelled input")
    cls = max((p.repo_class for p in parents), key=index.STRICTNESS.__getitem__)

    def body() -> Label:
        row = index.record(conn, artifacts, h, kind="worker-output", label=cls, origin=f"worker:{worker_id}")
        old = labels.get(index.label_id(h))
        findings = set(old.restricted_findings if old else ())
        for p in parents:
            findings.update(p.restricted_findings)
        derived = list(dict.fromkeys([*(old.derived_from if old else ()), *(p.artefact_id for p in parents)]))
        label = Label(index.label_id(h), RepoClass(row["label"]), h, tuple(sorted(findings)), tuple(derived))
        labels.put(label)
        return label
    return _transaction(conn, "dhca_worker_output", body)


__all__ = ["SCAN_OVERLAP", "SLICE", "TransferCorrupt", "TransferError", "TransferInterrupted",
           "TransferRefused", "UploadResult", "allowed_hashes", "create_owner_grant", "download",
           "grant_hashes", "label_slice", "never_leaving_content", "record_worker_output",
           "scan_artifact", "slices", "upload"]
