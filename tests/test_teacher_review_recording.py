"""The rung-3 diagnosis is stored as a teacher review: data only, never a decision."""
import pytest

from hera import trajectory
from hera.oracle.checkstore import freeze
from hera.store import db
from hera.agent import orchestrator as orch
from hera.agent.orchestrator import load_events
from test_orchestrator import BAD, DIAGNOSIS, GOOD, Rig, cached_baseline, rig, step  # noqa: F401
from toyrepo import CHECK_FILES, CHECKS, REQUIREMENTS


def _run(rig, conn):
    rig.add("default", "openai", BAD + BAD + GOOD)
    strong = rig.add("strong", "openai", [step(DIAGNOSIS)])
    out = rig.run()
    return out, strong


def _actions(conn):
    return [(e["kind"], {k: v for k, v in e["detail"].items() if k not in ("usd", "at")})
            for e in load_events(conn, "toy") if e["kind"] != "review_not_recorded"]


def _verdict(out):
    return (out.status, out.attempts, out.final_commit)


def _model_calls(conn):
    """Model calls made, counted as report.py counts diagnose calls. A request lost after it may have arrived
    leaves a ``<purpose>:transport_error:estimated`` row, which the caps charge (docs/PROVIDERS.md), and the loop
    sends that turn once more (docs/AGENT.md), so the row is a charge, not a call (TEACHER-1)."""
    return conn.execute("SELECT COUNT(*) FROM model_calls WHERE purpose NOT LIKE '%:transport_error:estimated'"
                        ).fetchone()[0]


def test_diagnose_stores_exactly_one_review(rig, conn):
    out, strong = _run(rig, conn)
    assert out.status == "PASSED" and len(strong.requests) == 1
    rows = [dict(r) for r in conn.execute("SELECT * FROM teacher_reviews")]
    assert len(rows) == 1
    r = rows[0]
    assert (r["outcome"], r["text"], r["attempt_id"], r["action"], r["rung"]) == ("ok", DIAGNOSIS, "toy-a2", "diagnose", 3)
    diag = [e for e in load_events(conn, "toy") if e["kind"] == "diagnosis"][0]
    assert r["event_seq"] == diag["seq"]
    call = conn.execute("SELECT id, purpose FROM model_calls WHERE id=?", (r["model_call_id"],)).fetchone()
    assert call["purpose"] == "diagnose"
    assert [x["text"] for x in trajectory.reviews_for(conn, "toy-a2")] == [DIAGNOSIS]
    assert not any(e["kind"] == "review_not_recorded" for e in load_events(conn, "toy"))


def test_a_failing_recorder_changes_nothing_about_the_task(rig, conn, toy, monkeypatch):
    out, _ = _run(rig, conn)
    base_actions, base_verdict = _actions(conn), _verdict(out)
    base_calls = _model_calls(conn)

    def boom(*a, **k):
        raise RuntimeError("disk full")
    monkeypatch.setattr(orch, "record_review", boom)
    conn2 = db.connect(":memory:")
    try:
        cs2 = freeze(conn2, task_id="toy", requirements=REQUIREMENTS, checks=CHECKS, files=dict(CHECK_FILES))
        rig2 = Rig(conn2, toy, cs2)
        out2, _ = _run(rig2, conn2)
        assert _actions(conn2) == base_actions and _verdict(out2) == base_verdict
        assert conn2.execute("SELECT COUNT(*) FROM teacher_reviews").fetchone()[0] == 0
        assert [e["detail"]["error"] for e in load_events(conn2, "toy")
                if e["kind"] == "review_not_recorded"] == ["RuntimeError"]
        assert _model_calls(conn2) == base_calls
    finally:
        conn2.close()
