"""Session B #43: a pass reached with no sandbox, or with no recorded mechanism, is not training data.

All data here is invented.
"""
import json

import pytest

from hera import dataset as ds
from hera.artifacts import manifest
from hera.artifacts.store import LocalArtifactStore

_UNSET = object()


@pytest.fixture
def store(tmp_path):
    return LocalArtifactStore(tmp_path / "artifacts")


def _pass(conn, task, mechanism=_UNSET):
    """An invented public task with one finished attempt and a PASS receipt."""
    conn.execute("INSERT OR IGNORE INTO repo_policy(repo_id,class,set_at) VALUES('repo-pub','public',1)")
    conn.execute("INSERT INTO tasks(id,repo_id,objective,status,created_at,updated_at)"
                 " VALUES(?,'repo-pub','invented objective','new',1,1)", (task,))
    aid = f"{task}-a1"
    conn.execute("INSERT INTO attempts(id,task_id,seq,status,tier,provider,model_id) VALUES(?,?,1,'submitted',"
                 "'default','prov-x','model-x')", (aid, task))
    conn.execute("INSERT INTO turns(attempt_id,seq,request_sha256,reply_json) VALUES(?,1,'s1',?)",
                 (aid, json.dumps({"text": "done", "calls": []})))
    cs, rid = f"cs-{aid}", f"rc-{aid}"
    conn.execute("INSERT INTO checksets(hash,task_id,runner_cmd,manifest_json,frozen_at) VALUES(?,?,'run','{}',1)",
                 (cs, task))
    ev = {"in_process_only": []}
    if mechanism is not _UNSET:
        ev["mechanism"] = mechanism
    conn.execute("INSERT INTO receipts(id,task_id,candidate_commit,checkset_hash,receipt_json,created_at)"
                 " VALUES(?,?,'c0ffee',?,?,1)", (rid, task, cs, json.dumps({"evidence": ev})))
    conn.execute("INSERT INTO verdicts(receipt_id,verdict,reasons_json) VALUES(?,'PASS','[]')", (rid,))
    conn.execute("INSERT INTO task_events(task_id,seq,at,kind,detail_json) VALUES(?,1,1,'verified',?)",
                 (task, json.dumps({"attempt": 1, "receipt_id": rid, "verdict": "PASS"})))


def test_unsandboxed_and_unknown_mechanism_passes_are_skipped(conn):
    _pass(conn, "t-sandboxed", "sandbox-exec")
    _pass(conn, "t-none", "none")
    _pass(conn, "t-missing")
    rows, counts = ds.collect(conn)
    assert [r["task_id"] for r in rows] == ["t-sandboxed"]
    assert counts["exported"] == 1 and counts["skipped"]["unsandboxed"] == 2


def test_in_process_only_opt_in_does_not_let_unsandboxed_through(conn):
    _pass(conn, "t-none", "none")
    rows, counts = ds.collect(conn, include_in_process_only=True)
    assert rows == [] and counts["skipped"]["unsandboxed"] == 1


def test_manifest_records_the_sandbox_filter(conn, store):
    _pass(conn, "t-sandboxed", "sandbox-exec")
    res = ds.export_dataset(conn, store, heldout_fraction=0.0)
    members = {e["path"]: e["sha256"] for e in manifest.load_tree(store, res.dataset_hash)}
    meta = json.loads(store.get(members["manifest.json"]))
    assert meta["filters"]["sandboxed_only"] is True
    assert "unsandboxed" in ds.SKIP_REASONS and res.counts["skipped"]["unsandboxed"] == 0
