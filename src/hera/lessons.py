"""Lessons store (unit W5.A1, stage A harness learning). Store only; no CLI here.

A lesson is a small strict record in the format borrowed from SAFO's ``docs/lessons.md``: what
happened, the evidence, the rule now, and the test. It is stored as a content-addressed artifact
(kind ``config``, origin ``local:lesson``, label left unset so the index makes it sensitive). The
identifier is the artifact hash of the canonical JSON, so the same content gives the same identifier.

The list of lessons is a listing over the artifacts index filtered by origin ``local:lesson`` (no
manifest artifact to keep in step, no schema change), sorted by identifier.

Lessons are data for later stage-A units. They have no authority over verdicts, privacy or
promotion; nothing in ``oracle/``, ``privacy/`` or ``experiments/promotion.py`` may import this module.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass

from .artifacts import index
from .artifacts.store import ArtifactNotFound, check_id

ORIGIN = "local:lesson"
PIN_NAME = "lesson"          # a pin is a gc root, so a lesson is never collected as unreferenced
MAX_TITLE = 120
MAX_TEXT = 4000
FIELDS = frozenset({"title", "what_happened", "evidence", "rule_now", "test", "created_by", "supersedes"})
_REQUIRED = ("title", "what_happened", "evidence", "rule_now", "test", "created_by")
_ACTOR = re.compile(r"(human|rule):[A-Za-z0-9._-]+")


class LessonError(ValueError):
    """A lesson is malformed, cites no (or unknown) evidence, or supersedes badly."""


@dataclass(frozen=True)
class Lesson:
    id: str
    title: str
    what_happened: str
    evidence: tuple[str, ...]
    rule_now: str
    test: str
    created_by: str
    supersedes: str | None = None


def _check_utf8(v: str, name: str) -> None:
    """Refuse text with no UTF-8 form (a lone surrogate): it can be neither stored nor queried."""
    try:
        v.encode("utf-8")
    except UnicodeEncodeError:
        raise LessonError(f"{name} is not valid Unicode text") from None


def _text(data: dict, name: str, limit: int) -> str:
    v = data[name]
    if not isinstance(v, str) or not v.strip():
        raise LessonError(f"{name} must be a non-empty string")
    if len(v) > limit:
        raise LessonError(f"{name} is longer than {limit} characters")
    _check_utf8(v, name)
    return v


def _validate(data: object) -> dict:
    """Return the canonical field dict for ``data`` or raise LessonError (no database needed)."""
    if not isinstance(data, dict):
        raise LessonError("a lesson is a mapping of fields")
    unknown = set(data) - FIELDS
    if unknown:
        raise LessonError(f"unknown lesson fields: {sorted(map(str, unknown))}")
    missing = [f for f in _REQUIRED if f not in data]
    if missing:
        raise LessonError(f"missing lesson fields: {missing}")
    out = {
        "title": _text(data, "title", MAX_TITLE),
        "what_happened": _text(data, "what_happened", MAX_TEXT),
        "rule_now": _text(data, "rule_now", MAX_TEXT),
        "test": _text(data, "test", MAX_TEXT),
    }
    ev = data["evidence"]
    if not isinstance(ev, (list, tuple)) or not ev:
        raise LessonError("a lesson needs at least one evidence id (receipt or attempt)")
    if not all(isinstance(e, str) and e.strip() and e == e.strip() for e in ev):
        raise LessonError("evidence ids must be non-empty strings")
    for e in ev:
        _check_utf8(e, "evidence id")
    out["evidence"] = sorted(set(ev))
    actor = data["created_by"]
    if not isinstance(actor, str) or not _ACTOR.fullmatch(actor):
        raise LessonError("created_by must be human:<name> or rule:<id>")
    out["created_by"] = actor
    if data.get("supersedes") is not None:
        try:
            out["supersedes"] = check_id(data["supersedes"])
        except ValueError as exc:
            raise LessonError(str(exc)) from None
    return out


def _bytes(fields: dict) -> bytes:
    return json.dumps(fields, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _lesson(lesson_id: str, f: dict) -> Lesson:
    return Lesson(lesson_id, f["title"], f["what_happened"], tuple(f["evidence"]), f["rule_now"],
                  f["test"], f["created_by"], f.get("supersedes"))


def _exists(conn: sqlite3.Connection, evidence_id: str) -> bool:
    return any(conn.execute(f"SELECT 1 FROM {t} WHERE id=?", (evidence_id,)).fetchone() is not None
               for t in ("receipts", "attempts"))


def add(conn: sqlite3.Connection, store, data: dict) -> str:
    """Validate and store a lesson; return its identifier. Adding the same content again is a no-op."""
    fields = _validate(data)
    for e in fields["evidence"]:
        if not _exists(conn, e):
            raise LessonError(f"evidence id not found in receipts or attempts: {e}")
    old = fields.get("supersedes")
    if old is not None:
        if get(conn, store, old) is None:
            raise LessonError(f"superseded lesson not found: {old}")
        successor = superseded_by(conn, store, old)
        if successor is not None and successor != hashlib.sha256(_bytes(fields)).hexdigest():
            raise LessonError(f"lesson {old} is already superseded by {successor}")
    lesson_id = store.put(_bytes(fields))
    row = index.record(conn, store, lesson_id, kind="config", label=None, origin=ORIGIN)
    if row["origin"] != ORIGIN or row["kind"] != "config":      # an indexed hash keeps both
        raise LessonError(f"cannot add lesson: {lesson_id} is already indexed as {row['kind']} "
                          f"from {row['origin']}")
    if not index.is_pinned(conn, lesson_id):
        index.pin(conn, lesson_id, PIN_NAME, actor=fields["created_by"])
    return lesson_id


def get(conn: sqlite3.Connection, store, lesson_id: str) -> Lesson | None:
    """The lesson with this identifier, or None when it is not an indexed lesson."""
    row = index.get(conn, lesson_id)
    if row is None or row["origin"] != ORIGIN or row["kind"] != "config":
        return None
    try:
        fields = _validate(json.loads(store.get(lesson_id)))
    except ArtifactNotFound:
        return None
    except (ValueError, UnicodeDecodeError) as exc:
        raise LessonError(f"stored lesson {lesson_id} is malformed: {exc}") from None
    return _lesson(lesson_id, fields)


def list_lessons(conn: sqlite3.Connection, store, *, include_superseded: bool = True) -> list[Lesson]:
    """Every stored lesson, sorted by identifier; optionally only those no newer lesson supersedes."""
    ids = [r[0] for r in conn.execute(
        "SELECT hash FROM artifacts WHERE origin=? AND kind='config' ORDER BY hash", (ORIGIN,))]
    lessons = [x for x in (get(conn, store, i) for i in ids) if x is not None]
    if not include_superseded:
        replaced = {x.supersedes for x in lessons if x.supersedes}
        lessons = [x for x in lessons if x.id not in replaced]
    return lessons


def superseded_by(conn: sqlite3.Connection, store, lesson_id: str) -> str | None:
    """Identifier of the lesson that supersedes this one, if any (lowest identifier if several)."""
    for x in list_lessons(conn, store):
        if x.supersedes == lesson_id:
            return x.id
    return None
