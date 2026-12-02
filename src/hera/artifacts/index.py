"""Artifact index: schema v8 rows, the labels mirror and pins (docs/ARTIFACTS.md sections 6 and 8).

``record()`` is the only writer of ``artifacts.label``. It writes the ``artifacts`` row and then the
``artifact:<hash>`` row of ``labels`` in one transaction, so the gateway (which reads only
``labels``) always sees the index class. Triggers added in schema v8 refuse every other writer:

- ``labels_artifact_mirror`` / ``labels_artifact_mirror_update`` refuse an ``artifact:*`` labels row
  whose class differs from ``artifacts.label`` or that has no ``artifacts`` row;
- ``artifacts_label_only_stricter`` refuses a weaker class;
- ``artifacts_no_replace`` refuses any INSERT (including INSERT OR REPLACE) on an indexed hash, and
  ``artifacts_insert_not_looser`` refuses a new row looser than an existing ``artifact:<hash>``
  labels row; ``record()`` therefore inserts only new hashes, at least as strict as that row;
- ``artifacts_label_only_via_record`` refuses any label change without a one-shot permit row in
  ``artifact_label_raises``. ``record()`` inserts that ``(hash, label)`` permit inside its own
  transaction just before the UPDATE, and ``artifacts_label_raise_consumed`` deletes it right after,
  so a permit allows one change to exactly that class and never outlives the transaction.

No gc here: candidates, roots and ``--apply`` are W1.4. ``REFERENCING_TABLES`` is the fixed list of
ledger references that gc treats as roots; W2.1 extends it.
"""
from __future__ import annotations

import os
import sqlite3
import stat
import time

from ..privacy.labels import LabelStore
from ..types import Label, RepoClass
from .store import ArtifactNotFound, check_id

KINDS = ("weights", "checkpoint", "dataset", "manifest", "evaluation", "config", "worker-output")
STRICTNESS = {RepoClass.PUBLIC: 0, RepoClass.PERSONAL: 1, RepoClass.PROPRIETARY: 2, RepoClass.SENSITIVE: 3}
MOST_SENSITIVE = RepoClass.SENSITIVE
_RANKED = {c.value: c for c in STRICTNESS}

# (table, column) pairs whose values reference artifacts(hash); every one is a gc root (section 8).
# The experiment ledger's columns (schema v9, docs/EXPERIMENTS.md section 3) are all of them.
REFERENCING_TABLES: tuple[tuple[str, str], ...] = (
    ("experiments", "config_hash"),
    ("experiments", "base_model_hash"),
    ("experiments", "dataset_hash"),
    ("experiments", "heldout_hash"),
    ("experiment_artifacts", "hash"),
    ("worker_contributions", "input_hash"),
    ("worker_contributions", "output_hash"),
    ("evaluations", "subject_hash"),
    ("tool_packs", "hash"),
    ("decision_log", "context_artifact"),
    ("job_results", "output_manifest_hash"),
    ("dacp_jobs", "manifest_hash"),
    ("dacp_rounds", "base_checkpoint"),
    ("dacp_rounds", "eval1_report"),
    ("dacp_rounds", "eval2_report"),
    ("dacp_slots", "round_spec"),
    ("dacp_slots", "delta_hash"),
    ("dacp_slots", "receipt_hash"),
    ("dacp_checkpoints", "checkpoint_hash"),
    ("dacp_checkpoints", "state_hash"),
    ("dacp_checkpoints", "momentum_hash"),
    ("dacp_checkpoints", "bundle_hash"),
    ("dacp_spot_checks", "evaluator_delta"),
)


def label_id(content_hash: str) -> str:
    """The ``labels.artefact_id`` that mirrors an artifact's index row."""
    return "artifact:" + check_id(content_hash)


def _as_class(label: RepoClass | str | None) -> RepoClass:
    if label is None:                       # unlabelled: most sensitive (README rule 4)
        return MOST_SENSITIVE
    return RepoClass(label)


def _object_size(store, content_hash: str) -> int:
    """Byte length of the stored object, read from the store, never from the caller."""
    object_path = getattr(store, "object_path", None)
    if object_path is not None:
        try:
            st = os.lstat(object_path(content_hash))
        except FileNotFoundError:
            raise ArtifactNotFound(content_hash) from None
        if not stat.S_ISREG(st.st_mode):
            raise ArtifactNotFound(content_hash)
        return st.st_size
    if not store.has(content_hash):
        raise ArtifactNotFound(content_hash)
    size = 0
    with store.open(content_hash) as f:
        while True:
            block = f.read(1 << 20)
            if not block:
                return size
            size += len(block)


def _write_mirror(conn: sqlite3.Connection, content_hash: str, cls: RepoClass) -> None:
    """Write the ``artifact:<hash>`` labels row with the index class, keeping findings and derivation."""
    labels = LabelStore(conn)
    old = labels.get(label_id(content_hash))
    labels.put(Label(label_id(content_hash), cls, content_hash,
                     old.restricted_findings if old else (), old.derived_from if old else ()))


def record(conn: sqlite3.Connection, store, content_hash: str, *, kind: str,
           label: RepoClass | str | None, origin: str) -> sqlite3.Row:
    """Index an object already in ``store`` and mirror its label; return the ``artifacts`` row.

    A new identifier gets a row with ``kind``, ``label`` (``None`` → sensitive) and ``origin``. An
    identifier already indexed keeps its kind, created and origin (a kind conflict is not an error);
    its label is raised in both tables if ``label`` is stricter, and a weaker one is ignored."""
    check_id(content_hash)
    if kind not in KINDS:
        raise ValueError(f"unknown artifact kind: {kind!r}")
    if not isinstance(origin, str) or not any(
            origin.startswith(p) and len(origin) > len(p) for p in ("local:", "worker:")):
        raise ValueError(f"origin must be local:<producer> or worker:<id>, got {origin!r}")
    cls = _as_class(label)
    size = _object_size(store, content_hash)
    nested = conn.in_transaction
    conn.execute("SAVEPOINT artifact_record" if nested else "BEGIN IMMEDIATE")
    try:
        row = conn.execute("SELECT label FROM artifacts WHERE hash=?", (content_hash,)).fetchone()
        if row is None:
            prior = conn.execute("SELECT repo_class FROM labels WHERE artefact_id=?",
                                 (label_id(content_hash),)).fetchone()
            if prior is not None:           # never looser than an existing labels row; NULL = sensitive
                prior_cls = _RANKED.get(prior[0], MOST_SENSITIVE)
                if STRICTNESS[prior_cls] > STRICTNESS[cls]:
                    cls = prior_cls
            conn.execute("INSERT INTO artifacts(hash,kind,size,created,label,origin) VALUES(?,?,?,?,?,?)",
                         (content_hash, kind, size, time.time(), cls.value, origin))
        else:
            old = RepoClass(row[0])
            if STRICTNESS[cls] > STRICTNESS[old]:
                conn.execute("INSERT INTO artifact_label_raises(hash,label) VALUES(?,?)",
                             (content_hash, cls.value))
                conn.execute("UPDATE artifacts SET label=? WHERE hash=?", (cls.value, content_hash))
            else:
                cls = old
        _write_mirror(conn, content_hash, cls)
    except BaseException:
        if conn.in_transaction:
            if nested:
                conn.execute("ROLLBACK TO artifact_record")
                conn.execute("RELEASE artifact_record")
            else:
                conn.execute("ROLLBACK")
        raise
    conn.execute("RELEASE artifact_record" if nested else "COMMIT")
    return get(conn, content_hash)


def get(conn: sqlite3.Connection, content_hash: str) -> sqlite3.Row | None:
    """The ``artifacts`` row, or None when the object is unindexed (and so treated as sensitive)."""
    cur = conn.execute("SELECT hash,kind,size,created,label,origin,scanned_at FROM artifacts WHERE hash=?",
                       (check_id(content_hash),))
    cur.row_factory = sqlite3.Row
    return cur.fetchone()


def label_of(conn: sqlite3.Connection, content_hash: str) -> RepoClass:
    """Index class of an artifact; an unindexed object is the most sensitive class."""
    row = get(conn, content_hash)
    return RepoClass(row["label"]) if row is not None else MOST_SENSITIVE


# -- pins (section 8) ------------------------------------------------------------------------------
def pin(conn: sqlite3.Connection, content_hash: str, name: str, *, actor: str,
        note: str | None = None) -> None:
    """Pin an indexed artifact under ``name``; actor is ``human:<name>`` or ``rule:<id>``."""
    if get(conn, content_hash) is None:
        raise ArtifactNotFound(content_hash)
    conn.execute("INSERT INTO artifact_pins(hash,name,actor,pinned_at,note) VALUES(?,?,?,?,?)",
                 (content_hash, name, actor, time.time(), note))


def unpin(conn: sqlite3.Connection, content_hash: str, name: str) -> bool:
    """Delete one pin row; True when a pin was removed."""
    cur = conn.execute("DELETE FROM artifact_pins WHERE hash=? AND name=?", (check_id(content_hash), name))
    return cur.rowcount > 0


def pins(conn: sqlite3.Connection, content_hash: str) -> list[tuple[str, str, float, str | None]]:
    """``(name, actor, pinned_at, note)`` for every pin of an artifact, by name."""
    return [tuple(r) for r in conn.execute(
        "SELECT name,actor,pinned_at,note FROM artifact_pins WHERE hash=? ORDER BY name",
        (check_id(content_hash),))]


def is_pinned(conn: sqlite3.Connection, content_hash: str) -> bool:
    return conn.execute("SELECT 1 FROM artifact_pins WHERE hash=? LIMIT 1",
                        (check_id(content_hash),)).fetchone() is not None
