import json

import pytest

from hera import lessons
from hera.artifacts import index
from hera.artifacts.store import LocalArtifactStore
from hera.lessons import LessonError


@pytest.fixture
def store(tmp_path):
    return LocalArtifactStore(tmp_path / "art")


@pytest.fixture
def seeded(conn):
    conn.execute("INSERT INTO receipts(id,task_id,candidate_commit,checkset_hash,receipt_json,created_at,subject_hash)"
                 " VALUES('r-1','t','c0ffee','cs','{}',1.0,NULL)")
    return conn


def good(**kw):
    d = {"title": "Invented lesson", "what_happened": "Something invented happened.",
         "evidence": ["r-1"], "rule_now": "Do the invented thing.", "test": "Invented test.",
         "created_by": "human:alex"}
    d.update(kw)
    return d


@pytest.mark.parametrize("field", ["title", "what_happened", "rule_now", "test", "evidence"])
def test_lone_surrogate_is_lesson_error(seeded, store, field):
    # valid JSON input can carry a lone surrogate escape
    bad = json.loads('"x\\ud800"')
    data = good(**{field: [bad] if field == "evidence" else bad})
    with pytest.raises(LessonError):
        lessons.add(seeded, store, data)


def test_add_never_returns_id_that_is_not_a_lesson(seeded, store):
    # the same bytes are already indexed under another origin (e.g. uploaded by a worker)
    data = good()
    blob = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    index.record(seeded, store, store.put(blob), kind="worker-output", label=None, origin="worker:w1")
    try:
        lid = lessons.add(seeded, store, data)
    except LessonError:
        return  # an explicit refusal would be acceptable
    assert lessons.get(seeded, store, lid) is not None
    assert [x.id for x in lessons.list_lessons(seeded, store)] == [lid]
