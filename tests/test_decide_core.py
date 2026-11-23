"""DEC.1: decision core, checker, rules backend and mode switch (docs/DECISIONS.md sections 3-7, 10).

All data is invented; no model, provider or network is used."""
from __future__ import annotations

import ast
import dataclasses
import json
import math
import random
import sqlite3
import time
from fractions import Fraction
from pathlib import Path

import pytest

from hera import decide
from hera.artifacts import LocalArtifactStore, index
from hera.decide import core, rules
from hera.experiments import records
from hera.experiments import store as ledger
from hera.experiments.store import LedgerError
from hera.interfaces import Advice, Question
from hera.store import db

ROOT = Path(__file__).resolve().parents[1]
DECIDE = ROOT / "src" / "hera" / "decide"
COMMIT = "ab" * 20
TASKS = ["h01", "h02", "h03"]
KEY = b"k" * 32
Q = Question(id="route.impl", kind="choice", decision_type="route.impl", version=1)
OPTS = ("default", "local")
STATE = {"repo_class": "public", "attempts": 0, "tiers": ["default", "local"]}


# -- ledger fixture --------------------------------------------------------------------------------
class Ledger:
    def __init__(self, tmp_path: Path):
        self.c = db.connect(tmp_path / "state.sqlite")
        self.objects = LocalArtifactStore(tmp_path / "artifacts")
        self.n = 0
        self.config = self.art("config", b"invented decide config\n")
        self.heldout = self.art("dataset", json.dumps({"format": "hera-heldout/1", "tasks": TASKS},
                                                      sort_keys=True, separators=(",", ":")).encode())

    def art(self, kind: str, data: bytes) -> str:
        h = self.objects.put(data)
        index.record(self.c, self.objects, h, kind=kind, label="public", origin="local:test")
        return h

    def policy_exp(self, data, decision_type="route.impl", kind="baseline", grade="PASS"):
        """Create, grade and promote (human:alex) an experiment whose output is ``policy.json``."""
        self.n += 1
        if isinstance(data, dict):
            data = json.dumps(data, sort_keys=True).encode() + b" " * self.n    # unique bytes per experiment
        e = ledger.create(self.c, kind=kind, target=core.policy_target(decision_type), code_commit=COMMIT,
                          config_hash=self.config, heldout_hash=self.heldout)
        h = self.art("config", data)
        ledger.link(self.c, e, "output", "policy.json", h)
        ledger.append(self.c, e, "started")
        ledger.append(self.c, e, "finished")
        for task in TASKS:
            self.n += 1
            rid = f"r-{self.n:04d}"
            self.c.execute("INSERT INTO receipts(id,task_id,candidate_commit,checkset_hash,receipt_json,created_at,"
                           "subject_hash) VALUES(?,?,?,?,?,?,?)", (rid, task, "c0ffee", "cs", "{}", float(self.n), h))
            self.c.execute("INSERT INTO verdicts(receipt_id,verdict,reasons_json) VALUES(?,?,?)", (rid, grade, "[]"))
            records.add_evaluation(self.c, e, subject_hash=h, purpose="heldout", task_id=task, receipt_id=rid,
                                   objects=self.objects)
        try:
            records.add_decision(self.c, "promote", experiment_id=e, actor="human:alex", objects=self.objects)
        except LedgerError as exc:
            if "override" not in str(exc):
                raise
            records.add_decision(self.c, "promote", experiment_id=e, actor="human:alex", objects=self.objects,
                                 override=True)
        return e, h

    def load(self, question=Q, key=KEY, role=None):
        return core.load_policy(self.c, self.objects, question, key=key, role=role)


@pytest.fixture
def lg(tmp_path):
    led = Ledger(tmp_path)
    yield led
    led.c.close()


def pol(mode="promoted", decision_type="route.impl", version=1, backend="cand", c="0/1", h="0/1", m="0/1", **extra):
    doc = {"format": "hera-decide-policy/1", "decision_type": decision_type, "question_version": version,
           "mode": mode, "backend": backend, "canary_fraction": c, "holdout_fraction": h, "min_confidence": m}
    doc.update(extra)
    return doc


class Fixed:
    """A planted backend returning a fixed value (or raising it), counting its calls."""

    def __init__(self, value, name="cand"):
        self.name, self.value, self.calls, self.seen = name, value, 0, []

    def advise(self, state, question, options):
        self.calls += 1
        self.seen.append(state)
        if isinstance(self.value, BaseException):
            raise self.value
        return self.value


def run(policy, backend, *, options=OPTS, state=STATE, budget=10_000, did="dec-0001", **kw):
    return core.resolve(Q, state, options, options[0], policy=policy, backends={backend.name: backend},
                        now=1.0, budget=budget, decision_id=did, **kw)


def adv(probs, **kw):
    return Advice(probs=probs, abstain=kw.pop("abstain", False), **kw)


def well_formed(res, options=OPTS):
    assert any(res.chosen is o for o in options), res.chosen
    assert tuple(res.propensities) == tuple(options)
    assert all(type(p) is Fraction and 0 <= p <= 1 for p in res.propensities.values())
    assert sum(res.propensities.values()) == 1
    assert res.propensities[res.chosen] > 0
    if res.fallback_reason is not None:
        assert res.chosen == options[0] and res.served_by == "rules"


# -- (1) fuzz: adversarial Advice never leaves the filtered set -----------------------------------
class EvilStr(str):
    def __eq__(self, other):
        return True

    def __hash__(self):
        return hash("default")


class EvilFraction(Fraction):
    def __ge__(self, other):
        return True


class Raising(dict):
    def items(self):
        raise RuntimeError("boom")


class Dupes(dict):
    def items(self):
        return iter([("default", Fraction(1, 2)), ("default", Fraction(1, 2))])


class AdviceChild(Advice):
    pass


def adversarial(rng: random.Random, options):
    opts = list(options)
    pick = rng.randrange(22)
    if pick == 0:
        return adv({"elsewhere": Fraction(1)})
    if pick == 1:
        return adv({opts[0]: Fraction(-1), opts[1]: Fraction(2)})
    if pick == 2:
        return adv({o: Fraction(rng.randint(0, 5), 7) for o in opts})
    if pick == 3:
        return adv({o: 1.0 / len(opts) for o in opts})
    if pick == 4:
        return adv({opts[0]: float("nan"), opts[1]: 1.0})
    if pick == 5:
        return adv({opts[-1]: float("inf")})
    if pick == 6:
        return adv({opts[-1]: Fraction(1)}, abstain=True)
    if pick == 7:
        return adv({f"o{i}": Fraction(1, 5000) for i in range(5000)})
    if pick == 8:
        return adv({opts[-1]: True})
    if pick == 9:
        return adv({opts[-1]: None})
    if pick == 10:
        return adv({opts[-1]: "1"})
    if pick == 11:
        return adv({EvilStr("x"): Fraction(1)})
    if pick == 12:
        return adv({opts[-1]: EvilFraction(1)})
    if pick == 13:
        return adv(Raising())
    if pick == 14:
        return adv(Dupes())
    if pick == 15:
        return adv([(opts[-1], Fraction(1))])
    if pick == 16:
        return rng.choice([None, {"probs": {opts[-1]: 1}}, "promoted", AdviceChild(probs={opts[-1]: 1}, abstain=False)])
    if pick == 17:
        return adv({opts[-1]: Fraction(1)}, abstain="no")
    if pick == 18:
        return adv({opts[-1]: Fraction(1, 2), "zz": Fraction(1, 2)})
    if pick == 19:
        return adv({opts[-1]: 1, opts[0]: 0})
    if pick == 20:
        return adv({opts[-1]: Fraction(1)}, scores_raw={opts[-1]: float("nan")}, abstain_reason="mode=promoted" * 50)
    # a valid distribution over a random subset (missing options count 0)
    keys = rng.sample(opts, rng.randint(1, len(opts)))
    parts = [rng.randint(0, 9) for _ in keys]
    if sum(parts) == 0:
        parts[0] = 1
    return adv({k: Fraction(p, sum(parts)) for k, p in zip(keys, parts)})


def test_fuzz_adversarial_advice_never_yields_a_choice_outside_options(lg):
    lg.policy_exp(pol("promoted", h="0/1"))
    policy = lg.load()
    assert policy.mode == "promoted"
    rng = random.Random(20261123)
    seen_reasons = set()
    for i in range(1200):
        options = tuple(rng.sample(["default", "local", "strong", "a", "b"], rng.randint(2, 5)))
        advice = adversarial(rng, options)
        choice, reason = core.check(advice, options)
        assert (choice is None) != (reason is None)
        assert choice is None or any(choice is o for o in options)
        res = run(policy, Fixed(advice), options=options, did=f"dec-{i:04d}")
        well_formed(res, options)
        seen_reasons.add(res.fallback_reason)
        if reason is None:              # a valid advice is acted on (holdout 0) and is its argmax
            assert res.served_by == "candidate" and res.chosen == choice
            best = max(advice.probs.get(o, 0) for o in options)
            assert advice.probs.get(res.chosen, 0) == best
            assert res.chosen == next(o for o in options if advice.probs.get(o, 0) == best)
        else:
            assert res.fallback_reason == reason
    assert {None, "invalid", "abstain"} <= seen_reasons


def test_checker_ties_follow_rule_ranking_order_and_missing_options_count_zero():
    opts = ("a", "b", "c")
    assert core.check(adv({"b": Fraction(1, 2), "c": Fraction(1, 2)}), opts) == ("b", None)
    assert core.check(adv({"c": 1}), opts) == ("c", None)
    assert core.check(adv({"a": Fraction(1, 3), "b": Fraction(1, 3), "c": Fraction(1, 3)}), opts) == ("a", None)
    assert core.check(adv({"a": Fraction(999, 1000)}), opts) == (None, "invalid")
    assert core.check(adv({"a": Fraction(1001, 1000), "b": Fraction(-1, 1000)}), opts) == (None, "invalid")


# -- (2) abstain, low confidence, error, timeout, budget -> rule default ---------------------------
def test_fallbacks_give_the_rule_default_with_the_named_reason(lg):
    lg.policy_exp(pol("promoted", m="3/4"))
    policy = lg.load()
    assert policy.min_confidence == Fraction(3, 4)
    cases = [
        (Fixed(adv({}, abstain=True, abstain_reason="unsure")), "abstain"),
        (Fixed(adv({"local": Fraction(2, 3), "default": Fraction(1, 3)})), "low_confidence"),
        (Fixed(RuntimeError("backend down")), "error"),
        (Fixed(ValueError("bad")), "error"),
        (Fixed(adv({"nowhere": 1})), "invalid"),
        (Fixed("local"), "invalid"),
    ]
    for backend, reason in cases:
        res = run(policy, backend)
        well_formed(res)
        assert (res.chosen, res.served_by, res.fallback_reason) == ("default", "rules", reason)
        assert res.propensities == {"default": 1, "local": 0}
        assert backend.calls == 1
    ok = Fixed(adv({"local": Fraction(4, 5), "default": Fraction(1, 5)}))
    assert (run(policy, ok).chosen, run(policy, ok).served_by) == ("local", "candidate")


def test_timeout_discards_late_advice(lg):
    lg.policy_exp(pol("promoted", timeout_ms=100))
    policy = lg.load()
    ticks = iter([10.0, 10.5])
    late = Fixed(adv({"local": 1}))
    res = run(policy, late, clock=lambda: next(ticks))
    assert (res.chosen, res.fallback_reason, res.advice) == ("default", "timeout", None)
    ticks = iter([10.0, 10.05])
    assert run(policy, late, clock=lambda: next(ticks)).chosen == "local"
    assert lg.load().timeout_ms == 100
    lg.policy_exp(pol("promoted"))
    assert lg.load().timeout_ms == core.DEFAULT_TIMEOUT_MS == 5000


@pytest.mark.parametrize("budget", [0, -5, None, True, 1.5, "plenty"])
def test_exhausted_budget_never_calls_the_backend(lg, budget):
    lg.policy_exp(pol("promoted"))
    spy = Fixed(adv({"local": 1}))
    res = run(lg.load(), spy, budget=budget)
    assert (res.chosen, res.fallback_reason, spy.calls) == ("default", "budget", 0)


def test_missing_backend_is_an_error_and_shadow_failures_change_nothing(lg):
    lg.policy_exp(pol("promoted", backend="absent"))
    res = run(lg.load(), Fixed(adv({"local": 1})))
    assert (res.chosen, res.fallback_reason) == ("default", "error")
    lg.policy_exp(pol("shadow"))
    shadow = lg.load()
    for value in (RuntimeError("down"), adv({"local": 1}), adv({}, abstain=True), "garbage"):
        spy = Fixed(value)
        res = run(shadow, spy)
        assert (res.chosen, res.served_by, res.fallback_reason, res.mode) == ("default", "rules", None, "shadow")
        assert res.propensities == {"default": 1, "local": 0} and res.advice is None
        assert spy.calls == 1 and len(res.shadow) == 1
    assert run(shadow, Fixed(adv({"local": 1}))).shadow[0].choice == "local"      # logged, not acted on
    assert run(shadow, Fixed(RuntimeError())).shadow[0].fallback_reason == "error"


# -- (3) mode only from a ledger-promoted policy id ------------------------------------------------
def test_no_incumbent_means_rules_and_no_backend_is_called(lg):
    policy = lg.load()
    assert (policy.mode, policy.policy_id, policy.fallback_reason) == ("rules", "rules:route.impl/1", None)
    spy = Fixed(adv({"local": 1}), name="cand")
    res = run(policy, spy)
    assert (res.chosen, res.mode, res.policy_id, res.served_by, res.fallback_reason) == (
        "default", "rules", "rules:route.impl/1", "rules", None)
    assert res.propensities == {"default": 1, "local": 0} and spy.calls == 0 and res.shadow == ()


def test_the_promoted_policy_sets_the_mode_and_its_experiment_is_the_policy_id(lg):
    e1, _ = lg.policy_exp(pol("shadow"))
    p1 = lg.load()
    assert (p1.mode, p1.policy_id, p1.backend) == ("shadow", e1, "cand")
    e2, _ = lg.policy_exp(pol("canary", c="1/4"), kind="routing")
    p2 = lg.load()
    assert (p2.mode, p2.policy_id, p2.canary_fraction) == ("canary", e2, Fraction(1, 4))
    records.add_decision(lg.c, "rollback", actor="human:alex", target=core.policy_target("route.impl"))
    p3 = lg.load()
    assert (p3.mode, p3.policy_id) == ("shadow", e1)                 # rollback: previous incumbent, previous mode
    assert run(p3, Fixed(adv({"local": 1}))).policy_id == e1


@pytest.mark.parametrize("data", [
    b"{not json",
    json.dumps(pol(version=2)).encode(),                 # question version differs from the code's
    json.dumps(pol(decision_type="pick.role")).encode(),  # another decision type
    json.dumps(pol(mode="boss")).encode(),
    json.dumps(pol(backend=None)).encode(),
    json.dumps(pol(c="1/2.5")).encode(),
    json.dumps(pol(c="3/2")).encode(),
    json.dumps(pol(m=0.5)).encode(),
    json.dumps(pol(extra_key=1)).encode(),
    json.dumps(pol(format="hera-decide-policy/2")).encode(),
    json.dumps(pol(timeout_ms=0)).encode(),
    json.dumps(pol(timeout_ms=1.5)).encode(),
    json.dumps(pol(question_version=True)).encode(),
    b'{"format":"hera-decide-policy/1","format":"hera-decide-policy/1"}',
    json.dumps(pol()).encode() + b" " * 5000,
    json.dumps([pol()]).encode(),
])
def test_unreadable_policy_means_rules(lg, data):
    lg.policy_exp(data)
    policy = lg.load()
    assert (policy.mode, policy.policy_id, policy.fallback_reason) == ("rules", "rules:route.impl/1",
                                                                       "policy_unreadable")
    spy = Fixed(adv({"local": 1}))
    res = run(policy, spy)
    assert (res.chosen, res.mode, res.fallback_reason, spy.calls) == ("default", "rules", "policy_unreadable", 0)


def test_corrupt_object_or_unusable_output_means_rules(lg, tmp_path):
    _, h = lg.policy_exp(pol("promoted"))
    assert lg.load().mode == "promoted"
    path = lg.objects.object_path(h)
    path.chmod(0o644)
    path.write_bytes(json.dumps(pol("promoted", h="1/2")).encode())         # bytes no longer match the hash
    assert (lg.load().mode, lg.load().fallback_reason) == ("rules", "policy_unreadable")
    assert core.load_policy(lg.c, None, Q, key=KEY).fallback_reason == "policy_unreadable"


def test_question_version_bump_drops_back_to_rules(lg):
    lg.policy_exp(pol("promoted"))
    q2 = dataclasses.replace(Q, version=2)
    p = core.load_policy(lg.c, lg.objects, q2, key=KEY)
    assert (p.mode, p.policy_id, p.fallback_reason) == ("rules", "rules:route.impl/2", "policy_unreadable")
    # a policy loaded for one question used with another is not trusted either
    res = core.resolve(q2, STATE, OPTS, "default", policy=lg.load(), backends={}, now=1.0, budget=1)
    assert (res.mode, res.policy_id, res.fallback_reason) == ("rules", "rules:route.impl/2", "policy_unreadable")


def test_acting_modes_only_where_section_6_allows(lg):
    ladder = Question(id="ladder.step", kind="choice", decision_type="ladder.step", version=1)
    pick = Question(id="pick.role", kind="choice", decision_type="pick.role", version=1)
    lg.policy_exp(pol("promoted", decision_type="ladder.step"), decision_type="ladder.step")
    assert core.load_policy(lg.c, lg.objects, ladder, key=KEY).fallback_reason == "policy_unreadable"
    lg.policy_exp(pol("shadow", decision_type="ladder.step"), decision_type="ladder.step", kind="routing")
    assert core.load_policy(lg.c, lg.objects, ladder, key=KEY).mode == "shadow"
    lg.policy_exp(pol("canary", decision_type="pick.role", c="1/2"), decision_type="pick.role")
    assert core.load_policy(lg.c, lg.objects, pick, key=KEY, role="default").mode == "canary"
    for role in ("judge", "verifier", "dispute-judge", None, "unknown"):
        p = core.load_policy(lg.c, lg.objects, pick, key=KEY, role=role)
        assert (p.mode, p.fallback_reason) == ("rules", "policy_unreadable"), role
    assert rules.allowed_modes("pick.role", "judge") == ("rules", "shadow")
    assert rules.allowed_modes("something.new") == ("rules", "shadow")
    assert rules.allowed_modes("route.impl") == rules.MODES


def test_acting_mode_without_the_draw_key_is_rules(lg, tmp_path):
    lg.policy_exp(pol("canary", c="1/2"))
    for key in (None, b"short", "k" * 40):
        assert lg.load(key=key).fallback_reason == "policy_unreadable"
    path = tmp_path / "decide.key"
    assert core.read_draw_key(path) is None
    made = core.new_draw_key(path)
    assert core.read_draw_key(path) == made and len(made) == 32
    with pytest.raises(FileExistsError):
        core.new_draw_key(path)
    assert lg.load(key=made).mode == "canary"


# -- (4) a model actor cannot set the mode ---------------------------------------------------------
def test_state_advice_and_environment_cannot_change_the_mode(lg, monkeypatch):
    for name in ("HERA_DECIDE_MODE", "HERA_MODE", "MODE", "HERA_POLICY_ID"):
        monkeypatch.setenv(name, "promoted")
    sneaky_state = dict(STATE, mode="promoted", policy_id="exp-forged", served_by="candidate")
    claim = Fixed(adv({"local": 1}, backend="rules", abstain_reason="mode=promoted policy_id=x"))
    policy = lg.load()
    res = run(policy, claim, state=sneaky_state)
    assert (res.mode, res.policy_id, res.chosen, claim.calls) == ("rules", "rules:route.impl/1", "default", 0)
    lg.policy_exp(pol("shadow"))
    res = run(lg.load(), claim, state=sneaky_state)
    assert (res.mode, res.chosen, res.served_by) == ("shadow", "default", "rules")
    assert claim.seen[-1] == json.loads(core.state_bytes(sneaky_state))       # backend sees the logged context


def test_policy_has_no_setter_and_cannot_be_forged():
    with pytest.raises(TypeError, match="no setter"):
        core.Policy(policy_id="exp-x", decision_type="route.impl", question_version=1, mode="promoted")
    p = core.rules_policy(Q)
    with pytest.raises(dataclasses.FrozenInstanceError):
        p.mode = "promoted"
    with pytest.raises(TypeError):
        core.resolve(Q, STATE, OPTS, "default", policy={"mode": "promoted"}, backends={}, now=1.0, budget=1)
    with pytest.raises(TypeError):
        core.resolve(Q, STATE, OPTS, "default", policy="promoted", backends={}, now=1.0, budget=1)
    assert not any(n.startswith("set") for n in dir(core.Policy))


@pytest.mark.parametrize("actor", ["model:teacher", "model:route-advisor", "worker:pc", "backend:cand"])
def test_a_model_actor_cannot_promote_or_roll_back(lg, actor):
    lg.policy_exp(pol("shadow"))
    e, h = lg.policy_exp(pol("canary", c="1/2"), kind="routing")
    records.add_decision(lg.c, "rollback", actor="human:alex", target=core.policy_target("route.impl"))
    before = lg.load().policy_id
    with pytest.raises(LedgerError, match="human:<name> or rule:<id>"):
        records.add_decision(lg.c, "promote", experiment_id=e, actor=actor, objects=lg.objects, override=True)
    with pytest.raises(LedgerError, match="human:<name> or rule:<id>"):
        records.add_decision(lg.c, "rollback", actor=actor, target=core.policy_target("route.impl"))
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):              # the ledger CHECK, even via raw SQL
        lg.c.execute("INSERT INTO decisions(target,action,experiment_id,previous_id,actor,rule_result_json,"
                     "thresholds_json,evidence_json,chain_head,overridden,note,decided_at) "
                     "SELECT target,'promote',?,experiment_id,?,rule_result_json,thresholds_json,evidence_json,"
                     "chain_head,overridden,note,decided_at FROM decisions ORDER BY id DESC LIMIT 1", (e, actor))
    assert lg.load().policy_id == before


def test_decide_reads_no_environment_or_config():
    for path in sorted(DECIDE.glob("*.py")):
        tree = ast.parse(path.read_text())
        names = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        names |= {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        assert not names & {"environ", "getenv", "environb", "putenv"}, path.name
        assert not any(m == "hera.config" or m.startswith("hera.config.") for m in _imports(path)), path.name


# -- (5) canary and promoted propensities ----------------------------------------------------------
def test_canary_and_promoted_propensities_match_section_4_exactly(lg):
    lg.policy_exp(pol("canary", c="1/3"))
    canary = lg.load()
    cand = Fixed(adv({"local": Fraction(9, 10), "default": Fraction(1, 10)}))
    served = set()
    for i in range(200):
        did = core.decision_id("route.impl", f"task:t{i}")
        res = run(canary, cand, did=did)
        well_formed(res)
        assert res.propensities == {"default": Fraction(2, 3), "local": Fraction(1, 3)}
        u = core.draw(KEY, did)
        assert res.served_by == ("candidate" if u < Fraction(1, 3) else "rules")
        assert res.chosen == ("local" if res.served_by == "candidate" else "default")
        assert res.advice is cand.value
        assert run(canary, cand, did=did) == res                          # same key and id, same draw
        served.add(res.served_by)
    assert served == {"candidate", "rules"}
    lg.policy_exp(pol("promoted", h="1/5"), kind="routing")
    promoted = lg.load()
    for i in range(200):
        did = core.decision_id("route.impl", f"task:p{i}")
        res = run(promoted, cand, did=did)
        assert res.propensities == {"default": Fraction(1, 5), "local": Fraction(4, 5)}
        assert res.served_by == ("candidate" if core.draw(KEY, did) >= Fraction(1, 5) else "rules")
    same = Fixed(adv({"default": 1}))                                   # candidate agrees with the rules
    assert run(promoted, same).propensities == {"default": 1, "local": 0}
    three = ("default", "local", "strong")
    res = run(promoted, Fixed(adv({"strong": 1})), options=three)
    assert res.propensities == {"default": Fraction(1, 5), "local": 0, "strong": Fraction(4, 5)}
    with pytest.raises(ValueError, match="decision_id"):
        run(promoted, same, did=None)


def test_propensity_formula_and_draw_are_pure_and_exact():
    for c in (Fraction(0), Fraction(1, 7), Fraction(1)):
        p = core.propensities("canary", OPTS, "default", "local", canary_fraction=c)
        assert p == {"default": 1 - c, "local": c} and sum(p.values()) == 1
        p = core.propensities("promoted", OPTS, "default", "local", holdout_fraction=c)
        assert p == {"default": c, "local": 1 - c}
    assert core.propensities("canary", OPTS, "default", None, canary_fraction=Fraction(1, 2)) == {
        "default": 1, "local": 0}
    assert core.draw(KEY, "dec-1") == core.draw(KEY, "dec-1") != core.draw(b"j" * 32, "dec-1")
    assert 0 <= core.draw(KEY, "dec-1") < 1
    assert core.decision_id("route.impl", "task:t1") == core.decision_id("route.impl", "task:t1")
    assert core.decision_id("route.impl", "task:t1").startswith("dec-") and len(core.decision_id("a.b", "c")) == 36


def test_pure_functions_read_no_clock(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("clock read")
    for name in ("time", "monotonic", "perf_counter", "time_ns", "monotonic_ns"):
        monkeypatch.setattr(time, name, boom)
    core.check(adv({"local": 1}), OPTS)
    core.propensities("canary", OPTS, "default", "local", canary_fraction=Fraction(1, 2))
    core.draw(KEY, "dec-1")
    core.cache_key(Q, "0" * 64, OPTS, "p", "cand")
    core.parse_policy(json.dumps(pol()).encode())
    core.probs_from_floats({"default": 0.2, "local": 0.8}, OPTS)
    core.rules_policy(Q)
    rules.RULES.advise(STATE, Q, OPTS)
    core.resolve(Q, STATE, OPTS, "default", policy=core.rules_policy(Q), backends={}, now=1.0, budget=0)


# -- (6) imports -----------------------------------------------------------------------------------
FORBIDDEN = ("hera.privacy", "hera.oracle", "hera.experiments.promotion", "hera.providers", "hera.modelhost",
             "hera.runtimes")


def _imports(path: Path) -> set[str]:
    package = "hera.decide"
    out = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            out |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package.split(".")[: len(package.split(".")) - node.level + 1]
                mod = ".".join(base + ([node.module] if node.module else []))
            else:
                mod = node.module or ""
            out.add(mod)
            out |= {f"{mod}.{a.name}" for a in node.names}
    return out


def test_decide_imports_nothing_with_authority_or_a_model():
    files = sorted(DECIDE.glob("*.py"))
    assert {p.name for p in files} == {"__init__.py", "calibrate.py", "core.py", "rules.py"}
    for path in files:
        for mod in _imports(path):
            assert not any(mod == f or mod.startswith(f + ".") for f in FORBIDDEN), (path.name, mod)
    assert "hera.experiments.read" in _imports(DECIDE / "core.py")         # the walk resolves relative imports


def test_a_model_is_reached_only_through_inference_backend():
    class Score:
        def __init__(self, ppm, abstained=False, reason=""):
            self.options, self.ppm, self.abstained, self.reason = OPTS, ppm, abstained, reason

    class Spec:
        model_ref = "sha256:" + "0" * 64

    class FakeInference:
        name, destination = "llamacpp", "local"

        def __init__(self, result):
            self.result, self.specs = result, []

        def score(self, spec, *, task_id=None):
            self.specs.append(spec)
            return self.result

    inf = FakeInference(Score((250_000, 750_000)))
    backend = core.InferenceDecisionBackend("cand", inf, lambda state, q, opts: Spec())
    advice = backend.advise(STATE, Q, OPTS)
    assert advice.probs == {"default": Fraction(1, 4), "local": Fraction(3, 4)}
    assert advice.scores_raw == {"default": 250_000, "local": 750_000} and advice.model_ref == Spec.model_ref
    assert len(inf.specs) == 1 and core.check(advice, OPTS) == ("local", None)
    abst = core.InferenceDecisionBackend("cand", FakeInference(Score(None, True, "missing_option_token")),
                                         lambda *a: Spec()).advise(STATE, Q, OPTS)
    assert abst.abstain and abst.abstain_reason == "missing_option_token"
    bad = core.advice_from_score(Score((1, 2)), backend="cand")
    assert bad.abstain and bad.abstain_reason == "malformed_score"


# -- (7) ppm, per-mille floats, integers-only scores -----------------------------------------------
def test_ppm_and_float_probabilities_are_exact():
    assert core.probs_from_ppm(OPTS, (333_333, 666_667)) == {"default": Fraction(333_333, 1_000_000),
                                                             "local": Fraction(666_667, 1_000_000)}
    for bad in ((500_000, 500_001), (1_000_000.0, 0), (-1, 1_000_001), (True, 999_999), (1_000_000,)):
        with pytest.raises(ValueError):
            core.probs_from_ppm(OPTS, bad)
    three = ("a", "b", "c")
    thirds = core.probs_from_floats({"a": 1 / 3, "b": 1 / 3, "c": 1 / 3}, three)
    assert thirds == {"a": Fraction(334, 1000), "b": Fraction(333, 1000), "c": Fraction(333, 1000)}
    rng = random.Random(7)
    for _ in range(300):
        vals = {o: rng.random() ** 3 for o in three}
        got = core.probs_from_floats(vals, three)
        assert sum(got.values()) == 1 and all(v.denominator in (1, 2, 4, 5, 8, 10, 20, 25, 40, 50, 100, 125, 200,
                                                                250, 500, 1000) for v in got.values())
        assert core.check(adv(got), three)[0] in three
    for bad in ({"a": float("nan")}, {"a": float("inf")}, {"a": -0.1, "b": 1.1}, {"a": 0.0}, {"z": 1.0}):
        with pytest.raises(ValueError):
            core.probs_from_floats(bad, three)


@pytest.mark.parametrize("raw", [1.0, float("nan"), float("inf"), -float("inf"), True, "5"])
def test_float_nan_or_infinity_in_scores_raw_is_refused_for_the_log(raw):
    with pytest.raises(ValueError, match="integers only"):
        core.advice_record(adv({"local": 1}, scores_raw={"local": raw}))
    with pytest.raises(ValueError, match="integers only"):
        core.advice_record(adv({"local": 1}, cost={"tokens_in": raw}))
    rec = core.advice_record(adv({"local": Fraction(2, 3), "default": Fraction(1, 3)},
                                 scores_raw={"local": -405_465}, abstain_reason="x" * 500), cache_hit=True)
    assert rec["probs"] == {"local": "2/3", "default": "1/3"} and rec["scores_raw"] == {"local": -405_465}
    assert len(rec["abstain_reason"]) == 200 and rec["cache_hit"] is True
    json.dumps(rec, allow_nan=False)


# -- cache, rules backend, inputs -------------------------------------------------------------------
def test_cache_key_covers_policy_backend_and_options_and_hits_are_flagged(lg):
    lg.policy_exp(pol("promoted"))
    policy = lg.load()
    cache = core.AdviceCache()
    spy = Fixed(adv({"local": 1}))
    first = run(policy, spy, cache=cache)
    second = run(policy, spy, cache=cache)
    assert spy.calls == 1 and (first.cache_hit, second.cache_hit) == (False, True)
    assert second.chosen == first.chosen and second.advice is first.advice
    run(policy, spy, cache=cache, options=("default", "local", "strong"))
    run(policy, spy, cache=cache, state=dict(STATE, attempts=1))
    assert spy.calls == 3
    keys = {core.cache_key(Q, "0" * 64, OPTS, p, b) for p in ("p1", "p2") for b in ("b1", "b2")}
    assert len(keys) == 4 and core.cache_key(dataclasses.replace(Q, version=2), "0" * 64, OPTS, "p1", "b1") not in keys
    failing = Fixed(RuntimeError("down"))
    run(policy, failing, cache=core.AdviceCache())
    small = core.AdviceCache()
    for i in range(300):
        small.put(str(i), adv({"local": 1}))
    assert len(small) == core.CACHE_SIZE == 256 and small.get("0") is None and small.get("299") is not None


def test_rules_backend_and_input_validation():
    assert rules.RULES.advise(STATE, Q, OPTS) == Advice(probs={"default": Fraction(1)}, abstain=False,
                                                        backend="rules")
    assert core.check(rules.RULES.advise(STATE, Q, OPTS), OPTS) == ("default", None)
    rp = core.rules_policy(Q)
    for opts, rd in ((OPTS, "local"), ((), "default"), (("default", "default"), "default"), (("default", 3), "default")):
        with pytest.raises(ValueError):
            core.resolve(Q, STATE, opts, rd, policy=rp, backends={}, now=1.0, budget=0)
    with pytest.raises(ValueError):
        core.resolve(Q, STATE, OPTS, "default", policy=rp, backends={}, now=float("nan"), budget=0)
    with pytest.raises(ValueError):
        core.resolve(Q, {"x": float("nan")}, OPTS, "default", policy=rp, backends={}, now=1.0, budget=0)
    only = core.resolve(Q, STATE, ("stop",), "stop", policy=rp, backends={}, now=2.0, budget=0)
    assert (only.chosen, only.propensities, only.now) == ("stop", {"stop": 1}, 2.0)
    assert only.state_hash == __import__("hashlib").sha256(core.state_bytes(STATE)).hexdigest()


def test_package_exports():
    for name in decide.__all__:
        assert hasattr(decide, name), name
    assert decide.FALLBACKS == ("abstain", "low_confidence", "invalid", "not_in_set", "error", "timeout", "budget",
                                "policy_unreadable")
    assert math.isfinite(core.DEFAULT_TIMEOUT_MS)


# -- DEC.1 review follow-ups (DEC.1b) ---------------------------------------------------------------
def test_the_seal_covers_every_field_value(lg):
    lg.policy_exp(pol("shadow"))
    p = lg.load(role="default")
    assert p.sealed() and p.role == "default" and core.rules_policy(Q, role="strong").role == "strong"
    assert dataclasses.replace(p) == p                                      # same values: same seal
    for change in ({"mode": "promoted"}, {"backend": "other"}, {"canary_fraction": Fraction(1)},
                   {"holdout_fraction": Fraction(1)}, {"policy_id": "exp-forged"}, {"role": "strong"},
                   {"role": None}, {"key": b"z" * 32}, {"fallback_reason": "policy_unreadable"}, {"timeout_ms": 1},
                   {"min_confidence": Fraction(1, 2)}, {"question_version": 2}):
        assert all(getattr(p, k) != v for k, v in change.items()), change
        with pytest.raises(TypeError):
            dataclasses.replace(p, **change)
    rp = core.rules_policy(Q)
    with pytest.raises(TypeError):
        dataclasses.replace(rp, mode="shadow", backend="cand")
    with pytest.raises(TypeError):                                          # a seal from another policy
        core.Policy(**{f.name: getattr(rp, f.name) for f in dataclasses.fields(rp) if f.name != "_seal"},
                    _seal=p._seal)
    object.__setattr__(p, "mode", "promoted")                               # bypassing the frozen dataclass
    assert not p.sealed()
    with pytest.raises(TypeError):
        run(p, Fixed(adv({"local": 1})))


def test_resolve_runs_an_acting_mode_only_for_the_role_it_was_loaded_for(lg):
    pick = Question(id="pick.role", kind="choice", decision_type="pick.role", version=1)
    lg.policy_exp(pol("promoted", decision_type="pick.role"), decision_type="pick.role")
    p = core.load_policy(lg.c, lg.objects, pick, key=KEY, role="local")
    cand = Fixed(adv({"local": 1}))

    def go(role):
        return core.resolve(pick, STATE, OPTS, "default", policy=p, backends={"cand": cand}, now=1.0, budget=9,
                            decision_id="dec-0002", role=role)
    assert (go("local").served_by, go("local").chosen) == ("candidate", "local")
    for role in (None, "default", "judge", "verifier", "strong"):
        res = go(role)
        assert (res.mode, res.chosen, res.fallback_reason) == ("rules", "default", "policy_unreadable"), role
    with pytest.raises(TypeError):
        go(7)


@pytest.mark.parametrize("raw", [1.5, 1.0, float("nan"), float("inf"), -float("inf"), True])
def test_the_recorder_refuses_floats_nan_or_infinity_in_scores_raw(raw):
    from hera import decisions
    base = dict(decision_type="route.impl", subject="task:t", task_id="t", question=Q, policy_id="exp-1",
                mode="shadow", served_by="rules", context=STATE, label="public", candidates=list(OPTS),
                filtered_out=[], chosen="default", propensities={"default": 1}, now=1.0)
    decisions.build_row(**base, shadow=[{"advice": {"scores_raw": {"local": 3}}}])
    for kw in ({"advice": {"scores_raw": {"local": raw}}},
               {"shadow": [{"backend": "cand", "advice": {"scores_raw": {"local": raw}}}]},
               {"advice": adv({"local": 1}, scores_raw={"local": raw})}):
        with pytest.raises(decisions.DecisionLogError):
            decisions.build_row(**base, **kw)
