"""W1.3 artifact index, schema v8 and the labels mirror (docs/ARTIFACTS.md sections 6, 8, 10). Invented data."""
import sqlite3

import pytest

from hera import paths
from hera.artifacts import ArtifactNotFound, LocalArtifactStore
from hera.artifacts import index
from hera.privacy.labels import LabelStore, derive, label_builtin, label_bytes
from hera.privacy.policy import Policy
from hera.store import db
from hera.types import Label, RepoClass

DATA = b"invented weights bytes: toy-adapter 0\n"
OTHER = b"invented dataset bytes: toy-rows 0\n"
SHARED = b'{"invented": "shared config"}\n'


@pytest.fixture
def store(tmp_path):
    return LocalArtifactStore(tmp_path / "artifacts")


@pytest.fixture
def c(tmp_path):
    conn = db.connect(tmp_path / "state.sqlite")
    yield conn
    conn.close()


def mirror(c, h):
    return LabelStore(c).get("artifact:" + h)


def row(c, h):
    return index.get(c, h)


# -- schema ----------------------------------------------------------------------------------------
def test_fresh_db_is_v8_with_tables_and_triggers(c):
    assert c.execute("PRAGMA user_version").fetchone()[0] == 14 == db.SCHEMA_VERSION
    assert [r[1] for r in c.execute("PRAGMA table_info(artifacts)")] == [
        "hash", "kind", "size", "created", "label", "origin", "scanned_at"]
    assert [r[1] for r in c.execute("PRAGMA table_info(artifact_pins)")] == [
        "hash", "name", "actor", "pinned_at", "note"]
    triggers = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
    assert {"artifacts_identity_immutable", "artifacts_label_only_stricter", "artifacts_label_only_via_record",
            "artifacts_label_raise_consumed", "artifacts_no_delete_pinned", "artifacts_no_replace",
            "artifacts_insert_not_looser",
            "labels_artifact_mirror", "labels_artifact_mirror_update"} <= triggers


def test_v7_db_with_rows_migrates_to_v8_intact(tmp_path):
    p = tmp_path / "v7.sqlite"
    conn = db.connect(p)
    # back to a genuine v7 store: the mirror triggers live on labels, so drop them by name
    conn.executescript("DROP TRIGGER labels_artifact_mirror; DROP TRIGGER labels_artifact_mirror_update; "
                       "DROP TABLE artifact_pins; DROP TABLE artifacts; DROP TABLE artifact_label_raises; "
                       "PRAGMA user_version=7;")
    conn.close()
    raw = sqlite3.connect(p)
    assert not raw.execute("SELECT name FROM sqlite_master WHERE name LIKE '%artifact%' AND name NOT LIKE '%experiment_%'").fetchall()
    raw.execute("INSERT INTO tasks(id,repo_id,objective,status,created_at,updated_at) VALUES('t','r','o','new',1,1)")
    raw.execute("INSERT INTO labels(artefact_id,repo_class,content_hash) VALUES('prompt:x','public','h1')")
    raw.execute("INSERT INTO attempts(id,task_id,seq,status) VALUES('t-a1','t',1,'submitted')")
    raw.execute("INSERT INTO trajectories(attempt_id,task_id,repo_class,steps_json,steps_sha256,created_at)"
                " VALUES('t-a1','t','public','[]','s',1)")
    raw.commit()
    tables = [r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                        "AND name NOT LIKE 'sqlite_%'")]
    before = {t: sorted(tuple(r) for r in raw.execute(f"SELECT * FROM {t}")) for t in tables}
    raw.close()
    conn = db.connect(p)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 14 == db.SCHEMA_VERSION
    assert {t: sorted(tuple(r) for r in conn.execute(f"SELECT * FROM {t}")) for t in tables} == before
    assert conn.execute("SELECT count(*) FROM artifacts").fetchone()[0] == 0
    assert "scanned_at" in [r[1] for r in conn.execute("PRAGMA table_info(artifacts)")]
    conn.close()
    db.connect(p).close()                                     # reopening does nothing further


def test_v6_db_migrates_through_v7_to_v8(tmp_path):
    p = tmp_path / "v6.sqlite"
    conn = db.connect(p)
    conn.executescript("DROP TRIGGER labels_artifact_mirror; DROP TRIGGER labels_artifact_mirror_update; "
                       "DROP TABLE artifact_pins; DROP TABLE artifacts; DROP TABLE artifact_label_raises; "
                       "DROP TABLE teacher_reviews; DROP TABLE trajectories; PRAGMA user_version=6;")
    conn.close()
    conn = db.connect(p)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 14 == db.SCHEMA_VERSION
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"trajectories", "teacher_reviews", "artifacts", "artifact_pins"} <= names
    conn.close()


# -- record ----------------------------------------------------------------------------------------
def test_record_writes_row_and_mirror(c, store):
    h = store.put(DATA)
    r = index.record(c, store, h, kind="weights", label=RepoClass.PROPRIETARY, origin="local:cli")
    assert (r["hash"], r["kind"], r["size"], r["label"], r["origin"], r["scanned_at"]) == (
        h, "weights", len(DATA), "proprietary", "local:cli", None)
    m = mirror(c, h)
    assert (m.repo_class, m.content_hash) == (RepoClass.PROPRIETARY, h)
    assert not c.in_transaction
    assert c.execute("SELECT count(*) FROM artifact_label_raises").fetchone()[0] == 0


def test_unlabelled_is_recorded_most_sensitive(c, store):
    h = store.put(DATA)
    assert index.record(c, store, h, kind="dataset", label=None, origin="local:cli")["label"] == "sensitive"
    assert mirror(c, h).repo_class == RepoClass.SENSITIVE
    assert index.label_of(c, store.put(OTHER)) == RepoClass.SENSITIVE       # unindexed object


def test_record_needs_object_in_store_and_valid_args(c, store):
    with pytest.raises(ArtifactNotFound):
        index.record(c, store, "0" * 64, kind="weights", label=None, origin="local:cli")
    h = store.put(DATA)
    for bad in ("0" * 63, "A" * 64, "../x"):
        with pytest.raises(ValueError):
            index.record(c, store, bad, kind="weights", label=None, origin="local:cli")
    with pytest.raises(ValueError):
        index.record(c, store, h, kind="pictures", label=None, origin="local:cli")
    for origin in ("local:", "remote:x", "", "worker:"):
        with pytest.raises(ValueError):
            index.record(c, store, h, kind="weights", label=None, origin=origin)
    with pytest.raises(ValueError):
        index.record(c, store, h, kind="weights", label="secret", origin="local:cli")
    assert row(c, h) is None and mirror(c, h) is None


def test_schema_refuses_bad_kind_origin_hash(c):
    ok = ("a" * 64, "weights", 1, 1.0, "sensitive", "local:cli")
    sql = "INSERT INTO artifacts(hash,kind,size,created,label,origin) VALUES(?,?,?,?,?,?)"
    for i, bad in ((0, "A" * 64), (0, "a" * 63), (0, "g" * 64), (1, "pictures"), (2, -1),
                   (4, "internal"), (5, "local:"), (5, "remote:x")):
        vals = list(ok)
        vals[i] = bad
        with pytest.raises(sqlite3.IntegrityError):
            c.execute(sql, vals)
    c.execute(sql, ok)


def test_mirror_is_atomic_when_labels_write_fails(c, store, monkeypatch):
    h = store.put(DATA)

    def boom(*a, **k):
        raise RuntimeError("simulated failure between the two writes")
    monkeypatch.setattr(index, "_write_mirror", boom)
    with pytest.raises(RuntimeError):
        index.record(c, store, h, kind="weights", label=RepoClass.PERSONAL, origin="local:cli")
    assert row(c, h) is None and mirror(c, h) is None and not c.in_transaction
    monkeypatch.undo()

    index.record(c, store, h, kind="weights", label=RepoClass.PERSONAL, origin="local:cli")
    monkeypatch.setattr(index, "_write_mirror", boom)
    with pytest.raises(RuntimeError):                          # a label raise is rolled back in both tables
        index.record(c, store, h, kind="weights", label=RepoClass.SENSITIVE, origin="local:cli")
    assert row(c, h)["label"] == "personal" and mirror(c, h).repo_class == RepoClass.PERSONAL
    assert c.execute("SELECT count(*) FROM artifact_label_raises").fetchone()[0] == 0


def test_record_inside_an_open_transaction_uses_a_savepoint(c, store):
    h = store.put(DATA)
    c.execute("BEGIN")
    index.record(c, store, h, kind="config", label=RepoClass.PUBLIC, origin="local:config")
    assert c.in_transaction
    c.execute("ROLLBACK")
    assert row(c, h) is None and mirror(c, h) is None


def test_label_becomes_stricter_via_record_but_never_looser(c, store):
    h = store.put(DATA)
    index.record(c, store, h, kind="weights", label=RepoClass.PUBLIC, origin="local:cli")
    created = row(c, h)["created"]
    for cls in (RepoClass.PERSONAL, RepoClass.PROPRIETARY):
        index.record(c, store, h, kind="weights", label=cls, origin="local:cli")
        assert row(c, h)["label"] == cls.value and mirror(c, h).repo_class == cls
    for weaker in (RepoClass.PUBLIC, RepoClass.PERSONAL, "public"):  # ignored, not an error
        index.record(c, store, h, kind="weights", label=weaker, origin="local:cli")
        assert row(c, h)["label"] == "proprietary" and mirror(c, h).repo_class == RepoClass.PROPRIETARY
    index.record(c, store, h, kind="weights", label=None, origin="local:cli")    # None = sensitive: a raise
    assert row(c, h)["label"] == "sensitive" and mirror(c, h).repo_class == RepoClass.SENSITIVE
    assert row(c, h)["created"] == created


def test_record_keeps_existing_findings_and_derivation(c, store):
    h = store.put(DATA)
    index.record(c, store, h, kind="checkpoint", label=RepoClass.PERSONAL, origin="local:train")
    LabelStore(c).put(Label("artifact:" + h, RepoClass.PERSONAL, h, ("pii:email",), ("artifact:" + "b" * 64,)))
    index.record(c, store, h, kind="checkpoint", label=RepoClass.SENSITIVE, origin="local:train")
    m = mirror(c, h)
    assert (m.repo_class, m.restricted_findings, m.derived_from) == (
        RepoClass.SENSITIVE, ("pii:email",), ("artifact:" + "b" * 64,))


def test_kind_conflict_keeps_first_kind(c, store):
    h = store.put(SHARED)
    first = index.record(c, store, h, kind="weights", label=RepoClass.PUBLIC, origin="local:cli")
    again = index.record(c, store, h, kind="dataset", label=RepoClass.PROPRIETARY, origin="worker:w1")
    assert (again["kind"], again["created"], again["origin"]) == ("weights", first["created"], "local:cli")
    assert again["label"] == "proprietary" and mirror(c, h).repo_class == RepoClass.PROPRIETARY
    assert c.execute("SELECT count(*) FROM artifacts").fetchone()[0] == 1


# -- direct writes are refused -----------------------------------------------------------------------
def test_direct_update_of_artifacts_label_raises(c, store):
    h = store.put(DATA)
    index.record(c, store, h, kind="weights", label=RepoClass.PERSONAL, origin="local:cli")
    for cls in ("sensitive", "public", "proprietary"):          # stricter or looser: only record() may
        with pytest.raises(sqlite3.IntegrityError):
            c.execute("UPDATE artifacts SET label=? WHERE hash=?", (cls, h))
    c.execute("UPDATE artifacts SET label=label WHERE hash=?", (h,))   # a no-op change is harmless
    assert row(c, h)["label"] == "personal"


def test_label_permit_is_one_shot_and_class_exact(c, store):
    h = store.put(DATA)
    index.record(c, store, h, kind="weights", label=RepoClass.PUBLIC, origin="local:cli")
    c.execute("INSERT INTO artifact_label_raises(hash,label) VALUES(?, 'personal')", (h,))
    with pytest.raises(sqlite3.IntegrityError):                  # permit names another class
        c.execute("UPDATE artifacts SET label='sensitive' WHERE hash=?", (h,))
    with pytest.raises(sqlite3.IntegrityError):                  # mirror still says public
        LabelStore(c).put(Label("artifact:" + h, RepoClass.PERSONAL, h))
    c.execute("UPDATE artifacts SET label='personal' WHERE hash=?", (h,))
    assert c.execute("SELECT count(*) FROM artifact_label_raises").fetchone()[0] == 0   # consumed
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("UPDATE artifacts SET label='proprietary' WHERE hash=?", (h,))
    c.execute("INSERT INTO artifact_label_raises(hash,label) VALUES(?, 'public')", (h,))
    with pytest.raises(sqlite3.IntegrityError):                  # a permit never allows a looser class
        c.execute("UPDATE artifacts SET label='public' WHERE hash=?", (h,))


def test_insert_or_replace_of_existing_artifact_row_raises(c, store):
    h = store.put(DATA)
    index.record(c, store, h, kind="weights", label=RepoClass.SENSITIVE, origin="local:cli")
    index.pin(c, h, "keep", actor="human:alex")
    before = tuple(row(c, h))
    sql = "INTO artifacts(hash,kind,size,created,label,origin) VALUES(?,'dataset',?,1.0,?,'local:cli')"
    for verb in ("INSERT OR REPLACE ", "REPLACE ", "INSERT "):
        with pytest.raises(sqlite3.IntegrityError, match="never replaced"):
            c.execute(verb + sql, (h, len(DATA), "sensitive"))
        with pytest.raises(sqlite3.IntegrityError):             # looser: refused by either insert trigger
            c.execute(verb + sql, (h, len(DATA), "public"))
    assert tuple(row(c, h)) == before and mirror(c, h).repo_class == RepoClass.SENSITIVE
    assert [p[0] for p in index.pins(c, h)] == ["keep"]
    with pytest.raises(sqlite3.IntegrityError):                  # so the mirror still refuses a looser row
        LabelStore(c).put(Label("artifact:" + h, RepoClass.PUBLIC, h))


def _orphan_labels_row(c, h, cls):
    """An artifact:<h> labels row with no artifacts row (as after gc deleted the index row)."""
    c.execute("INSERT INTO artifacts(hash,kind,size,created,label,origin) VALUES(?,'weights',1,1.0,?,'local:cli')",
              (h, cls))
    LabelStore(c).put(Label("artifact:" + h, RepoClass(cls), h, ("pii:email",)))
    c.execute("DELETE FROM artifacts WHERE hash=?", (h,))


def test_direct_insert_looser_than_existing_labels_row_raises(c):
    h = "a" * 64
    _orphan_labels_row(c, h, "proprietary")
    sql = "INSERT INTO artifacts(hash,kind,size,created,label,origin) VALUES(?,'weights',1,1.0,?,'local:cli')"
    for looser in ("public", "personal"):
        with pytest.raises(sqlite3.IntegrityError, match="looser"):
            c.execute(sql, (h, looser))
    assert row(c, h) is None
    c.execute(sql, (h, "sensitive"))                              # as strict or stricter is allowed
    assert row(c, h)["label"] == "sensitive"


def test_record_keeps_stricter_class_of_existing_labels_row(c, store):
    h = store.put(DATA)
    _orphan_labels_row(c, h, "proprietary")
    r = index.record(c, store, h, kind="dataset", label=RepoClass.PUBLIC, origin="local:cli")
    assert r["label"] == "proprietary"
    m = mirror(c, h)
    assert (m.repo_class, m.restricted_findings) == (RepoClass.PROPRIETARY, ("pii:email",))
    h2 = store.put(OTHER)                                         # a stricter request still wins
    _orphan_labels_row(c, h2, "personal")
    assert index.record(c, store, h2, kind="dataset", label=RepoClass.SENSITIVE,
                        origin="local:cli")["label"] == "sensitive"


def test_identity_columns_are_immutable(c, store):
    h = store.put(DATA)
    index.record(c, store, h, kind="weights", label=None, origin="local:cli")
    for col, val in (("hash", "b" * 64), ("kind", "dataset"), ("size", 1), ("created", 0.0),
                     ("origin", "worker:w9")):
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            c.execute(f"UPDATE artifacts SET {col}=? WHERE hash=?", (val, h))


def test_mismatched_artifact_labels_rows_are_refused(c, store, tmp_path):
    h = store.put(DATA)
    index.record(c, store, h, kind="weights", label=None, origin="local:cli")
    aid = "artifact:" + h
    before = tuple(c.execute("SELECT * FROM labels WHERE artefact_id=?", (aid,)).fetchone())
    ls = LabelStore(c)
    policy = Policy(repos={"pub": (tmp_path, RepoClass.PUBLIC)})
    label_builtin(ls, artefact_id="prompt:p", data=b"invented prompt")
    attempts = [
        lambda: ls.put(Label(aid, RepoClass.PUBLIC, h, ())),
        lambda: ls.put(Label(aid, None, h, ())),
        lambda: label_bytes(ls, policy, artefact_id=aid, repo_id="pub", data=DATA),
        lambda: derive(ls, artefact_id=aid, inputs=["prompt:p"], data=DATA),
        lambda: label_builtin(ls, artefact_id=aid, data=DATA),
        lambda: c.execute("INSERT OR REPLACE INTO labels(artefact_id,repo_class) VALUES(?, 'personal')", (aid,)),
        lambda: c.execute("UPDATE labels SET repo_class='public' WHERE artefact_id=?", (aid,)),
        lambda: c.execute("UPDATE labels SET repo_class=NULL WHERE artefact_id=?", (aid,)),
        lambda: c.execute("UPDATE labels SET artefact_id=? WHERE artefact_id='prompt:p'", ("artifact:" + "c" * 64,)),
    ]
    for attempt in attempts:
        with pytest.raises(sqlite3.IntegrityError, match="differs from index"):
            attempt()
    assert tuple(c.execute("SELECT * FROM labels WHERE artefact_id=?", (aid,)).fetchone()) == before
    ls.put(Label(aid, RepoClass.SENSITIVE, h, ("secret:key",)))     # a matching class is allowed
    assert mirror(c, h).restricted_findings == ("secret:key",)


def test_artifact_labels_row_without_index_row_is_refused(c):
    for attempt in (
            lambda: LabelStore(c).put(Label("artifact:" + "d" * 64, RepoClass.SENSITIVE, "d" * 64)),
            lambda: c.execute("INSERT INTO labels(artefact_id,repo_class) VALUES(?, 'sensitive')",
                              ("artifact:" + "e" * 64,))):
        with pytest.raises(sqlite3.IntegrityError):
            attempt()
    assert c.execute("SELECT count(*) FROM labels WHERE artefact_id LIKE 'artifact:%'").fetchone()[0] == 0


def test_other_label_ids_are_not_affected(c):
    ls = LabelStore(c)
    for aid in ("slice:" + "a" * 64 + ":0", "dhca-control:1", "prompt:implementer", "Artifact:" + "a" * 64,
                "artifacts:" + "a" * 64):
        ls.put(Label(aid, RepoClass.PUBLIC, "h"))
        c.execute("UPDATE labels SET repo_class='personal' WHERE artefact_id=?", (aid,))
        assert ls.get(aid).repo_class == RepoClass.PERSONAL


# -- pins ------------------------------------------------------------------------------------------
def test_pins(c, store):
    h = store.put(DATA)
    with pytest.raises(ArtifactNotFound):
        index.pin(c, h, "report", actor="rule:report")
    index.record(c, store, h, kind="evaluation", label=None, origin="local:report")
    assert not index.is_pinned(c, h)
    index.pin(c, h, "report", actor="rule:report", note="invented")
    index.pin(c, h, "keep", actor="human:alex")
    assert [p[:2] for p in index.pins(c, h)] == [("keep", "human:alex"), ("report", "rule:report")]
    assert index.is_pinned(c, h)
    with pytest.raises(sqlite3.IntegrityError):                   # (hash, name) is the key
        index.pin(c, h, "keep", actor="human:alex")
    for name, actor in (("", "human:alex"), ("x", "alex"), ("x", "human:"), ("x", "rule:")):
        with pytest.raises(sqlite3.IntegrityError):
            index.pin(c, h, name, actor=actor)
    with pytest.raises(sqlite3.IntegrityError, match="pinned"):
        c.execute("DELETE FROM artifacts WHERE hash=?", (h,))
    assert index.unpin(c, h, "keep") and index.unpin(c, h, "report")
    assert not index.unpin(c, h, "report") and not index.is_pinned(c, h)
    c.execute("DELETE FROM artifacts WHERE hash=?", (h,))          # unpinned: deletable
    assert row(c, h) is None
    with pytest.raises(sqlite3.IntegrityError):                   # foreign key: pin needs an index row
        c.execute("INSERT INTO artifact_pins(hash,name,actor,pinned_at) VALUES(?,?,?,1)",
                  ("f" * 64, "x", "human:alex"))
    assert index.REFERENCING_TABLES and all(isinstance(t, str) and isinstance(c, str) for t, c in index.REFERENCING_TABLES)  # W2.1 registers the ledger columns


# -- layout ----------------------------------------------------------------------------------------
def test_ensure_layout_creates_artifact_dirs(tmp_path, monkeypatch):
    monkeypatch.setenv("HERA_HOME", str(tmp_path / "home"))
    paths.ensure_layout()
    assert paths.artifacts_dir() == tmp_path / "home" / "artifacts"
    assert (paths.artifacts_dir() / "sha256").is_dir() and (paths.artifacts_dir() / "tmp").is_dir()
    s = LocalArtifactStore()
    assert s.root == paths.artifacts_dir()
