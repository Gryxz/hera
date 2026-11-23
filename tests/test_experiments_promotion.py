"""W2.3 promotion and rollback: pure decide(), the single decision recorder, usable()
(docs/EXPERIMENTS.md sections 5, 6 and 11). Invented data."""
import ast
import json
import random
import sqlite3
from pathlib import Path

import pytest

from hera import experiments
from hera.artifacts import LocalArtifactStore, index
from hera.experiments import promotion, records
from hera.experiments import store as ledger
from hera.experiments.promotion import DEFAULTS, Evidence, Thresholds, decide, rollback_due, sign_test_p
from hera.experiments.store import LedgerError
from hera.store import db

COMMIT = "ef" * 20
ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "hera"
TASKS = [f"h{i:02d}" for i in range(20)]
H = "1" * 64


# -- pure decide() ---------------------------------------------------------------------------------
def side(verdicts, *, lineage=True, finished=True, heldout=H, tasks=TASKS, extra=()):
    """``verdicts`` is a string with one letter per task: P(ASS) F(AIL) U(NVERIFIABLE) T(AMPER)
    D(ISPUTED) or '.' for no evaluation."""
    names = {"P": "PASS", "F": "FAIL", "U": "UNVERIFIABLE", "T": "TAMPER", "D": "ORACLE_DISPUTED"}
    results = tuple((t, names[v]) for t, v in zip(tasks, verdicts) if v != ".") + tuple(extra)
    return Evidence(lineage=lineage, finished=finished, heldout_hash=heldout, heldout_tasks=frozenset(tasks),
                    results=results)


INC = "P" * 10 + "F" * 10                       # the incumbent passes 10 of 20


def cand(improved=0, worsened=0, rest="F"):
    """Candidate = the incumbent with ``worsened`` of its passes failed and ``improved`` of its fails passed."""
    v = list(INC)
    for i in range(worsened):
        v[i] = rest
    for i in range(improved):
        v[10 + i] = "P"
    return "".join(v)


CASES = [  # (name, candidate, incumbent, action, rule, reason fragment)
    ("no lineage", side(cand(6), lineage=False), side(INC), "reject", 1, "lineage"),
    ("censored", side(cand(6), finished=False), side(INC), "reject", 1, "not finished"),
    ("tamper", side(cand(6)[:-1] + "T"), side(INC), "reject", 2, "TAMPER"),
    ("no incumbent", side(cand(6)), None, "hold", 3, "baseline first"),
    ("other held-out list", side(cand(6), heldout="2" * 64), side(INC), "hold", 4, "different held-out"),
    ("disputed candidate", side(cand(6)[:-1] + "D"), side(INC), "hold", 5, "ORACLE_DISPUTED"),
    ("disputed incumbent", side(cand(6)), side(INC[:-1] + "D"), "hold", 5, "ORACLE_DISPUTED"),
    ("too few tasks", side(cand(6)[:19] + "."), side(INC), "hold", 6, "fewer than 20"),
    ("low coverage", side(cand(6) + "." * 3, tasks=TASKS + ["x1", "x2", "x3"]),
     side(INC + "PPP", tasks=TASKS + ["x1", "x2", "x3"]), "hold", 6, "coverage below"),
    ("no gain", side(INC), side(INC), "hold", 7, "gain below"),
    ("too many new failures", side(cand(8, 3)), side(INC), "hold", 7, "more than 2"),
    ("unverifiable is a new failure", side(cand(8, 3, rest="U")), side(INC), "hold", 7, "more than 2"),
    ("sign test above (3 to 0, p 0.125)", side(cand(3)), side(INC), "hold", 7, "sign test"),
    ("sign test above (5 to 1, p 0.109)", side(cand(5, 1)), side(INC), "hold", 7, "sign test"),
    ("sign test below (4 to 0, p 0.0625)", side(cand(4)), side(INC), "promote", 8, "beats"),
    ("sign test below (6 to 1, p 0.0625)", side(cand(6, 1)), side(INC), "promote", 8, "beats"),
    ("two receipts, one FAIL: not passed", side(cand(4), extra=(("h10", "FAIL"),)), side(INC), "hold", 7, "sign test"),
]


@pytest.mark.parametrize("name,candidate,incumbent,action,rule,reason", CASES, ids=[c[0] for c in CASES])
def test_decide_one_case_per_rule(name, candidate, incumbent, action, rule, reason):
    d = decide(candidate, incumbent, DEFAULTS)
    assert (d.action, d.rule) == (action, rule), d
    assert any(reason in r for r in d.reasons), d.reasons


def test_sign_test_values_from_the_spec():
    assert sign_test_p(4, 0) == pytest.approx(0.0625) and sign_test_p(3, 0) == pytest.approx(0.125)
    assert sign_test_p(0, 0) == 1


def test_decide_is_deterministic_across_100_shuffles():
    rng = random.Random(23)
    for candidate, incumbent in ((side(cand(6, 1)), side(INC)), (side(cand(5, 1)), side(INC)),
                                 (side(cand(4), extra=(("h10", "FAIL"),)), side(INC))):
        want = decide(candidate, incumbent, DEFAULTS)
        for _ in range(100):
            a, b = list(candidate.results), list(incumbent.results)
            rng.shuffle(a)
            rng.shuffle(b)
            got = decide(Evidence(True, True, H, frozenset(rng.sample(TASKS, len(TASKS))), tuple(a)),
                         Evidence(True, True, H, frozenset(TASKS), tuple(b)), DEFAULTS)
            assert got == want and got.to_json() == want.to_json()


def test_defaults_and_thresholds():
    assert (DEFAULTS.rollback_window, DEFAULTS.rollback_margin) == (20, 0.20)
    assert json.loads(DEFAULTS.to_json()) == {"min_tasks": 20, "min_coverage": 0.9, "min_gain": 0.02,
                                              "max_new_failures": 2, "max_p_value": 0.1, "rollback_window": 20,
                                              "rollback_margin": 0.2}
    for bad in ({"min_tasks": 0}, {"min_coverage": 1.5}, {"max_p_value": float("nan")}, {"rollback_window": True}):
        with pytest.raises(ValueError):
            Thresholds(**bad)


def test_rollback_due_only_beyond_window_and_margin():
    prev = ["PASS"] * 16 + ["FAIL"] * 4                                  # 0.80
    assert not rollback_due(["PASS"] * 14 + ["FAIL"] * 6, prev)          # 2-task difference (0.10)
    assert not rollback_due(["PASS"] * 12 + ["FAIL"] * 8, prev)          # 0.20 is not more than the margin
    assert rollback_due(["PASS"] * 11 + ["FAIL"] * 9, prev)              # 0.25
    assert not rollback_due(["FAIL"] * 19, prev)                         # fewer than a window of live tasks
    assert not rollback_due(["FAIL"] * 20, prev[:19])
    # the incumbent's FIRST window and the previous one's LAST window
    assert not rollback_due(["PASS"] * 20 + ["FAIL"] * 20, prev)
    assert rollback_due(["FAIL"] * 20, ["FAIL"] * 20 + ["PASS"] * 20)
    assert rollback_due([("l1", "FAIL")] * 20, [("l2", "PASS")] * 20)    # (task, verdict) pairs work too


def test_promotion_module_is_pure():
    tree = ast.parse((SRC / "experiments" / "promotion.py").read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0] if node.level == 0 else "." * node.level)
    assert imported <= {"__future__", "dataclasses", "fractions", "json", "math"}, imported


# -- the recorder ----------------------------------------------------------------------------------
@pytest.fixture
def c(tmp_path):
    conn = db.connect(tmp_path / "state.sqlite")
    yield conn
    conn.close()


@pytest.fixture
def objects(tmp_path):
    return LocalArtifactStore(tmp_path / "artifacts")


class World:
    def __init__(self, c, objects):
        self.c, self.objects, self.n = c, objects, 0
        self.config = self.art("config", "lr=0.3")
        self.base = self.art("weights", "toy base")
        self.data = self.art("dataset", "train rows")
        self.heldout = self.art("dataset", json.dumps({"format": "hera-heldout/1", "tasks": TASKS}, sort_keys=True,
                                                      separators=(",", ":")).encode())

    def art(self, kind, data):
        data = data if isinstance(data, bytes) else f"invented {kind}: {data}\n".encode()
        h = self.objects.put(data)
        index.record(self.c, self.objects, h, kind=kind, label="public", origin="local:test")
        return h

    def exp(self, name, kind="lora", status="finished", output=True, target="adapter:toy"):
        kw = {"base_model_hash": self.base} if kind in ("lora", "baseline") else {}
        e = ledger.create(self.c, kind=kind, target=target, code_commit=COMMIT, config_hash=self.config,
                          dataset_hash=self.data, heldout_hash=self.heldout, **kw)
        adapter = self.art("weights", f"adapter {name}")
        if output:
            ledger.link(self.c, e, "output", "adapter", adapter)
        ledger.append(self.c, e, "started")
        if status:
            ledger.append(self.c, e, status)
        return e, adapter

    def grade(self, e, adapter, verdicts, tasks=TASKS, purpose="heldout"):
        names = {"P": "PASS", "F": "FAIL", "U": "UNVERIFIABLE", "T": "TAMPER", "D": "ORACLE_DISPUTED"}
        for task, v in zip(tasks, verdicts):
            if v == ".":
                continue
            self.n += 1
            rid = f"r-{self.n:04d}"
            self.c.execute("INSERT INTO receipts(id,task_id,candidate_commit,checkset_hash,receipt_json,created_at,"
                           "subject_hash) VALUES(?,?,?,?,?,?,?)", (rid, task, "c0ffee", "cs", "{}", float(self.n), adapter))
            self.c.execute("INSERT INTO verdicts(receipt_id,verdict,reasons_json) VALUES(?,?,?)", (rid, names[v], "[]"))
            records.add_evaluation(self.c, e, subject_hash=adapter, purpose=purpose, task_id=task, receipt_id=rid,
                                   objects=self.objects)

    def live(self, e, adapter, passes, total=20, prefix="l"):
        tasks = [f"{prefix}{e[-6:]}-{i}" for i in range(total)]
        self.grade(e, adapter, "P" * passes + "F" * (total - passes), tasks=tasks, purpose="live")

    def promote(self, e, actor="human:alex", **kw):
        return records.add_decision(self.c, "promote", experiment_id=e, actor=actor, objects=self.objects, **kw)

    def baseline(self, verdicts=INC):
        e, a = self.exp("base", kind="baseline")
        self.grade(e, a, verdicts)
        self.promote(e, override=True)
        return e, a


@pytest.fixture
def w(c, objects):
    return World(c, objects)


def counts(c):
    return (c.execute("SELECT count(*) FROM decisions").fetchone()[0],
            c.execute("SELECT count(*) FROM experiment_events").fetchone()[0])


def refused(w, match, fn, *args, **kw):
    before = counts(w.c)
    with pytest.raises(LedgerError, match=match):
        fn(*args, **kw)
    assert counts(w.c) == before


def test_no_promotion_without_a_human_promoted_baseline(w):
    e, a = w.exp("good")
    w.grade(e, a, cand(6))
    refused(w, "decide returned hold", w.promote, e, actor="rule:promote-v1")           # rule 3: hold
    refused(w, "explicit override", w.promote, e)                                       # human, no override
    refused(w, "must be a baseline", w.promote, e, override=True)                       # first must be baseline
    b, _ = w.baseline()
    row = records.decisions(w.c, "adapter:toy")[0]
    assert (row["experiment_id"], row["actor"], row["overridden"], row["previous_id"]) == (b, "human:alex", 1, None)
    assert json.loads(row["rule_result_json"])["action"] == "hold"
    assert records.incumbent(w.c, "adapter:toy") == b
    row = w.promote(e, actor="rule:promote-v1")                                         # now the rule may
    assert (row["overridden"], row["previous_id"], records.incumbent(w.c, "adapter:toy")) == (0, b, e)
    assert ledger.verify(w.c) == (True, None)


def test_rule_promotion_records_exactly_what_decide_returns(w):
    b, _ = w.baseline()
    e, a = w.exp("cand")
    w.grade(e, a, cand(6, 1))
    row = w.promote(e, actor="rule:promote-v1")
    cand_ev, ids = records.evidence(w.c, e, w.objects)
    inc_ev, inc_ids = records.evidence(w.c, b, w.objects)
    assert row["rule_result_json"] == decide(cand_ev, inc_ev, DEFAULTS).to_json()
    assert json.loads(row["rule_result_json"])["action"] == "promote"
    assert row["thresholds_json"] == DEFAULTS.to_json()
    assert json.loads(row["evidence_json"]) == sorted(ids + inc_ids) and len(ids + inc_ids) == 40


def test_rule_promotion_that_decide_holds_is_refused(w):
    w.baseline()
    e, a = w.exp("weak")
    w.grade(e, a, cand(5, 1))                                                           # p 0.109
    refused(w, "decide returned hold", w.promote, e, actor="rule:promote-v1")
    refused(w, "explicit override", w.promote, e)


def test_human_override_of_hold_works(w):
    b, _ = w.baseline()
    e, a = w.exp("weak")
    w.grade(e, a, cand(3))
    # under a looser p-value the rule promotes, so an override is refused as meaningless
    refused(w, "only for a held", w.promote, e, override=True, thresholds=Thresholds(max_p_value=0.2))
    row = w.promote(e, override=True, note="invented reason")
    assert (row["overridden"], row["previous_id"], row["note"]) == (1, b, "invented reason")
    assert json.loads(row["rule_result_json"])["action"] == "hold"
    assert records.incumbent(w.c, "adapter:toy") == e


def test_override_never_goes_below_the_floor(w, c):
    # a baseline whose held-out evaluations all failed: no passed evaluation
    b, a = w.exp("base", kind="baseline")
    w.grade(b, a, "F" * 20)
    refused(w, "passed held-out evaluation", w.promote, b, override=True)
    # a baseline that was never evaluated
    b2, _ = w.exp("base2", kind="baseline")
    refused(w, "passed held-out evaluation", w.promote, b2, override=True)
    good, ga = w.exp("base3", kind="baseline")
    w.grade(good, ga, INC)
    w.promote(good, override=True)
    # a candidate with every held-out task failed: decide holds, the override still meets the floor check
    e, ea = w.exp("all-fail")
    w.grade(e, ea, "F" * 20)
    refused(w, "passed held-out evaluation", w.promote, e, override=True)
    # and the trigger refuses the same row written around the recorder
    with pytest.raises(sqlite3.IntegrityError, match="promotion needs"):
        c.execute("INSERT INTO decisions(target,action,experiment_id,actor,rule_result_json,thresholds_json,"
                  "evidence_json,chain_head,overridden,decided_at) VALUES('adapter:toy','promote',?,'human:alex',"
                  "'{}','{}','[]',?,1,1.0)", (e, ledger.head(c)))


def test_no_lineage_or_failed_run_is_never_promoted(w, c):
    w.baseline()
    orphan, _ = w.exp("orphan", output=False)                                            # no lineage row
    refused(w, "reject", w.promote, orphan, override=True)
    with pytest.raises(sqlite3.IntegrityError, match="promotion needs"):
        c.execute("INSERT INTO decisions(target,action,experiment_id,actor,rule_result_json,thresholds_json,"
                  "evidence_json,chain_head,overridden,decided_at) VALUES('adapter:toy','promote',?,'human:alex',"
                  "'{}','{}','[]',?,1,1.0)", (orphan, ledger.head(c)))
    for status in ("failed", "censored", None):
        e, a = w.exp(f"run-{status}", status=status)
        w.grade(e, a, cand(6))
        refused(w, "not finished", w.promote, e, override=True)
        refused(w, "not finished", w.promote, e, actor="rule:promote-v1")
    e, a = w.exp("tampered")
    w.grade(e, a, cand(6)[:-1] + "T")
    refused(w, "TAMPER", w.promote, e, override=True)


@pytest.mark.parametrize("actor,match", [
    ("alex", "human:<name> or rule:<id>"), ("model:teacher", "human:<name> or rule:<id>"),
    ("human:", "human:<name> or rule:<id>"), ("human:a/b", "human:<name> or rule:<id>"),
    ("rule:", "human:<name> or rule:<id>"), (None, "human:<name> or rule:<id>"),
    ("rule:promote-v9", "not a registered rule"), ("rule:unknown", "not a registered rule"),
    ("rule:rollback-v1", "records rollback decisions"), ("rule:routing-v1", "only routing: targets")])
def test_bad_actors_are_refused(w, actor, match):
    w.baseline()
    e, a = w.exp("cand")
    w.grade(e, a, cand(6))
    refused(w, match, w.promote, e, actor=actor)


def test_routing_rule_promotes_routing_targets(w):
    b, ba = w.exp("rules-0", kind="baseline", target="routing:stage-a")      # the table in use today
    w.grade(b, ba, INC)
    w.promote(b, override=True)
    e, a = w.exp("rules-1", kind="routing", target="routing:stage-a")
    w.grade(e, a, cand(6))
    assert w.promote(e, actor="rule:routing-v1")["experiment_id"] == e


def test_other_promotion_refusals(w):
    b, _ = w.baseline()
    refused(w, "already the incumbent", w.promote, b, override=True)
    d, _ = w.exp("data", kind="dataset", target=None)
    refused(w, "cannot be promoted", w.promote, d, override=True)
    refused(w, "no such experiment", w.promote, "exp-missing", override=True)
    e, a = w.exp("cand")
    w.grade(e, a, cand(6))
    refused(w, "artifact store", records.add_decision, w.c, "promote", experiment_id=e, actor="rule:promote-v1")
    refused(w, "target is", w.promote, e, actor="rule:promote-v1", target="adapter:other")
    refused(w, "promote or rollback", records.add_decision, w.c, "demote", experiment_id=e, actor="human:alex")
    refused(w, "short", w.promote, e, actor="rule:promote-v1", note="see /home/someone/file")


def test_direct_decision_rows_are_refused_without_their_floor(w, c):
    """Writing around the recorder still meets the schema floors (the trigger half of item 13)."""
    e, _ = w.exp("cand")
    for action in ("promote", "rollback"):
        with pytest.raises(sqlite3.IntegrityError):
            c.execute("INSERT INTO decisions(target,action,experiment_id,actor,rule_result_json,thresholds_json,"
                      "evidence_json,chain_head,overridden,decided_at) VALUES('adapter:toy',?,?,'human:alex',"
                      "'{}','{}','[]',?,1,1.0)", (action, e, ledger.head(c)))
    assert counts(c)[0] == 0


def test_direct_insert_row_of_a_decision_is_refused(w, c):
    """add_decision is the single writer: insert_row without the private sentinel refuses even a row
    that would meet every floor."""
    b, _ = w.baseline()
    row = dict(records.decisions(c)[0])
    del row["id"]
    row["chain_head"] = ledger.head(c)
    for writer in (None, object(), True, "add_decision"):
        before = counts(c)
        with pytest.raises(LedgerError, match="only by records.add_decision"):
            ledger.insert_row(c, "decisions", dict(row), **({} if writer is None else {"_writer": writer}))
        assert counts(c) == before


def test_only_records_references_the_decision_writer_sentinel():
    users = sorted(p.relative_to(ROOT).as_posix() for p in SRC.rglob("*.py")
                   if "_DECISION_WRITER" in p.read_text(encoding="utf-8"))
    assert users == ["src/hera/experiments/records.py", "src/hera/experiments/store.py"]   # store defines it
    tree = ast.parse((SRC / "experiments" / "records.py").read_text(encoding="utf-8"))
    uses = [n for n in ast.walk(tree) if isinstance(n, ast.Attribute) and n.attr == "_DECISION_WRITER"]
    funcs = [f.name for f in ast.walk(tree) if isinstance(f, ast.FunctionDef)
             and any(u in ast.walk(f) for u in uses)]
    assert len(uses) == 1 and funcs == ["add_decision"]


# -- rollback --------------------------------------------------------------------------------------
def _two_incumbents(w):
    a, aa = w.baseline()
    b, ba = w.exp("b")
    w.grade(b, ba, cand(6))
    w.promote(b, actor="rule:promote-v1")
    return a, aa, b, ba


def test_rollback_to_a_never_promoted_experiment_is_refused(w, c):
    refused(w, "no incumbent", records.add_decision, c, "rollback", target="adapter:toy", actor="human:alex")
    a, aa, b, ba = _two_incumbents(w)
    other, oa = w.exp("never")
    w.grade(other, oa, cand(6))
    refused(w, "never promoted", records.add_decision, c, "rollback", target="adapter:toy", experiment_id=other,
            actor="human:alex")
    refused(w, "already the incumbent", records.add_decision, c, "rollback", target="adapter:toy",
            experiment_id=b, actor="human:alex")
    refused(w, "no override", records.add_decision, c, "rollback", target="adapter:toy", actor="human:alex",
            override=True)
    with pytest.raises(sqlite3.IntegrityError, match="never promoted"):
        c.execute("INSERT INTO decisions(target,action,experiment_id,actor,rule_result_json,thresholds_json,"
                  "evidence_json,chain_head,overridden,decided_at) VALUES('adapter:toy','rollback',?,'human:alex',"
                  "'{}','{}','[]',?,1,1.0)", (other, ledger.head(c)))


def test_human_rollback_makes_only_the_previous_adapter_usable(w, c):
    a, aa, b, ba = _two_incumbents(w)
    assert records.usable(c, ba, "serve") and not records.usable(c, aa, "serve")
    row = records.add_decision(c, "rollback", target="adapter:toy", actor="human:alex", note="invented")
    assert (row["experiment_id"], row["previous_id"], row["overridden"]) == (a, b, 1)   # the rule did not call for it
    assert json.loads(row["rule_result_json"])["rollback_due"] is False
    assert records.incumbent(c, "adapter:toy") == a
    assert records.usable(c, aa, "serve") and not records.usable(c, ba, "serve")
    assert records.usable(c, aa, "serve", a) and not records.usable(c, aa, "serve", b)
    assert ledger.verify(c) == (True, None)


def test_rule_rollback_fires_only_beyond_the_window_and_margin(w, c):
    a, aa, b, ba = _two_incumbents(w)
    w.live(a, aa, 16)                                                   # previous: 0.80
    w.live(b, ba, 14)                                                   # new: 0.70, a 2-task difference
    refused(w, "rollback_due is false", records.add_decision, c, "rollback", target="adapter:toy",
            actor="rule:rollback-v1")
    refused(w, "records promote decisions", records.add_decision, c, "rollback", target="adapter:toy",
            actor="rule:promote-v1")
    refused(w, "not a registered rule", records.add_decision, c, "rollback", target="adapter:toy",
            actor="rule:rollback-v2")
    # a fresh pair where the new incumbent's first 20 live tasks pass 11 (0.55 vs 0.80)
    a2, a2a = w.exp("base-z", kind="baseline", target="adapter:zed")
    w.grade(a2, a2a, INC)
    w.promote(a2, override=True)
    b2, b2a = w.exp("cand-z", target="adapter:zed")
    w.grade(b2, b2a, cand(6))
    w.promote(b2, actor="rule:promote-v1")
    w.live(a2, a2a, 16)
    w.live(b2, b2a, 11)
    row = records.add_decision(c, "rollback", target="adapter:zed", actor="rule:rollback-v1")
    result = json.loads(row["rule_result_json"])
    assert (row["experiment_id"], row["overridden"], result["rollback_due"]) == (a2, 0, True)
    assert (result["new_rate"], result["previous_rate"]) == (0.55, 0.8)
    assert len(json.loads(row["evidence_json"])) == 40
    assert records.usable(c, a2a, "serve") and not records.usable(c, b2a, "serve")


# -- chain head, supersession ----------------------------------------------------------------------
def test_chain_head_is_the_head_before_the_decision_event(w, c):
    w.baseline()
    for row in records.decisions(c):
        ev = [e for e in ledger.events(c) if e["type"] == "decision"
              and json.loads(e["payload_json"])["id"] == row["id"]]
        assert len(ev) == 1 and row["chain_head"] == ev[0]["prev_hash"]
    assert ledger.verify(c) == (True, None)


def test_disputed_newest_receipt_holds_and_an_older_dispute_is_ignored(w):
    w.baseline()
    e, a = w.exp("cand")
    w.grade(e, a, cand(6)[:-1] + "D")                                   # h19's newest receipt is disputed
    ev, _ = records.evidence(w.c, e, w.objects)
    assert ("h19", "ORACLE_DISPUTED") in ev.results
    refused(w, "ORACLE_DISPUTED", w.promote, e, actor="rule:promote-v1")
    w.grade(e, a, "F", tasks=["h19"])                                   # re-verified: the old dispute is superseded
    ev, _ = records.evidence(w.c, e, w.objects)
    assert ("h19", "FAIL") in ev.results and ("h19", "ORACLE_DISPUTED") not in ev.results
    assert w.promote(e, actor="rule:promote-v1")["experiment_id"] == e
    assert len(records.evaluations(w.c, e)) == 21                       # both rows remain


# -- usable() --------------------------------------------------------------------------------------
def test_usable_for_evaluation_is_narrow(w, c):
    e, a = w.exp("cand")
    run, ra = w.exp("running", status=None)
    for status in ("censored", "failed"):
        exp_id, adapter = w.exp(f"x-{status}", status=status)
        assert not records.usable(c, adapter, "evaluation", exp_id, "h00", objects=w.objects)
    assert records.usable(c, a, "evaluation", e, "h00", objects=w.objects)
    assert not records.usable(c, ra, "evaluation", run, "h00", objects=w.objects)        # unfinished
    assert not records.usable(c, a, "evaluation", e, "live-task-1", objects=w.objects)   # outside the list
    assert not records.usable(c, a, "evaluation", e, "h00")                              # cannot read the list
    assert not records.usable(c, a, "evaluation", e, None, objects=w.objects)
    assert not records.usable(c, a, "evaluation", None, "h00", objects=w.objects)
    assert not records.usable(c, ra, "evaluation", e, "h00", objects=w.objects)          # not an output of e
    assert not records.usable(c, w.base, "evaluation", e, "h00", objects=w.objects)
    # every other purpose needs incumbency and the floor
    for purpose in ("serve", "inference", "agent-run", "training", "Evaluation"):
        assert not records.usable(c, a, purpose, e, "h00", objects=w.objects)
    assert not records.usable(c, a, "", e) and not records.usable(c, "zz", "serve")


def test_usable_needs_incumbency_lineage_and_a_passed_evaluation(w, c):
    b, ba = w.baseline()
    assert records.usable(c, ba, "serve")
    assert not records.usable(c, w.base, "serve")                       # an input, not an output link
    assert not records.usable(c, w.art("weights", "unknown adapter"), "serve")      # no lineage row


def _evaluation_callers(tree: ast.AST) -> list[int]:
    """Lines of calls that pass purpose 'evaluation' (or, to ``usable``, a purpose that is not a literal)."""
    def is_eval(node):
        return ((isinstance(node, ast.Constant) and node.value == "evaluation")
                or (isinstance(node, ast.Name) and node.id == "EVALUATION_PURPOSE")
                or (isinstance(node, ast.Attribute) and node.attr == "EVALUATION_PURPOSE"))
    lines = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
        purpose = [k.value for k in node.keywords if k.arg == "purpose"]
        if name == "usable" and len(node.args) >= 3:
            purpose.append(node.args[2])
        if any(is_eval(p) for p in purpose) or (
                name == "usable" and any(not isinstance(p, ast.Constant) for p in purpose)):
            lines.append(node.lineno)
    return lines


def test_only_the_evaluation_module_passes_purpose_evaluation():
    assert records.EVALUATION_CALLERS == ("src/hera/train/evaluate.py",)
    # the scanner sees the forms a caller could use
    probe = ast.parse("usable(c, h, 'evaluation', e, t)\nrecords.usable(c, h, purpose='evaluation')\n"
                      "usable(c, h, p)\nf(purpose=EVALUATION_PURPOSE)\nusable(c, h, 'serve')\nf(purpose='serve')\n")
    assert _evaluation_callers(probe) == [1, 2, 3, 4]
    offenders = []
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        if rel in records.EVALUATION_CALLERS:
            continue
        lines = _evaluation_callers(ast.parse(path.read_text(encoding="utf-8")))
        offenders += [f"{rel}:{n}" for n in lines]
    assert offenders == []


def test_package_exports():
    assert experiments.decide is promotion.decide and experiments.rollback_due is promotion.rollback_due
    assert experiments.add_decision is records.add_decision and experiments.usable is records.usable
    assert experiments.incumbent is records.incumbent and set(promotion.RULES) == {
        "rule:promote-v1", "rule:routing-v1", "rule:rollback-v1"}
