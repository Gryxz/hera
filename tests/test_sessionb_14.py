"""A diagnosis call that was billed but rejected (a refusal or a cut-off reply) is charged to the
diagnosis step it belongs to, so the next good diagnosis is not charged its dollars."""
import json

import pytest

from hera import report


def _setup(conn, rows):
    for seq in (1, 2, 3):
        conn.execute("INSERT INTO attempts(id,task_id,seq,tier,provider,model_id,candidate,status,started_at,"
                     "ended_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                     (f"x-a{seq}", "x", seq, "cheap", "p", "m1", f"x-c{seq}", "failed", float(seq * 10),
                      float(seq * 10 + 1)))
    events = [(1.0, "verified", {"attempt": 1}),
              (12.0, "verified", {"attempt": 2}),
              (13.0, "diagnosis", {"skipped": "provider_error", "reason": "provider error"}),
              (15.0, "diagnosis", {"text": "look at x", "attempt": 2})]
    for i, (at, kind, d) in enumerate(events, 1):
        conn.execute("INSERT INTO task_events(task_id,seq,at,kind,detail_json) VALUES('x',?,?,?,?)",
                     (i, at, kind, json.dumps(d)))
    for at, purpose, usd in rows:
        conn.execute("INSERT INTO model_calls(at,task_id,purpose,destination,tier,model_id,input_tokens,"
                     "output_tokens,cache_read_tokens,cache_write_tokens,usd) VALUES(?,'x',?,'p','strong','m1',"
                     "0,0,0,0,?)", (at, purpose, usd))


@pytest.mark.parametrize("first", ["diagnose:rejected:refusal", "diagnose"])
def test_a_rejected_billed_diagnosis_does_not_shift_the_next_ones_cost(conn, first):
    _setup(conn, [(12.5, first, 0.5), (14.5, "diagnose", 0.02)])
    recs = report.attempt_records(conn)
    by = {r.attempt_seq: r for r in recs}
    assert by[1].diagnosis_usd == 0 and by[3].diagnosis_usd == 0
    assert by[2].diagnosis_usd == pytest.approx(0.52)       # both calls followed attempt 2
    assert by[2].diagnosis_calls == 2
    s = report.summary(recs)
    assert s["diagnosis"]["usd"] == pytest.approx(0.52) and s["diagnosis"]["calls"] == 2


def test_a_diagnosis_that_was_never_billed_still_counts_one_call(conn):
    _setup(conn, [(14.5, "diagnose", 0.02)])
    by = {r.attempt_seq: r for r in report.attempt_records(conn)}
    assert (by[2].diagnosis_usd, by[2].diagnosis_calls) == (pytest.approx(0.02), 1)
