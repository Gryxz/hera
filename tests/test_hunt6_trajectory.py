"""Bug hunt: hera.trajectory. All data here is invented."""
import base64
import json

import pytest

from hera import dataset as ds
from hera import trajectory as tj
from hera.agent.tools import PRIVATE_PATHS_FINDING
from hera.artifacts.store import LocalArtifactStore
from hera.privacy.labels import LabelStore, content_hash
from hera.types import Label, RepoClass

SECRET = b"orchid-ledger-7731"


def _task(conn, task, repo_class="public", status="submitted"):
    conn.execute("INSERT INTO tasks(id,repo_id,objective,status,created_at,updated_at)"
                 " VALUES(?,?,'invented','new',1,1)", (task, "repo-" + task))
    conn.execute("INSERT INTO repo_policy(repo_id,class,set_at) VALUES(?,?,1)", ("repo-" + task, repo_class))
    conn.execute("INSERT INTO attempts(id,task_id,seq,status) VALUES(?,?,1,?)", (task + "-a1", task, status))


def _turn(conn, attempt, seq, data=b"ok"):
    conn.execute("INSERT INTO turns(attempt_id,seq,request_sha256,reply_json,tool_results_json)"
                 " VALUES(?,?,'sha',?,?)",
                 (attempt, seq, json.dumps({"text": "", "tool_calls": []}),
                  json.dumps([{"data_b64": base64.b64encode(data).decode()}])))


def _receipt(conn, task, rid):
    conn.execute("INSERT OR IGNORE INTO checksets(hash,task_id,runner_cmd,manifest_json,frozen_at)"
                 " VALUES(?,?,'run','{}',1)", ("cs-" + task, task))
    conn.execute("INSERT INTO receipts(id,task_id,candidate_commit,checkset_hash,receipt_json,created_at)"
                 " VALUES(?,?,'c0ffee',?,?,1)", (rid, task, "cs-" + task,
                                                 json.dumps({"evidence": {"mechanism": "bwrap"}})))
    conn.execute("INSERT INTO verdicts(receipt_id,verdict,reasons_json) VALUES(?,'PASS','[]')", (rid,))


def test_sensitive_turns_are_not_exported_as_public(conn, tmp_path):
    """A readable_paths task on a public repo: its turns and results are labelled sensitive."""
    _task(conn, "t1")
    _turn(conn, "t1-a1", 1, SECRET)
    LabelStore(conn).put(Label("t1-a1:1:0:result", RepoClass.SENSITIVE, content_hash(SECRET), (),
                               (PRIVATE_PATHS_FINDING,)))
    _receipt(conn, "t1", "rc1")
    conn.execute("INSERT INTO task_events(task_id,seq,at,kind,detail_json) VALUES('t1',1,1,'verified',?)",
                 (json.dumps({"attempt": 1, "receipt_id": "rc1"}),))
    # export first: `hera dataset export` needs no stored record, only build_trajectory
    res = ds.export_dataset(conn, LocalArtifactStore(tmp_path / "artifacts"), heldout_fraction=0.0)
    tj.record_attempt_trajectory(conn, "t1-a1")
    stored = tj.get_trajectory(conn, "t1-a1")["repo_class"]
    assert (stored, res.counts["exported"]) == ("sensitive", 0)


def test_running_attempt_is_not_recorded(conn):
    _task(conn, "t1", status="running")
    _turn(conn, "t1-a1", 1)
    with pytest.raises(ValueError):                 # "once the attempt is finished"
        tj.record_trajectory(conn, "t1-a1")


def test_receipt_of_another_task_is_not_linked(conn):
    _task(conn, "t1")
    _task(conn, "t2")
    _turn(conn, "t1-a1", 1)
    _receipt(conn, "t2", "rc-other")
    with pytest.raises(ValueError):                 # "the receipt that verified the attempt"
        tj.record_trajectory(conn, "t1-a1", receipt_id="rc-other")
