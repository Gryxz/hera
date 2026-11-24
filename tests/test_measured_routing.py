"""W5.A2: the measured routing rule table (docs/EXPERIMENTS.md section 10, LONG_HORIZON.md W5 stage A).

(1) the table is a deterministic function of ``report.summary`` rates; (2) nothing changes below 5
observations; (3) a table takes effect only as the output of the incumbent of ``routing:stage-a``,
promoted by a ``human:`` or ``rule:`` actor through ``experiments.promotion``, read through
``experiments.read`` only; (4) the ladder state machine stays pure; (5) with an empty store, or no
promoted routing experiment, a toy-repo run is exactly today's. All data is invented.
"""
from __future__ import annotations

import ast
import dataclasses
import json
from pathlib import Path

import pytest

from hera import report
from hera.agent import orchestrator as orch
from hera.agent import policy as P
from hera.agent.orchestrator import fold, load_events
from hera.artifacts import LocalArtifactStore, index
from hera.config import RecoveryLimits
from hera.decide import rules as R
from hera.experiments import promotion, records
from hera.experiments import store as ledger
from hera.experiments.store import LedgerError
from hera.store import db
from test_decide_wiring import build, snapshot, without
from test_decision_logging import rows
from test_orchestrator import cached_baseline  # noqa: F401  (autouse)

COMMIT = "ab" * 20
TASKS = ["h01", "h02", "h03"]
POLICY_SRC = Path(P.__file__)
RULES_SRC = Path(R.__file__)


# -- invented report data --------------------------------------------------------------------------
def rec(task: str, seq: int, plan: str, verdict: str | None) -> report.AttemptRecord:
    return report.AttemptRecord(
        task_id=task, attempt_seq=seq, attempt_id=f"{task}-{seq}", candidate="c1", tier="default", provider="p",
        model_id="invented-model", status="submitted", turns=1, usd=0.0, diagnosis_usd=0.0, diagnosis_calls=0,
        task_usd=0.0, plan=plan, rung=2 if plan == "retry" else 1, feedback_kind="verdict", diagnosis_seq=None,
        receipt_id="r", verdict=verdict, attribution=None, in_process_only=(), unsandboxed=False,
        declared_scope=(), out_of_scope=0, started_at=0.0, ended_at=0.0)


def summary(ok: int, bad: int) -> dict:
    """A report summary whose retry success rate is ok/(ok+bad)."""
    recs = []
    for i in range(ok + bad):
        recs += [rec(f"t{i:02d}", 1, "fresh", "FAIL"), rec(f"t{i:02d}", 2, "retry", "PASS" if i < ok else "FAIL")]
    s = report.summary(recs)
    assert s["retries"]["success_rate"]["num"] == ok and s["retries"]["success_rate"]["den"] == ok + bad
    return s


TODAY = {f: getattr(P.Rules(), f) for f in P.MEASURED_FIELDS}


# -- (1) deterministic, from report.py rates --------------------------------------------------------
def test_the_table_reads_exactly_the_policy_inputs_it_may_set_with_todays_values():
    assert R.ROUTING_FIELDS == P.MEASURED_FIELDS
    assert R.SMALL_N == report.SMALL_N
    for name, _key, today, *_ in R.ROUTING_ROWS:
        assert today == getattr(P.Rules(), name)
    assert R.routing_table(report.summary([]))["rules"] == TODAY


def test_the_table_is_a_deterministic_function_of_the_report_rates():
    s = summary(1, 6)
    first = R.table_bytes(R.routing_table(s))
    shuffled = json.loads(json.dumps(s, sort_keys=False))
    shuffled = dict(reversed(list(shuffled.items())))
    shuffled["retries"] = dict(reversed(list(shuffled["retries"].items())))
    shuffled["retries"]["success_rate"]["rate"] = 0.99          # the float is never read: only the counts
    for _ in range(3):
        assert R.table_bytes(R.routing_table(s)) == first
    assert R.table_bytes(R.routing_table(shuffled)) == first
    doc = json.loads(first)
    assert doc == {"format": "hera-routing-table/1", "min_n": 5,
                   "evidence": {"retries.success_rate": {"num": 1, "den": 7}},
                   "rules": {"retries_after_diagnosis": 0, "retries_fresh": 0}}
    assert R.parse_routing_table(first) == doc["rules"]


def test_the_table_comes_from_the_report_json_of_a_store():
    conn = db.connect(":memory:")
    doc = json.loads(report.json_bytes(conn))
    assert R.routing_table(doc["summary"]) == R.routing_table(report.summary([]))
    assert R.routing_table(doc["summary"])["rules"] == TODAY


@pytest.mark.parametrize("ok,bad,value", [
    (0, 5, 0), (1, 5, 0), (1, 4, 1), (2, 3, 1), (3, 2, 2), (5, 0, 2), (12, 8, 2), (11, 9, 1), (4, 16, 1), (3, 17, 0)])
def test_the_bands_with_enough_observations(ok, bad, value):
    assert R.routing_table(summary(ok, bad))["rules"] == {"retries_after_diagnosis": value, "retries_fresh": value}


# -- (2) no change below 5 observations ------------------------------------------------------------
@pytest.mark.parametrize("ok,bad", [(a, b) for a in range(5) for b in range(5) if a + b < 5])
def test_no_change_below_five_observations(ok, bad):
    assert R.routing_table(summary(ok, bad))["rules"] == TODAY
    assert P.rules_from_table(R.routing_table(summary(ok, bad))["rules"]) == P.Rules()


def test_a_table_that_changes_a_rule_below_five_observations_is_refused():
    doc = R.routing_table(summary(0, 4))
    doc["rules"] = {"retries_after_diagnosis": 0, "retries_fresh": 0}
    with pytest.raises(ValueError, match="measured rules"):
        R.parse_routing_table(R.table_bytes(doc))


@pytest.mark.parametrize("edit", [
    lambda d: d.update(extra=1),
    lambda d: d.update(format="hera-routing-table/2"),
    lambda d: d.update(min_n=4),
    lambda d: d["evidence"].update({"retries.other": {"num": 0, "den": 0}}),
    lambda d: d["evidence"]["retries.success_rate"].update(num=9),
    lambda d: d["evidence"]["retries.success_rate"].update(extra=1),
    lambda d: d["rules"].update(overfit_retries=0),
    lambda d: d["rules"].update(retries_fresh=2),
    lambda d: d["rules"].update(retries_fresh=True),
])
def test_the_table_reader_is_strict(edit):
    doc = R.routing_table(summary(1, 6))
    edit(doc)
    with pytest.raises(ValueError):
        R.parse_routing_table(R.table_bytes(doc))


@pytest.mark.parametrize("data", [b"not json", b'{"format":1.5}', b"[]", b"x" * 5000,
                                  b'{"format":"a","format":"b","min_n":5,"evidence":{},"rules":{}}', "text"])
def test_the_table_reader_refuses_bytes_that_are_not_a_table(data):
    with pytest.raises(ValueError):
        R.parse_routing_table(data)


# -- (3) only a promoted routing experiment, read through experiments.read ---------------------------
def _art(conn, objects, kind, data):
    h = objects.put(data)
    index.record(conn, objects, h, kind=kind, label="public", origin="local:test")
    return h


def plant_table(conn, data: bytes, *, kind="baseline", verdicts=("PASS", "PASS", "PASS"), promote_by="human:alex",
                override=True, thresholds=None, report_bytes=None):
    """A routing experiment of ``routing:stage-a`` whose ``rules`` output is ``data``, graded on the held-out
    list and (if ``promote_by``) promoted; returns its id. Its ``report`` input is ``report_bytes``, by
    default an invented report that recomputes to ``data`` (W5.A2c), or ``{}`` if ``data`` is no table."""
    if report_bytes is None:
        try:
            ev = json.loads(data)["evidence"]["retries.success_rate"]
            report_bytes = (json.dumps({"summary": summary(ev["num"], ev["den"] - ev["num"])}) + "\n").encode()
        except Exception:
            report_bytes = b"{}\n"
    objects = LocalArtifactStore()
    config = _art(conn, objects, "config", b"invented routing config\n")
    heldout = _art(conn, objects, "dataset", json.dumps({"format": "hera-heldout/1", "tasks": TASKS},
                                                        sort_keys=True, separators=(",", ":")).encode())
    rep = _art(conn, objects, "evaluation", report_bytes)
    e = ledger.create(conn, kind=kind, target=R.ROUTING_TARGET, code_commit=COMMIT, config_hash=config,
                      heldout_hash=heldout, dataset_hash=rep)
    h = _art(conn, objects, "config", data)
    ledger.link(conn, e, "input", "report", rep)
    ledger.link(conn, e, "output", R.ROUTING_LINK, h)
    ledger.append(conn, e, "started")
    ledger.append(conn, e, "finished")
    for n, (task, verdict) in enumerate(zip(TASKS, verdicts)):
        rid = f"r-{e}-{n}"
        conn.execute("INSERT INTO receipts(id,task_id,candidate_commit,checkset_hash,receipt_json,created_at,"
                     "subject_hash) VALUES(?,?,?,?,?,?,?)", (rid, task, "c0ffee", "cs", "{}", float(n), h))
        conn.execute("INSERT INTO verdicts(receipt_id,verdict,reasons_json) VALUES(?,?,?)", (rid, verdict, "[]"))
        records.add_evaluation(conn, e, subject_hash=h, purpose="heldout", task_id=task, receipt_id=rid,
                               objects=objects)
    if promote_by:
        records.add_decision(conn, "promote", experiment_id=e, actor=promote_by, objects=objects, override=override,
                             thresholds=thresholds)
    return e


MEASURED = R.table_bytes(R.routing_table(summary(0, 6)))        # retries rarely pay: no retries
BASELINE = R.table_bytes(R.routing_table(report.summary([])))   # today's values
LOW_BAR = promotion.Thresholds(min_tasks=3, max_p_value=0.5)


def test_an_empty_store_or_an_unpromoted_experiment_has_no_table(hera_home):
    conn = db.connect(":memory:")
    assert R.load_routing_table(conn, LocalArtifactStore()) is None
    plant_table(conn, MEASURED, kind="routing", promote_by=None)
    assert R.load_routing_table(conn, LocalArtifactStore()) is None
    called = []
    assert R.load_routing_table(conn, lambda: called.append(1)) is None and not called   # no incumbent: no store


def test_a_human_promotion_puts_the_table_in_force(hera_home):
    conn = db.connect(":memory:")
    e = plant_table(conn, MEASURED)
    got = R.load_routing_table(conn, LocalArtifactStore())
    assert got == {"experiment_id": e, "table_hash": got["table_hash"],
                   "rules": {"retries_after_diagnosis": 0, "retries_fresh": 0}}
    assert P.rules_from_table(got["rules"]) == dataclasses.replace(P.Rules(), retries_fresh=0,
                                                                   retries_after_diagnosis=0)


def test_a_rule_promotion_over_the_baseline_and_a_human_rollback(hera_home):
    conn = db.connect(":memory:")
    base = plant_table(conn, BASELINE, verdicts=("PASS", "FAIL", "FAIL"))
    assert R.load_routing_table(conn, LocalArtifactStore())["rules"] == TODAY
    cand = plant_table(conn, MEASURED, kind="routing", promote_by="rule:routing-v1", override=False,
                       thresholds=LOW_BAR)
    got = R.load_routing_table(conn, LocalArtifactStore())
    assert got["experiment_id"] == cand and got["rules"] == {"retries_after_diagnosis": 0, "retries_fresh": 0}
    records.add_decision(conn, "rollback", target=R.ROUTING_TARGET, actor="human:alex")
    back = R.load_routing_table(conn, LocalArtifactStore())
    assert back["experiment_id"] == base and back["rules"] == TODAY


@pytest.mark.parametrize("actor", ["model:coder", "worker:pc", "advice:x", "rule:promote-v2", "rule:rollback-v1", "human:"])
def test_no_other_actor_can_promote_a_table(hera_home, actor):
    conn = db.connect(":memory:")
    with pytest.raises(LedgerError):
        plant_table(conn, MEASURED, promote_by=actor, override=False)
    assert R.load_routing_table(conn, LocalArtifactStore()) is None


def test_a_rule_actor_cannot_promote_what_decide_holds(hera_home):
    conn = db.connect(":memory:")
    plant_table(conn, BASELINE, verdicts=("PASS", "FAIL", "FAIL"))
    with pytest.raises(LedgerError, match="refused"):          # default thresholds: 3 tasks are too few
        plant_table(conn, MEASURED, kind="routing", promote_by="rule:routing-v1", override=False)
    assert R.load_routing_table(conn, LocalArtifactStore())["rules"] == TODAY


@pytest.mark.parametrize("data", [b"not a table", R.table_bytes({**json.loads(MEASURED), "rules": {
    "retries_after_diagnosis": 2, "retries_fresh": 2}})])
def test_a_promoted_table_that_cannot_be_read_runs_todays_rules(hera_home, data):
    conn = db.connect(":memory:")
    e = plant_table(conn, data)
    assert R.load_routing_table(conn, LocalArtifactStore()) == {"experiment_id": e, "fallback_reason": "unreadable"}
    assert R.load_routing_table(conn, None) == {"experiment_id": e, "fallback_reason": "unreadable"}


def test_the_table_is_read_through_experiments_read_only():
    tree = ast.parse(RULES_SRC.read_text())
    ledger_imports = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and "experiments" in node.module:
            ledger_imports |= {f"{node.module}.{a.name}" for a in node.names}
        elif isinstance(node, ast.Import):
            assert not any("experiments" in a.name for a in node.names)
    assert ledger_imports == {"experiments.read"}
    calls = {f"{n.func.value.id}.{n.func.attr}" for n in ast.walk(tree) if isinstance(n, ast.Call)
             and isinstance(n.func, ast.Attribute) and isinstance(n.func.value, ast.Name) and n.func.value.id == "read"}
    assert calls == {"read.incumbent", "read.usable", "read.output_hash"}


# -- (4) the ladder state machine is still pure --------------------------------------------------------
def test_policy_imports_and_calls_nothing_with_effects():
    tree = ast.parse(POLICY_SRC.read_text())
    mods = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            mods.add(("." * node.level) + (node.module or ""))
        elif isinstance(node, ast.Import):
            mods |= {a.name for a in node.names}
    assert mods == {"__future__", "dataclasses", "typing", "..config"}
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    assert not names & {"open", "print", "time", "random", "os", "sys", "datetime", "input", "eval", "exec"}


def test_the_table_is_an_input_only_and_the_ladder_stays_deterministic():
    rules = P.rules_from_table({"retries_after_diagnosis": 0, "retries_fresh": 0})
    caps = P.Caps(alt=True, strong=True, local=True)
    limits = RecoveryLimits()
    outcomes = [P.Outcome("FAIL", ("a",)), P.Outcome("FAIL", ("a",)), P.Outcome("FAIL", ("a",)),
                P.Outcome("OVERFIT", ("b",)), P.Outcome("FAIL", ("a",)), P.Outcome("FAIL", ("a",))]

    def walk(r):
        act, st = P.start(caps, limits, r)
        out = [(act, st)]
        for o in outcomes:
            if act.kind == "stop":
                break
            if act.kind == "diagnose":
                act, st = P.after_diagnosis(st, act, "ok")
                out.append((act, st))
            act, st = P.decide(st, o, caps, limits, r)
            out.append((act, st))
        return out
    assert walk(rules) == walk(rules)
    assert walk(rules) == walk(dataclasses.replace(P.Rules(), retries_fresh=0, retries_after_diagnosis=0))
    assert walk(P.rules_from_table(None)) == walk(P.Rules()) == walk(P.rules_from_table({}))
    assert walk(rules) != walk(P.Rules())
    base = dataclasses.replace(P.Rules(), overfit_retries=0)
    assert P.rules_from_table(None, base) is base
    assert P.rules_from_table({"retries_fresh": 2}, base) == dataclasses.replace(base, retries_fresh=2)


@pytest.mark.parametrize("table", [{"max_retries": 1}, {"overfit_retries": 0}, {"retries_fresh": -1},
                                   {"retries_fresh": 1.0}, {"retries_fresh": True}, {"retries_fresh": "1"}, [1]])
def test_rules_from_table_refuses_anything_but_the_measured_fields(table):
    with pytest.raises(ValueError):
        P.rules_from_table(table)


# -- (5) the toy repo: today's behaviour exactly, unless a table is promoted ------------------------------
def _run(tmp_path, name, plant=None, **kw):
    r = build(tmp_path, name)
    try:
        planted = plant(r.conn) if plant else None
        out = r.run(**kw)
        return snapshot(r, out), rows(r.conn), load_events(r.conn, "toy"), r, planted
    finally:
        for llm in r.servers:
            llm.close()


def test_with_no_promoted_routing_experiment_a_run_is_todays_byte_for_byte(tmp_path, hera_home, monkeypatch):
    empty, empty_rows, empty_events, _, _ = _run(tmp_path, "empty")
    unpromoted, un_rows, _, _, _ = _run(tmp_path, "unpromoted",
                                        lambda c: plant_table(c, MEASURED, kind="routing", promote_by=None))
    monkeypatch.setattr(orch._Run, "_settle_rules", lambda self, events: None)     # before W5.A2
    before, before_rows, _, _, _ = _run(tmp_path, "before")
    assert empty == unpromoted == before
    assert empty["out"] == ("FAILED", 5, "FAIL")
    assert without(empty_rows) == without(un_rows) == without(before_rows) and len(empty_rows) > 3
    assert all("routing_table" not in e["detail"] for e in empty_events)


def test_a_promoted_table_changes_the_ladder_and_is_recorded(tmp_path, hera_home):
    today, _, _, _, _ = _run(tmp_path, "today")
    snap, _, events, r, e = _run(tmp_path, "measured", lambda c: plant_table(c, MEASURED))
    assert today["out"] == ("FAILED", 5, "FAIL")
    assert snap["out"] == ("FAILED", 4, "FAIL")                 # no retry after the diagnosis
    routing = next(ev["detail"] for ev in events if ev["kind"] == "routing")
    assert routing["routing_table"]["experiment_id"] == e
    assert routing["routing_table"]["rules"] == {"retries_after_diagnosis": 0, "retries_fresh": 0}
    # the log replays under the recorded rules, also after the incumbent changed (the table is fixed per task)
    plant_table(r.conn, BASELINE)                               # a human promotes today's values now
    run = orch._Run(r.conn, r.spec(), r.providers, r.policy, None)
    run._settle_rules(events)
    assert run.routing_table == routing["routing_table"]
    assert run.spec.rules == P.rules_from_table(routing["routing_table"]["rules"])
    assert fold(events, run.spec.limits, run.spec.rules).stopped is not None


def test_a_promoted_baseline_of_todays_values_changes_no_choice(tmp_path, hera_home):
    today, today_rows, today_events, _, _ = _run(tmp_path, "today")
    snap, snap_rows, events, _, e = _run(tmp_path, "baseline", lambda c: plant_table(c, BASELINE))
    assert snap["out"] == today["out"] and snap["calls"] == today["calls"] and snap["verdicts"] == today["verdicts"]
    strip = [(k, {a: b for a, b in d.items() if a != "routing_table"}) for k, d in snap["events"]]
    assert strip == today["events"]
    assert next(ev["detail"] for ev in events if ev["kind"] == "routing")["routing_table"]["experiment_id"] == e


def test_a_task_started_without_a_table_keeps_todays_rules(tmp_path, hera_home):
    _, _, events, r, _ = _run(tmp_path, "today")
    plant_table(r.conn, MEASURED)
    run = orch._Run(r.conn, r.spec(), r.providers, r.policy, None)
    run._settle_rules(events)
    assert run.routing_table is None and run.spec.rules == P.Rules()


def test_the_bare_arm_reads_no_table(tmp_path, hera_home):
    _, _, events, _, _ = _run(tmp_path, "bare", lambda c: plant_table(c, MEASURED), arm="bare")
    assert all("routing_table" not in ev["detail"] for ev in events)
