"""Decision log recorder: schema v11 ``decision_log`` and ``decision_outcomes`` (docs/DECISIONS.md section 8).

``record()`` writes one append-only row per routing choice; ``join_outcome()`` attaches an oracle receipt
to it. Both are the only writers of their tables. Neither reads a clock: ``now`` is an argument.

- Propensities are exact: ``Fraction`` or ``int`` only, each in [0, 1], summing to exactly 1 (SQL cannot sum
  fractions exactly, so this is checked here; the schema checks that every key and ``chosen`` are candidates).
  They are stored as ``"n/d"`` strings, one for every candidate (a missing candidate is recorded as ``0/1``).
- JSON is canonical (sorted keys, fixed separators, ASCII); a NaN or infinity anywhere is refused, and
  ``scores_raw`` holds integers only.
- A context over ``CONTEXT_CAP`` bytes is stored as a ``config`` artifact labelled with the row's label;
  then ``context_json`` is NULL and ``context_artifact = state_hash``. The artifact index stamps the
  ``created`` time of a newly indexed object itself (``artifacts.index.record``); the recorder does not.
- The id is derived from (decision_type, subject), so a replay gets the same id. Recording an identical row
  again returns the existing id; a different row for the same pair raises.
"""
from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import json
import math
import sqlite3
from fractions import Fraction
from typing import Any, Mapping, Sequence

from .artifacts import index
from .types import RepoClass

CONTEXT_CAP = 16_384
ID_TAG = b"hera-decision/1"
MODES = ("rules", "shadow", "canary", "promoted")
SERVED_BY = ("rules", "candidate")
FALLBACK_REASONS = ("abstain", "low_confidence", "invalid", "not_in_set", "error", "timeout", "budget",
                    "policy_unreadable")
LABEL_SOURCES = ("oracle", "human")
ABSTAIN_REASON_CAP = 200
CONTEXT_ORIGIN = "local:decisions"
_CLASSES = tuple(c.value for c in RepoClass)

_LOG_COLUMNS = ("id", "decision_type", "subject", "task_id", "created_at", "policy_id", "question_id",
                "question_version", "mode", "served_by", "explored", "state_hash", "context_json",
                "context_artifact", "label", "candidates_json", "filtered_out_json", "chosen",
                "propensities_json", "advice_json", "shadow_json", "fallback_reason")
_OUTCOME_COLUMNS = ("decision_id", "receipt_id", "verdict", "measured_json", "reported_json", "label_source",
                    "reviewed_by", "joined_at")


class DecisionLogError(ValueError):
    """A row the recorder refuses to write."""


# -- pure helpers ----------------------------------------------------------------------------------
def decision_id(decision_type: str, subject: str) -> str:
    """``dec-`` + first 32 hex of SHA-256(``hera-decision/1`` NUL type NUL subject)."""
    digest = hashlib.sha256(ID_TAG + b"\0" + decision_type.encode("utf-8") + b"\0" + subject.encode("utf-8"))
    return "dec-" + digest.hexdigest()[:32]


def canonical(obj: Any) -> str:
    """Canonical JSON text: sorted keys, fixed separators, ASCII only, no NaN or infinity."""
    try:
        return json.dumps(_plain(obj), sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                          allow_nan=False)
    except ValueError as e:
        raise DecisionLogError(f"not loggable as JSON: {e}") from None


def fraction_text(f: Fraction) -> str:
    return f"{f.numerator}/{f.denominator}"


def _plain(obj: Any) -> Any:
    """Plain JSON values: a Fraction becomes ``"n/d"``, a dataclass its fields, a tuple a list."""
    if obj is None or isinstance(obj, (bool, str)):
        return obj
    if isinstance(obj, int):
        return int(obj)
    if isinstance(obj, Fraction):
        return fraction_text(obj)
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise DecisionLogError(f"non-finite number {obj!r}")
        return obj
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {f.name: _plain(getattr(obj, f.name)) for f in dataclasses.fields(obj)}
    if isinstance(obj, Mapping):
        out = {}
        for k, v in obj.items():
            if not isinstance(k, str):
                raise DecisionLogError(f"JSON object keys must be strings, got {k!r}")
            out[k] = _plain(v)
        return out
    if isinstance(obj, (list, tuple)):
        return [_plain(v) for v in obj]
    raise DecisionLogError(f"not loggable as JSON: {type(obj).__name__}")


def _check_scores_raw(obj: Any) -> None:
    """Every ``scores_raw`` mapping, at any depth, holds integers only (a float would break json_valid)."""
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            if k == "scores_raw":
                if not isinstance(v, Mapping):
                    raise DecisionLogError("scores_raw must be a mapping of integers")
                for key, n in v.items():
                    if isinstance(n, bool) or not isinstance(n, int):
                        raise DecisionLogError(f"scores_raw[{key!r}] must be an integer, got {n!r}")
            else:
                _check_scores_raw(v)
    elif isinstance(obj, list):
        for v in obj:
            _check_scores_raw(v)


def _advice_plain(advice: Any) -> dict:
    plain = _plain(advice)
    if not isinstance(plain, dict):
        raise DecisionLogError("advice must be a mapping or a dataclass")
    _cap_reasons(plain)
    _check_scores_raw(plain)
    return plain


def _cap_reasons(obj: Any) -> None:
    """Cap every ``abstain_reason`` at any depth (a shadow Consult nests its Advice)."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == "abstain_reason" and isinstance(v, str) and len(v) > ABSTAIN_REASON_CAP:
                obj[k] = v[:ABSTAIN_REASON_CAP]
            else:
                _cap_reasons(v)
    elif isinstance(obj, list):
        for v in obj:
            _cap_reasons(v)


def check_propensities(candidates: Sequence[str], propensities: Mapping[str, Any]) -> dict[str, Fraction]:
    """Exact propensities for every candidate, in candidate order; refuses anything that is not a
    Fraction or int in [0, 1], a key outside the candidates, or a sum other than exactly 1."""
    if not isinstance(propensities, Mapping):
        raise DecisionLogError("propensities must be a mapping")
    out: dict[str, Fraction] = {}
    for key, value in propensities.items():
        if key not in candidates:
            raise DecisionLogError(f"propensity for a non-candidate: {key!r}")
        if isinstance(value, bool) or not isinstance(value, (int, Fraction)):
            raise DecisionLogError(f"propensity of {key!r} must be an exact Fraction or int, got {value!r}")
        f = Fraction(value)
        if not 0 <= f <= 1:
            raise DecisionLogError(f"propensity of {key!r} is outside [0, 1]: {f}")
        out[key] = f
    total = sum(out.values(), Fraction(0))
    if total != 1:
        raise DecisionLogError(f"propensities sum to {total}, not exactly 1")
    return {c: out.get(c, Fraction(0)) for c in candidates}


def _label(label: RepoClass | str | None) -> str:
    """The row's class; None or an unknown value is the most sensitive class."""
    value = label.value if isinstance(label, RepoClass) else label
    return value if value in _CLASSES else RepoClass.SENSITIVE.value


def _question(question: Any) -> tuple[str, int, str | None]:
    get = question.get if isinstance(question, Mapping) else (lambda k, d=None: getattr(question, k, d))
    qid, version, dtype = get("id"), get("version"), get("decision_type")
    if not isinstance(qid, str) or not qid:
        raise DecisionLogError("question.id must be a non-empty string")
    if isinstance(version, bool) or not isinstance(version, int):
        raise DecisionLogError("question.version must be an integer")
    return qid, version, dtype


def _text(name: str, value: Any, *, optional: bool = False) -> None:
    if optional and value is None:
        return
    if not isinstance(value, str) or not value:
        raise DecisionLogError(f"{name} must be a non-empty string")


def _number(name: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise DecisionLogError(f"{name} must be a finite number (the caller's clock reading)")
    return float(value)


@contextlib.contextmanager
def _atomic(conn: sqlite3.Connection, name: str):
    """BEGIN IMMEDIATE, or a savepoint when the caller already holds a transaction."""
    nested = conn.in_transaction
    conn.execute(f"SAVEPOINT {name}" if nested else "BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        if conn.in_transaction:
            if nested:
                conn.execute(f"ROLLBACK TO {name}")
                conn.execute(f"RELEASE {name}")
            else:
                conn.execute("ROLLBACK")
        raise
    conn.execute(f"RELEASE {name}" if nested else "COMMIT")


# -- record ----------------------------------------------------------------------------------------
def build_row(*, decision_type: str, subject: str, task_id: str | None, question: Any, policy_id: str,
              mode: str, served_by: str, context: Mapping, label: RepoClass | str | None,
              candidates: Sequence[str], filtered_out: Sequence[Mapping], chosen: str,
              propensities: Mapping[str, Any], advice: Any = None, shadow: Sequence[Any] = (),
              fallback_reason: str | None = None, now: float) -> tuple[dict, bytes]:
    """The ``decision_log`` row ``record`` would write, and the canonical context bytes. Pure."""
    _text("decision_type", decision_type)
    if not any(ch == "." and 0 < i < len(decision_type) - 1 for i, ch in enumerate(decision_type)):
        raise DecisionLogError(f"decision_type must look like 'area.name', got {decision_type!r}")
    _text("subject", subject)
    _text("task_id", task_id, optional=True)
    _text("policy_id", policy_id)
    qid, qversion, qtype = _question(question)
    if qtype is not None and qtype != decision_type:
        raise DecisionLogError(f"question is for {qtype!r}, not {decision_type!r}")
    if mode not in MODES:
        raise DecisionLogError(f"unknown mode {mode!r}")
    if served_by not in SERVED_BY:
        raise DecisionLogError(f"unknown served_by {served_by!r}")
    if mode in ("rules", "shadow") and served_by != "rules":
        raise DecisionLogError(f"mode {mode!r} is always served by the rules")
    if fallback_reason is not None and fallback_reason not in FALLBACK_REASONS:
        raise DecisionLogError(f"unknown fallback_reason {fallback_reason!r}")
    if isinstance(candidates, (str, bytes)) or not candidates:
        raise DecisionLogError("candidates must be a non-empty sequence of option names")
    cands = list(candidates)
    if not all(isinstance(c, str) and c for c in cands) or len(set(cands)) != len(cands):
        raise DecisionLogError("candidates must be distinct non-empty strings")
    if chosen not in cands:
        raise DecisionLogError(f"chosen {chosen!r} is not a candidate")
    removed = []
    for item in filtered_out:
        if not isinstance(item, Mapping) or set(item) != {"option", "reason"} \
                or not all(isinstance(item[k], str) and item[k] for k in ("option", "reason")):
            raise DecisionLogError("filtered_out entries are {option, reason} strings")
        if item["option"] in cands:
            raise DecisionLogError(f"{item['option']!r} is both a candidate and filtered out")
        removed.append({"option": item["option"], "reason": item["reason"]})
    probs = check_propensities(cands, propensities)
    if probs[chosen] == 0:
        raise DecisionLogError(f"chosen {chosen!r} has propensity 0")
    if mode in ("rules", "shadow") and probs[chosen] != 1:
        raise DecisionLogError(f"mode {mode!r} puts propensity 1 on the acted-on option")
    if not isinstance(context, Mapping):
        raise DecisionLogError("context must be a mapping")
    context_text = canonical(context)
    context_bytes = context_text.encode("ascii")
    state_hash = hashlib.sha256(context_bytes).hexdigest()
    big = len(context_bytes) > CONTEXT_CAP
    row = {
        "id": decision_id(decision_type, subject), "decision_type": decision_type, "subject": subject,
        "task_id": task_id, "created_at": _number("now", now), "policy_id": policy_id, "question_id": qid,
        "question_version": qversion, "mode": mode, "served_by": served_by, "explored": 0,
        "state_hash": state_hash, "context_json": None if big else context_text,
        "context_artifact": state_hash if big else None, "label": _label(label),
        "candidates_json": canonical(cands), "filtered_out_json": canonical(removed), "chosen": chosen,
        "propensities_json": canonical({k: fraction_text(v) for k, v in probs.items()}),
        "advice_json": None if advice is None else canonical(_advice_plain(advice)),
        "shadow_json": canonical([_advice_plain(s) for s in shadow]),
        "fallback_reason": fallback_reason,
    }
    return row, context_bytes


def record(conn: sqlite3.Connection, *, decision_type: str, subject: str, task_id: str | None, question: Any,
           policy_id: str, mode: str, served_by: str, context: Mapping, label: RepoClass | str | None,
           candidates: Sequence[str], filtered_out: Sequence[Mapping], chosen: str,
           propensities: Mapping[str, Any], advice: Any = None, shadow: Sequence[Any] = (),
           fallback_reason: str | None = None, store=None, now: float) -> str:
    """Append one ``decision_log`` row and return its id. ``store`` (an artifact store) is needed only
    when the canonical context is over ``CONTEXT_CAP`` bytes."""
    row, context_bytes = build_row(
        decision_type=decision_type, subject=subject, task_id=task_id, question=question, policy_id=policy_id,
        mode=mode, served_by=served_by, context=context, label=label, candidates=candidates,
        filtered_out=filtered_out, chosen=chosen, propensities=propensities, advice=advice, shadow=shadow,
        fallback_reason=fallback_reason, now=now)
    existing = _existing(conn, "decision_log", _LOG_COLUMNS,
                         "decision_type = ? AND subject = ?", (decision_type, subject))
    if existing is not None:
        return _same_or_raise(existing, row, _LOG_COLUMNS, "decision_log", row["id"])
    if row["context_artifact"] is not None:
        if store is None:
            raise DecisionLogError(f"context is over {CONTEXT_CAP} bytes and no artifact store was given")
        stored = store.put(context_bytes)
        if stored != row["state_hash"]:
            raise DecisionLogError("artifact store returned a different hash for the context")
    with _atomic(conn, "decision_record"):
        if row["context_artifact"] is not None:
            index.record(conn, store, row["context_artifact"], kind="config", label=row["label"],
                         origin=CONTEXT_ORIGIN)
        conn.execute(f"INSERT INTO decision_log({','.join(_LOG_COLUMNS)}) "
                     f"VALUES({','.join('?' * len(_LOG_COLUMNS))})", tuple(row[c] for c in _LOG_COLUMNS))
    return row["id"]


def _existing(conn, table, columns, where, args):
    cur = conn.execute(f"SELECT {','.join(columns)} FROM {table} WHERE {where}", args)
    found = cur.fetchone()
    return None if found is None else dict(zip(columns, tuple(found)))


def _same_or_raise(existing: dict, row: dict, columns, table: str, ident):
    diff = [c for c in columns if c in row and existing[c] != row[c]]
    if diff:
        raise DecisionLogError(f"{table} already holds a different row for this key (differs in {diff})")
    return ident


# -- outcomes --------------------------------------------------------------------------------------
def join_outcome(conn: sqlite3.Connection, decision_id: str, receipt_id: str, *, measured: Mapping,
                 reported: Mapping | None = None, label_source: str = "oracle", reviewed_by: str | None = None,
                 now: float) -> int:
    """Attach an oracle receipt to a decision; return the ``decision_outcomes`` id. The verdict is
    copied from ``verdicts``, never passed in; the receipt must belong to the decision's task."""
    _text("decision_id", decision_id)
    _text("receipt_id", receipt_id)
    if label_source not in LABEL_SOURCES:
        raise DecisionLogError(f"unknown label_source {label_source!r}")
    if reviewed_by is not None and (not isinstance(reviewed_by, str) or not reviewed_by.startswith("human:")
                                    or len(reviewed_by) <= len("human:")):
        raise DecisionLogError("reviewed_by must be human:<name>")
    if label_source == "human" and reviewed_by is None:
        raise DecisionLogError("a human label needs reviewed_by")
    if not isinstance(measured, Mapping):
        raise DecisionLogError("measured must be a mapping")
    if reported is not None and not isinstance(reported, Mapping):
        raise DecisionLogError("reported must be a mapping or None")
    decision = conn.execute("SELECT task_id FROM decision_log WHERE id = ?", (decision_id,)).fetchone()
    if decision is None:
        raise DecisionLogError(f"no decision {decision_id!r}")
    oracle = conn.execute("SELECT r.task_id, v.verdict FROM receipts r JOIN verdicts v ON v.receipt_id = r.id "
                          "WHERE r.id = ?", (receipt_id,)).fetchone()
    if oracle is None:
        raise DecisionLogError(f"{receipt_id!r} is not an oracle receipt with a verdict")
    if decision[0] is None or oracle[0] != decision[0]:
        raise DecisionLogError(f"receipt {receipt_id!r} is for another task than decision {decision_id!r}")
    row = {"decision_id": decision_id, "receipt_id": receipt_id, "verdict": oracle[1],
           "measured_json": canonical(measured), "reported_json": None if reported is None else canonical(reported),
           "label_source": label_source, "reviewed_by": reviewed_by, "joined_at": _number("now", now)}
    existing = _existing(conn, "decision_outcomes", ("id",) + _OUTCOME_COLUMNS,
                         "decision_id = ? AND receipt_id = ?", (decision_id, receipt_id))
    if existing is not None:
        return _same_or_raise(existing, row, _OUTCOME_COLUMNS, "decision_outcomes", existing["id"])
    with _atomic(conn, "decision_join"):
        cur = conn.execute(f"INSERT INTO decision_outcomes({','.join(_OUTCOME_COLUMNS)}) "
                           f"VALUES({','.join('?' * len(_OUTCOME_COLUMNS))})",
                           tuple(row[c] for c in _OUTCOME_COLUMNS))
    return int(cur.lastrowid)


# -- export (DL.3, docs/DECISIONS.md section 9) ----------------------------------------------------
EXPORT_FORMAT = "hera-decisions/1"
EXPORT_ORIGIN = "local:decisions-export"
DECISIONS_FILE, OUTCOMES_FILE, MANIFEST_FILE = "decisions.jsonl", "outcomes.jsonl", "manifest.json"
# Whitelists (README rule 6). ``reported_json`` (worker self-report) and ``created_at`` of outcomes' joins
# are left out on purpose; free-text ``abstain_reason`` is dropped from advice entries.
EXPORT_LOG_COLUMNS = ("id", "decision_type", "subject", "task_id", "created_at", "policy_id", "question_id",
                      "question_version", "mode", "served_by", "explored", "state_hash", "context_json",
                      "context_artifact", "label", "candidates_json", "filtered_out_json", "chosen",
                      "propensities_json", "advice_json", "shadow_json", "fallback_reason")
EXPORT_OUTCOME_COLUMNS = ("id", "decision_id", "receipt_id", "verdict", "measured_json", "label_source",
                          "reviewed_by")
_JSON_COLUMNS = ("context_json", "candidates_json", "filtered_out_json", "propensities_json", "advice_json",
                 "shadow_json", "measured_json")


def _scrub_advice(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _scrub_advice(v) for k, v in value.items() if k != "abstain_reason"}
    if isinstance(value, list):
        return [_scrub_advice(v) for v in value]
    return value


def _export_row(raw: Mapping, columns: Sequence[str]) -> dict:
    row = {}
    for c in columns:
        v = raw[c]
        if c in _JSON_COLUMNS and v is not None:
            v = json.loads(v)
            if c in ("advice_json", "shadow_json"):
                v = _scrub_advice(v)
        row[c[:-5] if c in _JSON_COLUMNS else c] = v
    return row


def _jsonl(rows: Sequence[Mapping]) -> bytes:
    return b"".join(canonical(r).encode("ascii") + b"\n" for r in rows)


def _allowed_classes(allow_classes) -> tuple[RepoClass, ...]:
    if isinstance(allow_classes, (str, RepoClass)):
        allow_classes = (allow_classes,)
    out = {RepoClass(c) for c in allow_classes}
    if not out:
        raise ValueError("allow_classes is empty: nothing could be exported")
    return tuple(sorted(out, key=index.STRICTNESS.__getitem__))


def collect_export(conn: sqlite3.Connection, *, decision_type: str | None = None,
                   allow_classes=(RepoClass.PUBLIC,)) -> tuple[list[dict], list[dict], dict]:
    """The exportable decision rows, their outcome rows and the counts. Read-only, deterministic."""
    allowed = {c.value for c in _allowed_classes(allow_classes)}
    where, args = ("WHERE decision_type = ?", (decision_type,)) if decision_type else ("", ())
    cur = conn.execute(f"SELECT {','.join(_LOG_COLUMNS)} FROM decision_log {where} ORDER BY created_at, id", args)
    rows, skipped, seen = [], 0, 0
    for found in cur.fetchall():
        seen += 1
        raw = dict(zip(_LOG_COLUMNS, tuple(found)))
        if _label(raw["label"]) not in allowed:
            skipped += 1
            continue
        rows.append(raw)
    kept = {r["id"] for r in rows}
    outcomes = []
    cur = conn.execute(f"SELECT {','.join(EXPORT_OUTCOME_COLUMNS)} FROM decision_outcomes ORDER BY decision_id, id")
    for found in cur.fetchall():
        raw = dict(zip(EXPORT_OUTCOME_COLUMNS, tuple(found)))
        if raw["decision_id"] in kept:
            outcomes.append(_export_row(raw, EXPORT_OUTCOME_COLUMNS))
    by_mode = {m: 0 for m in MODES}
    for r in rows:
        by_mode[r["mode"]] += 1
    counts = {"decisions_seen": seen, "exported": len(rows), "outcomes": len(outcomes),
              "skipped_class_not_allowed": skipped, "rows_by_mode": by_mode}
    return [_export_row(r, EXPORT_LOG_COLUMNS) for r in rows], outcomes, counts


@dataclasses.dataclass(frozen=True)
class DecisionsExport:
    dataset_hash: str
    decisions_hash: str
    outcomes_hash: str
    manifest_hash: str
    label: RepoClass
    counts: dict
    ope_usable: bool


def export_decisions(conn: sqlite3.Connection, store, *, decision_type: str | None = None,
                     allow_classes=(RepoClass.PUBLIC,), code_commit: str | None = None) -> DecisionsExport:
    """Store the export as a ``dataset`` tree artifact; same store and arguments give the same id."""
    from .artifacts import manifest as tree
    allowed = _allowed_classes(allow_classes)
    if code_commit is not None and (not isinstance(code_commit, str) or not code_commit):
        raise ValueError("code_commit must be a non-empty string or None")
    rows, outcomes, counts = collect_export(conn, decision_type=decision_type, allow_classes=allowed)
    included = {RepoClass(r["label"]) for r in rows} or {allowed[-1]}
    label = max(included, key=index.STRICTNESS.__getitem__)
    by_mode = counts["rows_by_mode"]
    ope_usable = bool(rows) and by_mode["rules"] == 0 and by_mode["shadow"] == 0
    meta = {"format": EXPORT_FORMAT, "code_commit": code_commit, "label": label.value, "counts": counts,
            "ope_usable": ope_usable,
            "filters": {"decision_type": decision_type, "allow_classes": [c.value for c in allowed]}}
    files = {DECISIONS_FILE: _jsonl(rows), OUTCOMES_FILE: _jsonl(outcomes),
             MANIFEST_FILE: canonical(meta).encode("ascii")}
    hashes, entries = {}, []
    for path in sorted(files):
        hashes[path] = store.put(files[path])
        entries.append({"path": path, "sha256": hashes[path], "size": len(files[path])})
    dataset_hash = store.put(tree.encode_manifest(entries))
    with _atomic(conn, "decisions_export"):
        for h in (*(hashes[p] for p in sorted(hashes)), dataset_hash):
            index.record(conn, store, h, kind="dataset", label=label, origin=EXPORT_ORIGIN)
    return DecisionsExport(dataset_hash=dataset_hash, decisions_hash=hashes[DECISIONS_FILE],
                           outcomes_hash=hashes[OUTCOMES_FILE], manifest_hash=hashes[MANIFEST_FILE],
                           label=label, counts=counts, ope_usable=ope_usable)
