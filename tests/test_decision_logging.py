"""DL.2: the orchestrator logs its routing choices (docs/DECISIONS.md section 6, acceptance DL.2).

A toy-repo run writes one ``route.impl`` row, one ``pick.role`` row per resolved role and one ``ladder.step``
row per step event, all rules-taken (propensity 1). Logging never changes a verdict, an event or a status."""
import json
import re
import shutil
import sqlite3
from pathlib import Path

import pytest

from hera import decisions, paths
from hera.agent import orchestrator as orch
from hera.agent.orchestrator import load_events
from scripted_llm import step
# the toy-repo rig and its scripted attempts are the orchestrator tests' own
from test_orchestrator import (BAD, DIAGNOSIS, GOOD, cached_baseline, dispute, hidden_tokens,  # noqa: F401
                               rig)

STEP_KINDS = ("retry", "fresh_candidate", "escalate", "diagnosis", "stopped")


def rows(conn):
    conn.row_factory = sqlite3.Row
    return [dict(r) for r in conn.execute("SELECT * FROM decision_log ORDER BY decision_type, subject")]


def climb(rig):
    rig.add("default", "openai", BAD * 4)
    rig.add("strong", "openai", [step(DIAGNOSIS), *BAD])


def test_a_toy_run_logs_every_routing_decision_with_propensity_one(rig, conn):
    rig.add("default", "openai", GOOD)
    rig.add("strong", "openai", [])
    out = rig.run()
    assert out.status == "PASSED"
    got = rows(conn)
    events = load_events(conn, "toy")
    steps = [e for e in events if e["kind"] in STEP_KINDS]
    assert sorted(r["decision_type"] for r in got) == \
        ["ladder.step"] * len(steps) + ["pick.role"] * 2 + ["route.impl"]
    for r in got:
        assert r["mode"] == "rules" and r["served_by"] == "rules" and r["explored"] == 0
        assert json.loads(r["propensities_json"])[r["chosen"]] == "1/1"
        assert r["task_id"] == "toy" and r["policy_id"].startswith("rules:")
        assert r["chosen"] in json.loads(r["candidates_json"])
    by_subject = {r["subject"]: r for r in got}
    assert by_subject["task:toy"]["chosen"] == "default"
    assert by_subject["task:toy:role:default"]["chosen"] == "default"
    assert by_subject["task:toy:role:strong"]["chosen"] == "strong"
    assert {f"task:toy:event:{e['seq']}" for e in steps} == \
        {r["subject"] for r in got if r["decision_type"] == "ladder.step"}


def test_every_ladder_step_of_a_full_climb_is_logged_once(rig, conn):
    climb(rig)
    out = rig.run()
    assert out.status == "FAILED"
    events = load_events(conn, "toy")
    ladder = {r["subject"]: r["chosen"] for r in rows(conn) if r["decision_type"] == "ladder.step"}
    want = {f"task:toy:event:{e['seq']}": {"fresh_candidate": "fresh", "stopped": "stop", "diagnosis": "diagnose"}
            .get(e["kind"], e["kind"]) for e in events if e["kind"] in STEP_KINDS}
    assert ladder == want
    assert {"retry", "fresh", "diagnose", "escalate", "stop"} == set(ladder.values())
    n = len(rows(conn))
    rig.run()                                        # a resumed, finished task writes nothing more
    assert len(rows(conn)) == n


def build(tmp_path, name, scripts):
    """A fresh store and toy repo with a rig; ``scripts`` is {role: script}."""
    from hera.oracle.checkstore import freeze
    from hera.store import db
    from toyrepo import CHECK_FILES, CHECKS, REQUIREMENTS, make_toy
    import test_orchestrator as T
    sub = tmp_path / name
    sub.mkdir()
    c = db.connect(":memory:")
    cs = freeze(c, task_id="toy", requirements=REQUIREMENTS, checks=CHECKS, files=dict(CHECK_FILES))
    r = T.Rig(c, make_toy(sub), cs)
    for role, script in scripts.items():
        r.add(role, "openai", script)
    return r


def scrub(detail):
    """Commit hashes and ids differ between two real git runs (timestamps); everything else must not."""
    return json.loads(re.sub(r"\b[0-9a-f]{12,64}\b", "<hash>", json.dumps(detail, sort_keys=True)))


def unseq(events):
    """Events minus the sequence numbers they quote: a note event before a step shifts the later ones."""
    return [(k, {a: b for a, b in d.items() if a != "diagnosis_seq"}) for k, d in events]


def snapshot(r, out):
    c = r.conn
    return {"out": (out.status, out.attempts, out.verdict),
            "events": [(e["kind"], scrub(e["detail"])) for e in load_events(c, "toy")],
            "status": c.execute("SELECT status FROM tasks WHERE id='toy'").fetchone()[0],
            "verdicts": [tuple(x) for x in c.execute("SELECT verdict FROM verdicts ORDER BY receipt_id")]}


def run_fresh(tmp_path, name, **scripts):
    shutil.rmtree(paths.work_dir() / "toy", ignore_errors=True)       # every run starts the same task id
    r = build(tmp_path, name, scripts)
    try:
        out = r.run()
        return r, snapshot(r, out), len(rows(r.conn))
    finally:
        for llm in r.servers:
            llm.close()


CLIMB = {"default": BAD * 4, "strong": [step(DIAGNOSIS), *BAD]}


def test_verdict_and_events_are_identical_with_logging_on_or_off(tmp_path, hera_home, monkeypatch):
    _, on, n_on = run_fresh(tmp_path, "on", **CLIMB)
    monkeypatch.setattr(orch._Run, "decision_log", False)
    _, off, n_off = run_fresh(tmp_path, "off", **CLIMB)
    assert n_on > 0 and n_off == 0
    assert on == off and on["out"] == ("FAILED", 5, "FAIL")


def test_a_failure_to_record_never_alters_the_task(tmp_path, hera_home, monkeypatch):
    _, on, _ = run_fresh(tmp_path, "on", **CLIMB)

    def boom(*a, **kw):
        raise RuntimeError("disk on fire")
    monkeypatch.setattr(decisions, "record", boom)
    r, bad, n = run_fresh(tmp_path, "boom", **CLIMB)
    assert n == 0
    noted = [(k, d) for k, d in bad["events"] if k == "decision_not_recorded"]
    assert noted and all(d["error"] == "RuntimeError" and "fire" not in json.dumps(d) for _, d in noted)
    rest = unseq([e for e in bad["events"] if e[0] != "decision_not_recorded"])
    assert rest == unseq(on["events"]) and bad["out"] == on["out"] and bad["status"] == on["status"]
    assert bad["events"][-1][0] == "stopped"           # the task still ends on its stop, and resumes as stopped


def test_a_database_that_rejects_a_row_never_alters_the_task(tmp_path, hera_home, monkeypatch):
    _, on, _ = run_fresh(tmp_path, "on", **CLIMB)
    real = decisions.record

    def second_fails(conn, **kw):
        if kw["decision_type"] == "pick.role" and kw["subject"].endswith(":strong"):
            conn.execute("INSERT INTO decision_log(id) VALUES('x')")       # violates the schema
        return real(conn, **kw)
    monkeypatch.setattr(decisions, "record", second_fails)
    r, bad, n = run_fresh(tmp_path, "half", **CLIMB)
    assert unseq([e for e in bad["events"] if e[0] != "decision_not_recorded"]) == unseq(on["events"])
    assert not [x for x in rows(r.conn) if x["decision_type"] in ("route.impl", "pick.role")]   # all or nothing
    assert any(x["decision_type"] == "ladder.step" for x in rows(r.conn))


def test_a_hidden_check_marker_is_in_no_decision_row(rig, conn):
    marker = "ZQMARKER-7f3a"
    rig.hidden_may_be_echoed = True                    # the scripted model quotes the marker itself
    rig.add("default", "openai", BAD * 2 + dispute("chk-hidden-r1-seven"))
    rig.add("strong", "openai", [step(DIAGNOSIS), *BAD])
    rig.run()
    # a dispute note and a failure text carrying the marker, as in the W3a.2 tests
    conn.execute("INSERT INTO task_events(task_id, seq, at, kind, detail_json) VALUES('toy', 999, 0, 'note', ?)",
                 (json.dumps({"note": marker}),))
    # timestamps are clock values that can contain short tokens like "7.0" by chance; they carry no task text
    dump = json.dumps([{k: v for k, v in r.items() if k not in ("created_at", "at")} for r in rows(conn)])
    assert rows(conn) and marker not in dump
    for token in hidden_tokens(rig.cs) | {marker, "7.0", DIAGNOSIS, "requirement", "R-1"}:
        assert token not in dump, token


def test_the_ladder_policy_stays_pure():
    text = (Path(orch.__file__).parent / "policy.py").read_text()
    assert "decisions" not in text and "decision_log" not in text and "sqlite3" not in text
