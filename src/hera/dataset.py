"""Export verified trajectories as a training dataset (unit W3b.1).

``export_dataset`` reads every finished attempt, keeps only verified ``PASS`` trajectories, splits
them into train and held-out **by task**, and stores the result as a tree artifact of kind
``dataset``:

- ``train.jsonl`` and ``heldout.jsonl``: one canonical JSON object per line (sorted keys, fixed
  separators, ASCII), rows ordered by task id, attempt number and attempt id;
- ``heldout_tasks.json``: the frozen held-out task list, ``{"format":"hera-heldout/1","tasks":[...]}``
  (docs/EXPERIMENTS.md section 7), also recorded on its own: its hash is ``heldout_hash``;
- ``manifest.json``: filter settings, counts, label, ``heldout_hash`` and the code commit if given.

Filters, in order (each skipped attempt is counted under one reason):

1. ``budget_censored``: a budget cap is not a failure, and it is not training data either (rule 7);
2. ``fail`` / ``unverified``: anything that is not a ``PASS`` verdict;
3. ``in_process_only``: a pass whose receipt says some requirement passed on in-process checks
   alone (forgeable); skipped unless ``include_in_process_only`` is true;
4. ``unsandboxed``: a pass whose checks ran with no sandbox, or whose receipt does not name the
   mechanism (the candidate could have written its own results); never exported;
5. ``unlabelled``: the repository class is missing or unknown (default-deny, rule 4); never exported;
6. ``class_not_allowed``: the class is not in ``allow_classes`` (default: public only).

The side of a task is a pure function of its id: ``sha256(salt NUL task_id)`` read as a fraction in
[0, 1); below ``heldout_fraction`` means held-out. So every trajectory of a task lands on one side.

Rows copy only whitelisted fields of ``trajectory.build_trajectory`` (never a checkset, a check, a
receipt body, a verdict's reasons or an event note), so hidden-check content cannot reach a dataset
(rule 6). The dataset and every member are labelled with the strictest class included; an empty
dataset takes the strictest allowed class. Everything stays on this machine; nothing here sends.

Same store and same arguments give the same ``dataset_hash``: nothing time-dependent is written.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass, field

from .artifacts import index, manifest
from .privacy.policy import Policy, repo_class_for_attempt
from .report import _receipt_facts
from .trajectory import build_trajectory, has_sensitive_label
from .types import RepoClass

FORMAT = "hera-dataset/1"
HELDOUT_FORMAT = "hera-heldout/1"
SPLIT_SALT = "hera-split/1"
DEFAULT_HELDOUT_FRACTION = 0.2
ORIGIN = "local:dataset"

TRAIN_FILE = "train.jsonl"
HELDOUT_FILE = "heldout.jsonl"
HELDOUT_TASKS_FILE = "heldout_tasks.json"
MANIFEST_FILE = "manifest.json"

# The only trajectory fields that may enter a row (README rule 6: a whitelist, never a blacklist).
ROW_FIELDS = ("task_id", "attempt_id", "attempt_seq", "tier", "provider", "model_id",
              "receipt_id", "verdict", "steps")
SKIP_REASONS = ("budget_censored", "fail", "unverified", "in_process_only", "unsandboxed",
                "unlabelled", "class_not_allowed")


@dataclass(frozen=True)
class DatasetExport:
    dataset_hash: str                 # the tree manifest: the dataset identifier
    heldout_hash: str                 # the frozen held-out task list (hera-heldout/1)
    heldout_file_hash: str            # heldout.jsonl
    train_hash: str                   # train.jsonl
    manifest_hash: str                # manifest.json
    label: RepoClass
    counts: dict = field(default_factory=dict)
    train_tasks: tuple[str, ...] = ()
    heldout_tasks: tuple[str, ...] = ()


def canonical(obj) -> bytes:
    """Canonical JSON bytes: sorted keys, fixed separators, ASCII only. Strict JSON: NaN and
    +/-Infinity (which a model can put in tool arguments) are written as null."""
    opts = {"sort_keys": True, "separators": (",", ":"), "ensure_ascii": True, "allow_nan": False}
    try:
        text = json.dumps(obj, **opts)
    except ValueError:
        # A round trip maps every non-finite constant to None; any other ValueError raises again.
        text = json.dumps(json.loads(json.dumps(obj), parse_constant=lambda _: None), **opts)
    return text.encode("ascii")


def split_point(task_id: str, salt: str = SPLIT_SALT) -> float:
    """Where ``task_id`` falls in [0, 1): the first 8 bytes of ``sha256(salt NUL task_id)``."""
    digest = hashlib.sha256(salt.encode("utf-8") + b"\0" + task_id.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") / float(1 << 64)


def is_heldout(task_id: str, heldout_fraction: float = DEFAULT_HELDOUT_FRACTION,
               salt: str = SPLIT_SALT) -> bool:
    return split_point(task_id, salt) < heldout_fraction


def _check_fraction(f: object) -> float:
    if isinstance(f, bool) or not isinstance(f, (int, float)) or not 0.0 <= float(f) <= 1.0:
        raise ValueError(f"heldout_fraction must be a number in [0, 1], got {f!r}")
    return float(f)


def _allowed(allow_classes) -> tuple[RepoClass, ...]:
    if isinstance(allow_classes, (str, RepoClass)):
        allow_classes = (allow_classes,)
    out = {RepoClass(c) for c in allow_classes}        # an unknown name raises ValueError
    if not out:
        raise ValueError("allow_classes is empty: nothing could be exported")
    return tuple(sorted(out, key=index.STRICTNESS.__getitem__))


def _parse_class(value) -> RepoClass | None:
    try:
        return RepoClass(value) if value else None
    except ValueError:
        return None


def _repo_class(conn: sqlite3.Connection, task_id: str, attempt_id: str,
                policy: Policy | None = None) -> RepoClass | None:
    """The stricter of the policy class now and the class recorded with the trajectory, if any;
    ``sensitive`` when any artefact label of the attempt is. None when the policy class is missing or
    either class is not a known one (the attempt is then never exported)."""
    classified = repo_class_for_attempt(conn, task_id, attempt_id)
    if classified is None:
        return None
    repo_id, raw_class = classified
    cls = _parse_class(raw_class)
    if cls is None:
        return None
    if policy is not None:
        cls = max(cls, policy.repo_class(repo_id), key=index.STRICTNESS.__getitem__)
    rec = conn.execute("SELECT repo_class FROM trajectories WHERE attempt_id=?", (attempt_id,)).fetchone()
    if rec is not None:
        recorded = _parse_class(rec[0])
        if recorded is None:
            return None
        cls = max(cls, recorded, key=index.STRICTNESS.__getitem__)
    if has_sensitive_label(conn, attempt_id):
        return RepoClass.SENSITIVE
    return cls


def _jsonl(rows: list[dict]) -> bytes:
    return b"".join(canonical(r) + b"\n" for r in rows)


def collect(conn: sqlite3.Connection, *, allow_classes=(RepoClass.PUBLIC,),
            include_in_process_only: bool = False, policy: Policy | None = None) -> tuple[list[dict], dict]:
    """The exportable rows (ordered) and the counts of what was seen and skipped. Read-only."""
    allowed = set(_allowed(allow_classes))
    skipped = {k: 0 for k in SKIP_REASONS}
    rows: list[dict] = []
    attempts = conn.execute("SELECT id FROM attempts WHERE status != 'running' ORDER BY task_id, seq, id").fetchall()
    for (attempt_id,) in attempts:
        t = build_trajectory(conn, attempt_id)
        if t["outcome"] == "budget_censored":
            skipped["budget_censored"] += 1
            continue
        if t["outcome"] != "pass":
            skipped["fail" if t["outcome"] == "fail" else "unverified"] += 1
            continue
        facts = _receipt_facts(conn, t["receipt_id"])
        if facts is None:                          # build_trajectory said pass, so this cannot happen
            skipped["unverified"] += 1
            continue
        if facts["in_process_only"] and not include_in_process_only:
            skipped["in_process_only"] += 1
            continue
        if facts["unsandboxed"] is not False:      # no sandbox, or the receipt does not say: forgeable
            skipped["unsandboxed"] += 1
            continue
        cls = _repo_class(conn, t["task_id"], attempt_id, policy)
        if cls is None:
            skipped["unlabelled"] += 1
            continue
        if cls not in allowed:
            skipped["class_not_allowed"] += 1
            continue
        row = {k: t[k] for k in ROW_FIELDS}
        row["repo_class"] = cls.value
        rows.append(row)
    rows.sort(key=lambda r: (r["task_id"], r["attempt_seq"], r["attempt_id"]))
    return rows, {"attempts_seen": len(attempts), "exported": len(rows), "skipped": skipped}


def export_dataset(conn: sqlite3.Connection, store, *, allow_classes=(RepoClass.PUBLIC,),
                   include_in_process_only: bool = False,
                   heldout_fraction: float = DEFAULT_HELDOUT_FRACTION, salt: str = SPLIT_SALT,
                   code_commit: str | None = None, policy: Policy | None = None) -> DatasetExport:
    """Build the dataset, store it in ``store`` and index it with kind ``dataset``; see the module doc."""
    fraction = _check_fraction(heldout_fraction)
    if not isinstance(salt, str) or not salt:
        raise ValueError("salt must be a non-empty string")
    if code_commit is not None and (not isinstance(code_commit, str) or not code_commit):
        raise ValueError("code_commit must be a non-empty string or None")
    allowed = _allowed(allow_classes)
    # Collect a consistent policy and attempt snapshot without locking out concurrent writers.
    snapshot = not conn.in_transaction
    if snapshot:
        conn.execute("BEGIN")
    try:
        rows, counts = collect(conn, allow_classes=allowed, include_in_process_only=include_in_process_only,
                               policy=policy)
    finally:
        if snapshot:
            conn.execute("ROLLBACK")

    train = [r for r in rows if not is_heldout(r["task_id"], fraction, salt)]
    held = [r for r in rows if is_heldout(r["task_id"], fraction, salt)]
    train_tasks = tuple(sorted({r["task_id"] for r in train}))
    heldout_tasks = tuple(sorted({r["task_id"] for r in held}))
    if set(train_tasks) & set(heldout_tasks):                 # cannot happen: the side is per task
        raise AssertionError("a task landed on both sides of the split")

    included = {RepoClass(r["repo_class"]) for r in rows} or {allowed[-1]}
    label = max(included, key=index.STRICTNESS.__getitem__)

    heldout_list = canonical({"format": HELDOUT_FORMAT, "tasks": list(heldout_tasks)})
    heldout_hash = hashlib.sha256(heldout_list).hexdigest()
    counts = dict(counts, train=len(train), heldout=len(held),
                  train_tasks=len(train_tasks), heldout_tasks=len(heldout_tasks))
    meta = {"format": FORMAT, "code_commit": code_commit, "label": label.value,
            "heldout_hash": heldout_hash, "counts": counts,
            "filters": {"outcome": "pass", "allow_classes": [c.value for c in allowed],
                        "include_in_process_only": bool(include_in_process_only),
                        "sandboxed_only": True,
                        "heldout_fraction": fraction, "salt": salt, "split": "by-task-sha256"}}
    files = {TRAIN_FILE: _jsonl(train), HELDOUT_FILE: _jsonl(held), HELDOUT_TASKS_FILE: heldout_list,
             MANIFEST_FILE: canonical(meta)}

    hashes, entries = {}, []
    for path in sorted(files):
        hashes[path] = store.put(files[path])
        entries.append({"path": path, "sha256": hashes[path], "size": len(files[path])})
    dataset_hash = store.put(manifest.encode_manifest(entries))
    if hashes[HELDOUT_TASKS_FILE] != heldout_hash:
        raise AssertionError("stored held-out list does not hash to heldout_hash")

    nested = conn.in_transaction
    conn.execute("SAVEPOINT dataset_export" if nested else "BEGIN IMMEDIATE")
    try:
        for h in (*(hashes[p] for p in sorted(hashes)), dataset_hash):
            index.record(conn, store, h, kind="dataset", label=label, origin=ORIGIN)
    except BaseException:
        if nested:
            conn.execute("ROLLBACK TO dataset_export")
            conn.execute("RELEASE dataset_export")
        elif conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    conn.execute("RELEASE dataset_export" if nested else "COMMIT")

    return DatasetExport(dataset_hash=dataset_hash, heldout_hash=heldout_hash,
                         heldout_file_hash=hashes[HELDOUT_FILE], train_hash=hashes[TRAIN_FILE],
                         manifest_hash=hashes[MANIFEST_FILE], label=label, counts=counts,
                         train_tasks=train_tasks, heldout_tasks=heldout_tasks)
