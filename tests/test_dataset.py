"""W3b.1: export verified trajectories as a dataset. All data here is invented."""
import json

import pytest

from hera import dataset as ds
from hera import trajectory as tj
from hera.artifacts import index, manifest
from hera.artifacts.store import LocalArtifactStore
from hera.types import RepoClass

MARKER = "ZXQ-HIDDEN-MARKER-7731"


@pytest.fixture
def store(tmp_path):
    return LocalArtifactStore(tmp_path / "artifacts")


def _repo(conn, repo, cls):
    if cls is not None:
        conn.execute("INSERT OR IGNORE INTO repo_policy(repo_id,class,set_at) VALUES(?,?,1)", (repo, cls))


def _attempt(conn, task, seq=1, *, repo="repo-pub", cls="public", verdict="PASS", status="submitted",
             in_process=(), marker=MARKER, ev_seq=None):
    """An invented task (if new) with one finished attempt, two turns and, unless censored, a receipt."""
    _repo(conn, repo, cls)
    conn.execute("INSERT OR IGNORE INTO tasks(id,repo_id,objective,status,created_at,updated_at)"
                 " VALUES(?,?,'invented objective','new',1,1)", (task, repo))
    aid = f"{task}-a{seq}"
    conn.execute("INSERT INTO attempts(id,task_id,seq,status,tier,provider,model_id) VALUES(?,?,?,?,?,?,?)",
                 (aid, task, seq, status, "default", "prov-x", "model-x"))
    conn.execute("INSERT INTO turns(attempt_id,seq,request_sha256,reply_json,tool_results_json) VALUES(?,1,'s1',?,?)",
                 (aid, json.dumps({"text": "", "calls": [{"name": "read_file"}]}), json.dumps([{"ok": True}])))
    conn.execute("INSERT INTO turns(attempt_id,seq,request_sha256,reply_json) VALUES(?,2,'s2',?)",
                 (aid, json.dumps({"text": f"done {task} {seq}", "calls": []})))
    if status == "budget_censored" or verdict is None:
        return aid
    cs = f"cs-{aid}"
    rid = f"rc-{aid}"
    conn.execute("INSERT INTO checksets(hash,task_id,runner_cmd,manifest_json,frozen_at) VALUES(?,?,'run',?,1)",
                 (cs, task, json.dumps({"hidden": marker})))
    conn.execute("INSERT INTO checks(id,checkset_hash,requirement_id,kind,visibility,sha256,health_evidence_json)"
                 " VALUES(?,?,'r1','test','hidden','abc',?)", (f"c-{aid}", cs, marker))
    conn.execute("INSERT INTO receipts(id,task_id,candidate_commit,checkset_hash,receipt_json,created_at)"
                 " VALUES(?,?,'c0ffee',?,?,1)",
                 (rid, task, cs, json.dumps({"evidence": {"note": marker, "in_process_only": list(in_process),
                                         "mechanism": "sandbox-exec"}})))
    conn.execute("INSERT INTO verdicts(receipt_id,verdict,reasons_json) VALUES(?,?,?)",
                 (rid, verdict, json.dumps([marker])))
    nxt = conn.execute("SELECT COALESCE(MAX(seq),0)+1 FROM task_events WHERE task_id=?", (task,)).fetchone()[0]
    conn.execute("INSERT INTO task_events(task_id,seq,at,kind,detail_json) VALUES(?,?,1,'verified',?)",
                 (task, ev_seq or nxt, json.dumps({"attempt": seq, "receipt_id": rid, "verdict": verdict,
                                                   "note": marker})))
    return aid


def _lines(store, h):
    return [json.loads(x) for x in store.get(h).decode("ascii").splitlines()]


def _members(store, res):
    return {e["path"]: e["sha256"] for e in manifest.load_tree(store, res.dataset_hash)}


def _mixed(conn):
    _attempt(conn, "t-pass")
    _attempt(conn, "t-pass", 2)
    _attempt(conn, "t-fail", verdict="FAIL")
    _attempt(conn, "t-unverified", verdict=None)
    _attempt(conn, "t-censored", status="budget_censored")
    _attempt(conn, "t-inproc", in_process=("R-1",))


# 1 ----------------------------------------------------------------------------------------------
def test_only_pass_is_exported_and_skips_are_counted(conn, store):
    _mixed(conn)
    res = ds.export_dataset(conn, store, heldout_fraction=0.0)
    rows = _lines(store, res.train_hash)
    assert [(r["task_id"], r["attempt_seq"]) for r in rows] == [("t-pass", 1), ("t-pass", 2)]
    assert all(r["verdict"] == "PASS" for r in rows)
    c = res.counts
    assert c["attempts_seen"] == 6 and c["exported"] == 2 and c["train"] == 2 and c["heldout"] == 0
    assert c["skipped"] == {"budget_censored": 1, "fail": 1, "unverified": 1, "in_process_only": 1,
                            "unsandboxed": 0, "unlabelled": 0, "class_not_allowed": 0}
    meta = json.loads(store.get(_members(store, res)["manifest.json"]))
    assert meta["counts"] == c and meta["filters"]["include_in_process_only"] is False


def test_in_process_only_passes_can_be_included_on_request(conn, store):
    _mixed(conn)
    res = ds.export_dataset(conn, store, heldout_fraction=0.0, include_in_process_only=True)
    assert {r["task_id"] for r in _lines(store, res.train_hash)} == {"t-pass", "t-inproc"}
    assert res.counts["skipped"]["in_process_only"] == 0 and res.counts["skipped"]["budget_censored"] == 1
    other = ds.export_dataset(conn, store, heldout_fraction=0.0)
    assert other.dataset_hash != res.dataset_hash                 # the setting is part of the dataset


def test_running_attempts_are_not_seen(conn, store):
    _attempt(conn, "t1")
    _attempt(conn, "t2", verdict=None, status="running")
    res = ds.export_dataset(conn, store, heldout_fraction=0.0)
    assert res.counts["attempts_seen"] == 1 and res.counts["exported"] == 1


# 2 ----------------------------------------------------------------------------------------------
def _classes(conn):
    _attempt(conn, "p1", repo="repo-pub", cls="public")
    _attempt(conn, "m1", repo="repo-me", cls="personal")
    _attempt(conn, "q1", repo="repo-prop", cls="proprietary")
    _attempt(conn, "s1", repo="repo-sens", cls="sensitive")
    _attempt(conn, "u1", repo="repo-none", cls=None)              # no policy row: unlabelled
    _attempt(conn, "x1", repo="repo-odd", cls="internal")        # not a known class: unlabelled


def test_default_exports_public_only_and_labels_public(conn, store):
    _classes(conn)
    res = ds.export_dataset(conn, store, heldout_fraction=0.0)
    assert [r["task_id"] for r in _lines(store, res.train_hash)] == ["p1"]
    assert res.label is RepoClass.PUBLIC
    assert res.counts["skipped"]["class_not_allowed"] == 3 and res.counts["skipped"]["unlabelled"] == 2
    assert index.label_of(conn, res.dataset_hash) is RepoClass.PUBLIC


def test_label_is_the_strictest_class_included(conn, store):
    _classes(conn)
    res = ds.export_dataset(conn, store, heldout_fraction=0.0, allow_classes=("public", "personal"))
    assert {r["task_id"] for r in _lines(store, res.train_hash)} == {"p1", "m1"}
    assert res.label is RepoClass.PERSONAL
    for h in (res.dataset_hash, res.train_hash, res.heldout_hash, res.heldout_file_hash, res.manifest_hash):
        row = index.get(conn, h)
        assert row["kind"] == "dataset" and row["label"] == "personal" and row["origin"] == "local:dataset"
        assert conn.execute("SELECT repo_class FROM labels WHERE artefact_id=?",
                            (index.label_id(h),)).fetchone()[0] == "personal"
    sens = ds.export_dataset(conn, store, heldout_fraction=0.0, allow_classes=[RepoClass.SENSITIVE])
    assert [r["task_id"] for r in _lines(store, sens.train_hash)] == ["s1"] and sens.label is RepoClass.SENSITIVE


def test_sensitive_trajectory_is_never_exported_without_the_grant(conn, store):
    _classes(conn)
    for allow in (("public",), ("public", "personal", "proprietary")):
        res = ds.export_dataset(conn, store, heldout_fraction=0.0, allow_classes=allow)
        blob = store.get(res.train_hash) + store.get(res.heldout_file_hash)
        assert b'"s1"' not in blob and b'"u1"' not in blob and b'"x1"' not in blob


def test_unlabelled_is_never_exported_even_with_every_class_allowed(conn, store):
    _classes(conn)
    res = ds.export_dataset(conn, store, heldout_fraction=0.0, allow_classes=[c.value for c in RepoClass])
    assert {r["task_id"] for r in _lines(store, res.train_hash)} == {"p1", "m1", "q1", "s1"}
    assert res.counts["skipped"]["unlabelled"] == 2 and res.label is RepoClass.SENSITIVE


def test_recorded_trajectory_class_is_used_when_stricter(conn, store):
    _attempt(conn, "p1")
    conn.execute("INSERT INTO trajectories(attempt_id,task_id,receipt_id,repo_class,steps_json,steps_sha256,"
                 "created_at) VALUES('p1-a1','p1',NULL,'proprietary','[]','x',1)")
    res = ds.export_dataset(conn, store, heldout_fraction=0.0)
    assert res.counts["exported"] == 0 and res.counts["skipped"]["class_not_allowed"] == 1


def test_empty_dataset_takes_the_strictest_allowed_class(conn, store):
    res = ds.export_dataset(conn, store, allow_classes=("public", "proprietary"))
    assert res.counts["exported"] == 0 and res.label is RepoClass.PROPRIETARY


def test_bad_arguments_are_refused(conn, store):
    for kw in ({"allow_classes": ()}, {"allow_classes": ("internal",)}, {"heldout_fraction": 1.5},
               {"heldout_fraction": -0.1}, {"heldout_fraction": True}, {"heldout_fraction": "0.2"},
               {"salt": ""}, {"code_commit": ""}):
        with pytest.raises(ValueError):
            ds.export_dataset(conn, store, **kw)
    assert conn.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0] == 0


# 3 ----------------------------------------------------------------------------------------------
def test_split_is_by_task_with_many_tasks(conn, store):
    tasks = [f"task-{i:03d}" for i in range(200)]
    for t in tasks:
        for seq in (1, 2, 3):
            _attempt(conn, t, seq)
    res = ds.export_dataset(conn, store, heldout_fraction=0.3)
    train, held = _lines(store, res.train_hash), _lines(store, res.heldout_file_hash)
    tr, he = {r["task_id"] for r in train}, {r["task_id"] for r in held}
    assert tr.isdisjoint(he) and tr | he == set(tasks)
    assert set(res.train_tasks) == tr and set(res.heldout_tasks) == he
    for side in (train, held):                                     # every attempt of a task on its side
        per = {}
        for r in side:
            per.setdefault(r["task_id"], []).append(r["attempt_seq"])
        assert all(v == [1, 2, 3] for v in per.values())
    assert 40 <= len(he) <= 80                                     # about 30% of 200
    assert all(ds.is_heldout(t, 0.3) == (t in he) for t in tasks)  # decided by the hash alone
    listed = json.loads(store.get(res.heldout_hash))
    assert listed == {"format": "hera-heldout/1", "tasks": sorted(he)}
    assert res.counts["train_tasks"] == len(tr) and res.counts["heldout_tasks"] == len(he)


def test_split_fraction_and_salt(conn, store):
    tasks = [f"task-{i}" for i in range(300)]
    assert not any(ds.is_heldout(t, 0.0) for t in tasks) and all(ds.is_heldout(t, 1.0) for t in tasks)
    small = {t for t in tasks if ds.is_heldout(t, 0.1)}
    big = {t for t in tasks if ds.is_heldout(t, 0.5)}
    assert small < big                                             # growing the fraction only adds tasks
    salted = {t for t in tasks if ds.is_heldout(t, 0.5, salt="other-salt")}
    assert salted != big
    assert ds.split_point("task-1") == ds.split_point("task-1") and 0 <= ds.split_point("task-1") < 1


# 4 ----------------------------------------------------------------------------------------------
def test_same_store_and_arguments_give_the_same_identifier(conn, store, tmp_path):
    for i in range(30):
        _attempt(conn, f"t{i:02d}")
        _attempt(conn, f"t{i:02d}", 2)
    a = ds.export_dataset(conn, store, code_commit="abc123")
    b = ds.export_dataset(conn, store, code_commit="abc123")
    assert a == b
    other_store = LocalArtifactStore(tmp_path / "other")
    assert ds.export_dataset(conn, other_store, code_commit="abc123").dataset_hash == a.dataset_hash
    assert ds.export_dataset(conn, store, code_commit="def456").dataset_hash != a.dataset_hash
    assert ds.export_dataset(conn, store, heldout_fraction=0.5).dataset_hash != a.dataset_hash
    raw = store.get(a.train_hash)
    for line in raw.decode("ascii").splitlines():                  # canonical: sorted keys, no spaces
        assert line == json.dumps(json.loads(line), sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    keys = [(r["task_id"], r["attempt_seq"], r["attempt_id"]) for r in _lines(store, a.train_hash)]
    assert keys == sorted(keys)


def test_insertion_order_does_not_change_the_identifier(conn, store, tmp_path):
    from hera.store import db
    other = db.connect(":memory:")
    try:
        for c, order in ((conn, range(12)), (other, reversed(range(12)))):
            for i in order:
                _attempt(c, f"t{i:02d}", ev_seq=1)
        a = ds.export_dataset(conn, store, heldout_fraction=0.4)
        b = ds.export_dataset(other, LocalArtifactStore(tmp_path / "b"), heldout_fraction=0.4)
        assert a.dataset_hash == b.dataset_hash and a.heldout_hash == b.heldout_hash
    finally:
        other.close()


# 5 ----------------------------------------------------------------------------------------------
def test_output_is_a_dataset_tree_with_manifest(conn, store, tmp_path):
    for i in range(20):
        _attempt(conn, f"t{i:02d}")
    _attempt(conn, "t-censored", status="budget_censored")
    res = ds.export_dataset(conn, store, heldout_fraction=0.5, code_commit="0123abcd")
    members = _members(store, res)
    assert set(members) == {"train.jsonl", "heldout.jsonl", "heldout_tasks.json", "manifest.json"}
    assert members["train.jsonl"] == res.train_hash and members["heldout.jsonl"] == res.heldout_file_hash
    assert members["heldout_tasks.json"] == res.heldout_hash and members["manifest.json"] == res.manifest_hash
    assert store.verify(res.dataset_hash, deep=True) is True
    meta = json.loads(store.get(res.manifest_hash))
    assert meta["format"] == "hera-dataset/1" and meta["code_commit"] == "0123abcd"
    assert meta["label"] == "public" and meta["heldout_hash"] == res.heldout_hash
    assert meta["filters"] == {"outcome": "pass", "allow_classes": ["public"], "include_in_process_only": False,
                               "sandboxed_only": True, "heldout_fraction": 0.5, "salt": ds.SPLIT_SALT, "split": "by-task-sha256"}
    assert meta["counts"]["skipped"]["budget_censored"] == 1
    assert meta["counts"]["train"] + meta["counts"]["heldout"] == 20
    for h in (res.dataset_hash, res.heldout_hash, res.heldout_file_hash):
        assert index.get(conn, h)["kind"] == "dataset"
    dest = tmp_path / "out"                                        # same identifier as put_tree of the files
    store.materialize(res.dataset_hash, dest)
    assert store.put_tree(dest) == res.dataset_hash
    assert ds.export_dataset(conn, store, heldout_fraction=0.5).dataset_hash != res.dataset_hash
    assert json.loads(store.get(ds.export_dataset(conn, store).manifest_hash))["code_commit"] is None


def test_rows_carry_only_whitelisted_fields(conn, store):
    _attempt(conn, "t1")
    row = _lines(store, ds.export_dataset(conn, store, heldout_fraction=0.0).train_hash)[0]
    assert set(row) == set(ds.ROW_FIELDS) | {"repo_class"}
    assert row["steps"] == tj.build_trajectory(conn, "t1-a1")["steps"]
    assert (row["tier"], row["provider"], row["model_id"], row["repo_class"]) == \
        ("default", "prov-x", "model-x", "public")


def test_export_inside_an_open_transaction_uses_a_savepoint(conn, store):
    _attempt(conn, "t1")
    conn.execute("BEGIN")
    res = ds.export_dataset(conn, store)
    assert conn.in_transaction
    conn.execute("COMMIT")
    assert index.get(conn, res.dataset_hash) is not None


# 6 ----------------------------------------------------------------------------------------------
def test_no_hidden_check_content_in_the_dataset(conn, store):
    for i in range(10):
        _attempt(conn, f"t{i}")
    _attempt(conn, "t-inproc", in_process=("R-9",))
    assert MARKER in conn.execute("SELECT receipt_json FROM receipts LIMIT 1").fetchone()[0]
    for kw in ({}, {"include_in_process_only": True}, {"heldout_fraction": 0.5}):
        res = ds.export_dataset(conn, store, **kw)
        for h in _members(store, res).values():
            assert MARKER.encode() not in store.get(h)
        assert MARKER.encode() not in store.get(res.dataset_hash)
