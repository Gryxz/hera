import ast
import pathlib

import pytest

from hera import lessons
from hera.artifacts.index import get as index_get, label_of
from hera.artifacts.store import LocalArtifactStore
from hera.lessons import LessonError
from hera.types import RepoClass


@pytest.fixture
def store(tmp_path):
    return LocalArtifactStore(tmp_path / "art")


@pytest.fixture
def seeded(conn):
    conn.execute("INSERT INTO receipts(id,task_id,candidate_commit,checkset_hash,receipt_json,created_at,subject_hash)"
                 " VALUES('r-1','t','c0ffee','cs','{}',1.0,NULL)")
    conn.execute("INSERT INTO attempts(id,task_id,seq,status) VALUES('a-1','t',1,'submitted')")
    return conn


def good(**kw):
    d = {"title": "Invented lesson", "what_happened": "Something invented happened.",
         "evidence": ["r-1"], "rule_now": "Do the invented thing.", "test": "Invented test.",
         "created_by": "human:alex"}
    d.update(kw)
    return d


def test_add_and_get(seeded, store):
    lid = lessons.add(seeded, store, good(evidence=["a-1", "r-1"]))
    x = lessons.get(seeded, store, lid)
    assert x.id == lid and x.evidence == ("a-1", "r-1") and x.supersedes is None
    row = index_get(seeded, lid)
    assert row["kind"] == "config" and row["origin"] == "local:lesson"
    assert label_of(seeded, lid) == RepoClass.SENSITIVE


def test_same_content_same_id(seeded, store):
    a = lessons.add(seeded, store, good(evidence=["r-1", "a-1"]))
    b = lessons.add(seeded, store, good(evidence=["a-1", "r-1", "a-1"]))
    assert a == b and len(lessons.list_lessons(seeded, store)) == 1


@pytest.mark.parametrize("bad", [
    {"extra": 1}, {"title": ""}, {"title": "x" * 121}, {"evidence": []}, {"evidence": "r-1"},
    {"created_by": "bob"}, {"created_by": "human:"}, {"rule_now": " "}, {"supersedes": "nothex"},
])
def test_refused(seeded, store, bad):
    with pytest.raises(LessonError):
        lessons.add(seeded, store, good(**bad))
    assert lessons.list_lessons(seeded, store) == []


def test_missing_field_and_no_evidence_key(seeded, store):
    d = good()
    del d["evidence"]
    with pytest.raises(LessonError):
        lessons.add(seeded, store, d)
    with pytest.raises(LessonError):
        lessons.add(seeded, store, "nope")


def test_title_limit_exact(seeded, store):
    lessons.add(seeded, store, good(title="x" * 120))


def test_unknown_evidence_refused(seeded, store):
    with pytest.raises(LessonError, match="not found"):
        lessons.add(seeded, store, good(evidence=["r-1", "r-nope"]))
    assert lessons.list_lessons(seeded, store) == []


def test_list_sorted(seeded, store):
    ids = [lessons.add(seeded, store, good(title=f"Lesson {i}")) for i in range(5)]
    assert [x.id for x in lessons.list_lessons(seeded, store)] == sorted(ids)


def test_other_artifacts_not_listed(seeded, store):
    from hera.artifacts import index
    h = store.put(b"{}")
    index.record(seeded, store, h, kind="config", label=None, origin="local:other")
    assert lessons.list_lessons(seeded, store) == [] and lessons.get(seeded, store, h) is None


def test_supersede(seeded, store):
    old = lessons.add(seeded, store, good())
    new = lessons.add(seeded, store, good(title="Newer", supersedes=old))
    assert lessons.get(seeded, store, old).title == "Invented lesson"      # not edited in place
    assert lessons.superseded_by(seeded, store, old) == new
    assert [x.id for x in lessons.list_lessons(seeded, store, include_superseded=False)] == [new]
    assert len(lessons.list_lessons(seeded, store)) == 2
    assert lessons.add(seeded, store, good(title="Newer", supersedes=old)) == new   # idempotent
    with pytest.raises(LessonError, match="already superseded"):
        lessons.add(seeded, store, good(title="Another", supersedes=old))


def test_supersede_needs_existing_lesson_and_evidence(seeded, store):
    with pytest.raises(LessonError, match="not found"):
        lessons.add(seeded, store, good(supersedes="0" * 64))
    old = lessons.add(seeded, store, good())
    with pytest.raises(LessonError):
        lessons.add(seeded, store, good(title="N", supersedes=old, evidence=[]))


def test_lessons_are_pinned(seeded, store):
    from hera.artifacts import index
    assert index.is_pinned(seeded, lessons.add(seeded, store, good()))


def test_no_authority_modules_import_lessons():
    src = pathlib.Path(lessons.__file__).parent
    files = list((src / "oracle").rglob("*.py")) + list((src / "privacy").rglob("*.py")) \
        + [src / "experiments" / "promotion.py"]
    assert len(files) > 3
    for p in files:
        for node in ast.walk(ast.parse(p.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [(node.module or "")] + [f"{node.module}.{a.name}" for a in node.names]
                if node.level:
                    names = [("." * node.level) + n for n in names]
            else:
                continue
            assert not any(n == "hera.lessons" or n.endswith("lessons") and n.lstrip(".") in ("lessons", "hera.lessons")
                           or n.startswith("hera.lessons.") for n in names), p
