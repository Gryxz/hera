"""DEC.1b: every decision point of the orchestrator goes through ``decide.resolve`` (docs/DECISIONS.md sections
4 to 7, acceptance DEC.1b).

A toy-repo run is byte-identical to the unwired one; every row carries its policy id and mode; a planted shadow
backend is called with the logged context, its advice logged and never acted on; the ``resolve`` call sites are
exactly the three decision points of section 6, none on privacy, a verdict, a promotion or a rollback. All data is
invented; no real provider or model is called."""
import ast
import hashlib
import json
import shutil
import sqlite3
from fractions import Fraction
from pathlib import Path

import pytest

from hera import decisions, paths
from hera.agent import orchestrator as orch
from hera.agent.orchestrator import load_events
from hera.artifacts import LocalArtifactStore, index
from hera.decide import core
from hera.experiments import records
from hera.experiments import store as ledger
from hera.interfaces import Advice
from scripted_llm import step
from test_decide_core import KEY, Ledger, pol
from test_decision_logging import CLIMB, rows, scrub
# the toy-repo rig and its scripted attempts are the orchestrator tests' own
from test_orchestrator import BAD, DIAGNOSIS, GOOD, cached_baseline  # noqa: F401

ORCH = Path(orch.__file__)
TYPES = ("route.impl", "pick.role", "ladder.step")
COMMIT = "cd" * 20


# -- rig -------------------------------------------------------------------------------------------
def build(tmp_path, name):
    """A fresh store and toy repo; providers give route.impl two candidates (default, local) and
    pick.role of ``strong`` two (strong, zstrong), so a planted backend can disagree with the rules."""
    from hera.oracle.checkstore import freeze
    from hera.store import db
    from toyrepo import CHECK_FILES, CHECKS, REQUIREMENTS, make_toy
    import test_orchestrator as T
    shutil.rmtree(paths.work_dir() / "toy", ignore_errors=True)       # every run starts the same task id
    sub = tmp_path / name
    sub.mkdir()
    c = db.connect(":memory:")
    cs = freeze(c, task_id="toy", requirements=REQUIREMENTS, checks=CHECKS, files=dict(CHECK_FILES))
    r = T.Rig(c, make_toy(sub), cs)
    r.add("default", "openai", CLIMB["default"])
    r.add("strong", "openai", CLIMB["strong"])
    r.add("zstrong", "openai", [], tier="strong")
    r.add("local", "openai", [], local=True)
    return r


def snapshot(r, out):
    c = r.conn
    return {"out": (out.status, out.attempts, out.verdict),
            "events": [(e["kind"], scrub(e["detail"])) for e in load_events(c, "toy")],
            "status": c.execute("SELECT status FROM tasks WHERE id='toy'").fetchone()[0],
            "verdicts": [tuple(x) for x in c.execute("SELECT v.verdict FROM verdicts v JOIN receipts r ON "
                                                     "r.id = v.receipt_id WHERE r.task_id = 'toy' ORDER BY r.id")],
            "calls": [len(llm.requests) for llm in r.servers]}


def run(tmp_path, name, plant=None):
    r = build(tmp_path, name)
    try:
        planted = plant(r.conn) if plant else {}
        out = r.run()
        return snapshot(r, out), rows(r.conn), planted
    finally:
        for llm in r.servers:
            llm.close()


def plant_policy(conn, doc: dict, decision_type: str) -> str:
    """Create, grade and promote (human:alex) an experiment whose ``policy.json`` is ``doc``, in the store
    the orchestrator reads (``HERA_HOME/artifacts``)."""
    objects = LocalArtifactStore()

    def art(kind, data):
        h = objects.put(data)
        index.record(conn, objects, h, kind=kind, label="public", origin="local:test")
        return h
    tasks = ["h01", "h02", "h03"]
    config = art("config", b"invented wiring config\n")
    heldout = art("dataset", json.dumps({"format": "hera-heldout/1", "tasks": tasks}, sort_keys=True,
                                        separators=(",", ":")).encode())
    e = ledger.create(conn, kind="baseline", target=core.policy_target(decision_type), code_commit=COMMIT,
                      config_hash=config, heldout_hash=heldout)
    h = art("config", json.dumps(doc, sort_keys=True).encode())
    ledger.link(conn, e, "output", "policy.json", h)
    ledger.append(conn, e, "started")
    ledger.append(conn, e, "finished")
    for n, task in enumerate(tasks):
        rid = f"r-{decision_type}-{n}"
        conn.execute("INSERT INTO receipts(id,task_id,candidate_commit,checkset_hash,receipt_json,created_at,"
                     "subject_hash) VALUES(?,?,?,?,?,?,?)", (rid, task, "c0ffee", "cs", "{}", float(n), h))
        conn.execute("INSERT INTO verdicts(receipt_id,verdict,reasons_json) VALUES(?,?,?)", (rid, "PASS", "[]"))
        records.add_evaluation(conn, e, subject_hash=h, purpose="heldout", task_id=task, receipt_id=rid,
                               objects=objects)
    records.add_decision(conn, "promote", experiment_id=e, actor="human:alex", objects=objects, override=True)
    return e


def planting(mode, **kw):
    def plant(conn):
        return {t: plant_policy(conn, pol(mode, decision_type=t, backend="contrarian", **kw), t) for t in TYPES}
    return plant


class Contrarian:
    """A planted backend: probability 1 on the option the rules ranked last; counts calls, keeps each state."""
    name = "contrarian"

    def __init__(self, scores=None):
        self.calls, self.seen, self.scores = [], [], scores

    def advise(self, state, question, options):
        self.calls.append((question.decision_type, tuple(options)))
        self.seen.append(state)
        raw = self.scores if self.scores is not None else {o: -1000 * i for i, o in enumerate(options)}
        return Advice(probs={options[-1]: Fraction(1)}, abstain=False, scores_raw=raw, backend=self.name,
                      model_ref="invented-model", cost={"tokens_in": 12})


@pytest.fixture
def contrarian(monkeypatch):
    backend = Contrarian()
    monkeypatch.setattr(orch._Run, "decide_backends", {backend.name: backend})
    monkeypatch.setattr(orch._Run, "decide_budget", 10_000)
    return backend


def without(rs, *cols):
    return [{k: v for k, v in r.items() if k not in ("created_at", *cols)} for r in rs]


# -- (1) byte-identical to before the wiring ---------------------------------------------------------
def test_a_rules_run_is_byte_identical_to_the_unwired_one(tmp_path, hera_home, monkeypatch):
    wired, wired_rows, _ = run(tmp_path, "wired")
    # before the wiring, a decision point logged the rules' row as built: no resolve, no policy read
    monkeypatch.setattr(orch._Run, "_advised", lambda self, row, now, role=None: row)
    before, before_rows, _ = run(tmp_path, "before")
    monkeypatch.setattr(orch._Run, "decision_log", False)
    unlogged, none, _ = run(tmp_path, "unlogged")
    assert wired == before == unlogged and not none
    assert wired["out"] == ("FAILED", 5, "FAIL")
    assert without(wired_rows) == without(before_rows) and len(wired_rows) > 3
    for r in wired_rows:
        assert (r["mode"], r["served_by"], r["fallback_reason"]) == ("rules", "rules", None)
        assert r["advice_json"] is None and r["shadow_json"] == "[]"


# -- (2) every row carries the policy id and the mode -------------------------------------------------
def test_every_row_carries_the_policy_id_and_mode(tmp_path, hera_home, contrarian):
    _, plain, _ = run(tmp_path, "rules")
    assert {r["decision_type"] for r in plain} == set(TYPES)
    for r in plain:
        assert r["policy_id"] == f"rules:{r['decision_type']}/1" and r["mode"] == "rules"
        assert (r["question_id"], r["question_version"]) == (r["decision_type"], 1)
    _, shadowed, ids = run(tmp_path, "shadow", planting("shadow"))
    for r in shadowed:
        assert (r["policy_id"], r["mode"]) == (ids[r["decision_type"]], "shadow")


# -- (3) a planted shadow backend is logged, never acted on -------------------------------------------
def test_a_shadow_backend_is_called_logged_and_never_acted_on(tmp_path, hera_home, contrarian):
    _, plain, _ = run(tmp_path, "rules")
    assert contrarian.calls == []                                  # rules mode: no other backend is called
    snap, shadowed, _ = run(tmp_path, "shadow", planting("shadow"))
    base, _, _ = run(tmp_path, "base")
    assert snap == base                                            # choices, verdict, events, provider calls
    assert len(contrarian.calls) == len(shadowed) == len(plain)
    disagreed = 0
    for r in shadowed:
        cands = json.loads(r["candidates_json"])
        assert r["chosen"] == cands[0] and r["served_by"] == "rules"
        assert json.loads(r["propensities_json"])[cands[0]] == "1/1"
        assert r["advice_json"] is None and r["fallback_reason"] is None
        [entry] = json.loads(r["shadow_json"])
        assert entry["backend"] == "contrarian" and entry["choice"] == cands[-1] and entry["fallback_reason"] is None
        assert entry["advice"]["probs"] == {cands[-1]: "1/1"} and entry["advice"]["model_ref"] == "invented-model"
        disagreed += entry["choice"] != r["chosen"]
    assert disagreed >= 2                                          # route.impl (local) and pick.role (zstrong)
    # the backend sees the logged context, nothing more (section 5)
    seen = sorted(decisions.canonical(state) for state in contrarian.seen)
    assert seen == sorted(r["context_json"] for r in shadowed)
    assert sorted(hashlib.sha256(s.encode()).hexdigest() for s in seen) == sorted(r["state_hash"] for r in shadowed)
    assert without(shadowed, "policy_id", "mode", "shadow_json") == without(plain, "policy_id", "mode",
                                                                              "shadow_json")
    routing = [d for k, d in snap["events"] if k == "routing"][0]
    assert routing["impl"] == "default"


def test_without_a_budget_or_a_registered_backend_the_shadow_backend_is_not_called(tmp_path, hera_home,
                                                                                    monkeypatch):
    spy = Contrarian()
    monkeypatch.setattr(orch._Run, "decide_backends", {spy.name: spy})        # budget stays 0
    _, got, _ = run(tmp_path, "nobudget", planting("shadow"))
    assert spy.calls == [] and got
    assert {json.loads(r["shadow_json"])[0]["fallback_reason"] for r in got} == {"budget"}
    monkeypatch.setattr(orch._Run, "decide_backends", {})
    monkeypatch.setattr(orch._Run, "decide_budget", 10_000)
    _, got, _ = run(tmp_path, "nobackend", planting("shadow"))
    assert {json.loads(r["shadow_json"])[0]["fallback_reason"] for r in got} == {"error"}


def test_shadow_advice_the_log_cannot_hold_still_writes_the_row(tmp_path, hera_home, monkeypatch):
    bad = Contrarian(scores={"default": float("nan")})
    monkeypatch.setattr(orch._Run, "decide_backends", {bad.name: bad})
    monkeypatch.setattr(orch._Run, "decide_budget", 10_000)
    snap, got, _ = run(tmp_path, "nan", planting("shadow"))
    base, plain, _ = run(tmp_path, "base")
    assert snap == base and len(got) == len(plain)
    assert "decision_not_recorded" not in [k for k, _ in snap["events"]]
    for r in got:
        [entry] = json.loads(r["shadow_json"])
        assert entry["advice"] == {"unloggable": True} and "nan" not in r["shadow_json"].lower()


# -- (5) acting modes are never acted on here --------------------------------------------------------
@pytest.mark.parametrize("mode", ["canary", "promoted"])
def test_an_acting_policy_runs_on_the_rules_with_policy_unreadable(tmp_path, hera_home, contrarian, mode):
    snap, got, _ = run(tmp_path, mode, planting(mode, c="1/1", h="0/1"))
    base, plain, _ = run(tmp_path, "base")
    assert snap == base and contrarian.calls == []
    for r in got:
        assert (r["mode"], r["served_by"], r["fallback_reason"]) == ("rules", "rules", "policy_unreadable")
        assert r["policy_id"] == f"rules:{r['decision_type']}/1"
    assert without(got, "fallback_reason") == without(plain, "fallback_reason")


def test_an_acting_mode_needs_the_role_it_was_loaded_for(tmp_path):
    lg = Ledger(tmp_path)
    try:
        lg.policy_exp(pol("promoted", decision_type="pick.role", backend="contrarian"), decision_type="pick.role")
        q = orch._QUESTIONS["pick.role"]
        ok = core.load_policy(lg.c, lg.objects, q, key=KEY, role="default")
        assert (ok.mode, ok.role) == ("promoted", "default")
        backend = Contrarian()
        opts = ("prov-a", "prov-b")

        def res(policy, role):
            return core.resolve(q, {"role": role}, opts, opts[0], policy=policy, backends={backend.name: backend},
                                now=1.0, budget=10, decision_id="dec-x", role=role)
        assert res(ok, "default").served_by == "candidate"
        for role in ("strong", None, "judge", "verifier"):
            got = res(ok, role)
            assert (got.mode, got.chosen, got.fallback_reason) == ("rules", "prov-a", "policy_unreadable"), role
        for role in ("judge", "verifier"):                       # loaded for a role that is not advisable
            p = core.load_policy(lg.c, lg.objects, q, key=KEY, role=role)
            assert (p.mode, p.fallback_reason, p.role) == ("rules", "policy_unreadable", role)
        ladder = orch._QUESTIONS["ladder.step"]
        lg.policy_exp(pol("canary", decision_type="ladder.step", c="1/1"), decision_type="ladder.step")
        p = core.load_policy(lg.c, lg.objects, ladder, key=KEY)
        assert (p.mode, p.fallback_reason) == ("rules", "policy_unreadable")
    finally:
        lg.c.close()


# -- DEC.1 follow-ups at the call sites --------------------------------------------------------------
def test_canary_fallback_with_invalid_advice_is_still_recorded(tmp_path):
    lg = Ledger(tmp_path)
    try:
        lg.policy_exp(pol("canary", backend="contrarian", c="1/2"))
        q = orch._QUESTIONS["route.impl"]
        policy = core.load_policy(lg.c, lg.objects, q, key=KEY)
        assert policy.mode == "canary"

        class Floats:
            name = "contrarian"

            def advise(self, state, question, options):
                return Advice(probs={"local": 0.5, "default": 0.5}, abstain=False,
                              scores_raw={"local": float("inf")})
        ctx = {"repo_class": "public"}
        res = core.resolve(q, ctx, ("default", "local"), "default", policy=policy, backends={"contrarian": Floats()},
                           now=1.0, budget=10, decision_id="dec-y")
        assert (res.chosen, res.fallback_reason) == ("default", "invalid") and res.advice is not None
        with pytest.raises(ValueError):
            core.advice_record(res.advice)
        fields = orch._logged(res)
        assert fields["advice"] == {"unloggable": True}
        row = orch._row("route.impl", "task:t1", "t1", ctx, "public", ["default", "local"], [], "default")
        did = decisions.record(lg.c, now=1.0, **{**row, **fields})
        got = lg.c.execute("SELECT mode, served_by, advice_json, fallback_reason, propensities_json FROM decision_log "
                           "WHERE id=?", (did,)).fetchone()
        assert tuple(got) == ("canary", "rules", '{"unloggable":true}', "invalid", '{"default":"1/1","local":"0/1"}')
    finally:
        lg.c.close()


def test_a_context_that_is_not_json_never_alters_the_task(tmp_path, hera_home, monkeypatch):
    base, _, _ = run(tmp_path, "base")
    monkeypatch.setattr(orch, "HERA_VERSION", float("nan"))        # resolve raises even in rules mode
    snap, got, _ = run(tmp_path, "nan")
    assert got == []
    noted = [d for k, d in snap["events"] if k == "decision_not_recorded"]
    assert noted and {d["error"] for d in noted} == {"ValueError"}
    rest = [(k, {a: b for a, b in d.items() if a != "diagnosis_seq"}) for k, d in snap["events"]
            if k != "decision_not_recorded"]
    assert rest == [(k, {a: b for a, b in d.items() if a != "diagnosis_seq"}) for k, d in base["events"]]
    assert (snap["out"], snap["status"], snap["verdicts"]) == (base["out"], base["status"], base["verdicts"])


# -- (4) the call sites ------------------------------------------------------------------------------
def _calls(tree):
    """(name called, enclosing function chain, first string argument) for every call in the module."""
    out = []

    def walk(node, chain):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                walk(child, chain + (child.name,))
                continue
            if isinstance(child, ast.Call):
                f = child.func
                name = f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else None
                arg = None
                if child.args and isinstance(child.args[0], ast.Call) and child.args[0].args \
                        and isinstance(child.args[0].args[0], ast.Constant):
                    arg = child.args[0].args[0].value               # _advised(_row("<type>", ...), ...)
                out.append((name, chain, arg))
            walk(child, chain)
    walk(tree, ())
    return out


PRIVACY_VERDICT_PROMOTION_ROLLBACK = (
    "_permitted", "compute_routing", "select_roles", "_available", "verify_attempt", "file_dispute", "_pick_dispute",
    "judge_task", "_outcome", "_record_review", "continue_", "continue_task", "_check_tools", "start_attempt",
    "_offers", "_record_offers")


def test_the_advise_call_sites_are_exactly_the_section_6_decision_points():
    tree = ast.parse(ORCH.read_text())
    calls = _calls(tree)
    resolving = [(chain, arg) for name, chain, arg in calls if name in ("resolve", "load_policy", "advise")]
    assert resolving == [(("_Run", "_advised"), None)] * 2                  # load_policy + resolve, one place
    sites = sorted((chain, arg) for name, chain, arg in calls if name == "_advised")
    assert sites == [(("_Run", "_route_rows", "build"), "pick.role"),
                     (("_Run", "_route_rows", "build"), "route.impl"),
                     (("_Run", "_step_rows", "build"), "ladder.step")]
    # who builds those rows: routing (route) and the step events (enact, _diagnose) only
    builders = sorted({(chain[-1], name) for name, chain, _ in calls if name in ("_route_rows", "_step_rows")})
    assert builders == [("_diagnose", "_step_rows"), ("enact", "_step_rows"), ("route", "_route_rows")]
    for name, chain, _ in calls:
        if name in ("_advised", "resolve", "load_policy", "_route_rows", "_step_rows", "_logged"):
            assert not set(chain) & set(PRIVACY_VERDICT_PROMOTION_ROLLBACK), (name, chain)
    # the orchestrator imports nothing that promotes or rolls back, and uses decide only through resolve
    imported = {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert not {m for m in imported if "experiments" in m or "promotion" in m}
    used = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name)
            and n.value.id == "DC"}
    assert used == {"AdviceCache", "Resolution", "advice_record", "load_policy", "resolve", "rules_policy"}


def test_the_decision_rows_are_built_only_inside_the_events_guard():
    """``_emit`` calls the row builders inside its savepoint; a builder is never called elsewhere."""
    tree = ast.parse(ORCH.read_text())
    emits = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_emit"]
    assert len(emits) == 1
    calls = [c for c in ast.walk(emits[0]) if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)
             and c.func.id == "rows"]
    assert len(calls) == 1
    tries = [t for t in ast.walk(emits[0]) if isinstance(t, ast.Try)
             and any(isinstance(h.type, ast.Name) and h.type.id == "Exception" for h in t.handlers)]
    assert any(calls[0] in list(ast.walk(t)) for t in tries)
