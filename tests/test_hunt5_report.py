"""report.py: an attempt that declared no scope was never scope-checked, so it is not an in-scope one."""
import json

from hera import report


def test_an_attempt_with_no_declared_scope_is_not_counted_as_in_scope(conn):
    # submit with declared_scope=[] -> the orchestrator passes declared_scope=None to verify, and
    # oracle.audit then skips the scope check: the receipt cannot carry an out_of_declared_scope flag.
    conn.execute("INSERT INTO attempts(id,task_id,seq,tier,provider,model_id,candidate,status,final_commit,"
                 "declared_scope_json,started_at,ended_at) VALUES('x-a1','x',1,'cheap','p','m1','x-c1',"
                 "'submitted','abc','[]',1.0,2.0)")
    doc = {"evidence": {"mechanism": "bwrap", "include_hidden": True, "audit": {"block": [], "flags": []}}}
    conn.execute("INSERT INTO receipts(id,task_id,candidate_commit,receipt_json,created_at) "
                 "VALUES('r1','x','abc',?,3.0)", (json.dumps(doc),))
    conn.execute("INSERT INTO verdicts(receipt_id,verdict,reasons_json) VALUES('r1','PASS','[]')")
    conn.execute("INSERT INTO task_events(task_id,seq,at,kind,detail_json) VALUES('x',1,3.0,'verified',?)",
                 (json.dumps({"attempt": 1, "receipt_id": "r1"}),))
    (r,) = report.attempt_records(conn)
    assert r.declared_scope == () and r.verdict == "PASS"
    assert report.summary([r])["attempts_with_out_of_scope_changes"] == report.rate(0, 0)
