"""W5.A2b: measured-routing authority hardening (Fable follow-ups on W5.A2).

(1) only a ``routing`` or ``baseline`` incumbent of ``routing:stage-a`` sets the rules (``read.usable``
with ``kinds``); (2) ``store.link`` refuses an output link once an experiment is ``finished``; (3) the
table artifact must be indexed with a label; (4) on continue the recorded table is re-validated and an
invalid one runs today's rules; (5) ``core.load_policy`` reads its output link through
``read.output_hash``. All data is invented.
"""
from __future__ import annotations

import ast
import copy
import dataclasses
import re
from pathlib import Path

import pytest

from hera.agent import orchestrator as orch
from hera.agent import policy as P
from hera.artifacts import LocalArtifactStore
from hera.decide import core as DC
from hera.decide import rules as R
from hera.experiments import read, records
from hera.experiments import store as ledger
from hera.experiments.store import LedgerError
from hera.store import db
from test_measured_routing import BASELINE, LOW_BAR, MEASURED, TODAY, _art, _run, plant_table
from test_orchestrator import cached_baseline  # noqa: F401  (autouse)

COMMIT = "cd" * 20
NO_RETRY = {"retries_after_diagnosis": 0, "retries_fresh": 0}
DECIDE = Path(DC.__file__).parent


# -- (1) the incumbent's kind ------------------------------------------------------------------------
def test_fables_probe_a_prompt_experiment_promoted_by_rule_promote_v1_sets_no_rule(hera_home):
    conn = db.connect(":memory:")
    base = plant_table(conn, BASELINE, verdicts=("PASS", "FAIL", "FAIL"))
    probe = plant_table(conn, MEASURED, kind="prompt", promote_by="rule:promote-v1", override=False,
                        thresholds=LOW_BAR)
    assert read.incumbent(conn, R.ROUTING_TARGET) == probe and probe != base      # the promotion went through
    got = R.load_routing_table(conn, LocalArtifactStore())
    assert got == {"experiment_id": probe, "fallback_reason": "unreadable"}       # its table is not in force
    assert R.valid_recorded_table(got) is None


@pytest.mark.parametrize("kind,in_force", [("prompt", False), ("baseline", True), ("routing", True)])
def test_only_routing_and_baseline_experiments_set_the_rules(hera_home, kind, in_force):
    conn = db.connect(":memory:")
    plant_table(conn, BASELINE)                                   # a target's first promotion is a baseline
    e = plant_table(conn, MEASURED, kind=kind)                                    # human promotion
    got = R.load_routing_table(conn, LocalArtifactStore())
    assert got["experiment_id"] == e
    assert (got.get("rules") == NO_RETRY) is in_force
    assert ("fallback_reason" in got) is not in_force


def test_usable_with_kinds(hera_home):
    conn = db.connect(":memory:")
    plant_table(conn, BASELINE)
    e = plant_table(conn, MEASURED, kind="prompt")
    h = read.output_hash(conn, e, R.ROUTING_LINK)
    objects = LocalArtifactStore()
    assert read.usable(conn, h, "routing", e, objects=objects)                    # without kinds: as before
    assert not read.usable(conn, h, "routing", e, objects=objects, kinds=R.ROUTING_KINDS)
    assert read.usable(conn, h, "routing", e, objects=objects, kinds=("prompt",))
    assert not read.usable(conn, h, "routing", e, objects=objects, kinds=["prompt"])   # a tuple only
    assert not read.usable(conn, h, "routing", e, objects=objects, kinds=(1,))
    assert records.usable is read.usable


# -- (2) no output link after finished ---------------------------------------------------------------
def _experiment(conn, objects):
    config = _art(conn, objects, "config", b"invented config w5a2b\n")
    heldout = _art(conn, objects, "dataset", b'{"format":"hera-heldout/1","tasks":["h01"]}')
    return ledger.create(conn, kind="routing", target=R.ROUTING_TARGET, code_commit=COMMIT, config_hash=config,
                         heldout_hash=heldout)


def test_an_output_link_after_finished_is_refused(hera_home):
    conn = db.connect(":memory:")
    objects = LocalArtifactStore()
    e = _experiment(conn, objects)
    first = _art(conn, objects, "config", MEASURED)
    later = _art(conn, objects, "config", BASELINE)
    ledger.link(conn, e, "output", R.ROUTING_LINK, first)                         # before finished: fine
    ledger.append(conn, e, "started")
    ledger.link(conn, e, "output", "extra", later)                                # running: fine
    ledger.append(conn, e, "finished")
    before = len(ledger.events(conn, e))
    for name, h in ((R.ROUTING_LINK, later), ("other", later), (R.ROUTING_LINK, first)):
        with pytest.raises(LedgerError, match="finished"):
            ledger.link(conn, e, "output", name, h)
    assert len(ledger.events(conn, e)) == before                                  # no row, no event
    assert {(r["name"], r["hash"]) for r in ledger.links(conn, e, "output")} == {
        (R.ROUTING_LINK, first), ("extra", later)}
    ledger.link(conn, e, "input", "report", later)                                # inputs are not outputs
    assert ledger.verify(conn) == (True, None)


def test_a_second_output_after_promotion_cannot_be_linked(hera_home):
    conn = db.connect(":memory:")
    e = plant_table(conn, MEASURED)
    objects = LocalArtifactStore()
    other = _art(conn, objects, "config", BASELINE)
    with pytest.raises(LedgerError, match="finished"):
        ledger.link(conn, e, "output", R.ROUTING_LINK, other)
    assert R.load_routing_table(conn, objects)["rules"] == NO_RETRY


# -- (3) the table artifact is label-verified --------------------------------------------------------
def test_an_unindexed_table_runs_todays_rules(hera_home, monkeypatch):
    conn = db.connect(":memory:")
    e = plant_table(conn, MEASURED)
    assert R.load_routing_table(conn, LocalArtifactStore())["rules"] == NO_RETRY
    real = R.index.get
    table_hash = read.output_hash(conn, e, R.ROUTING_LINK)
    monkeypatch.setattr(R.index, "get", lambda c, h: None if h == table_hash else real(c, h))
    assert R.load_routing_table(conn, LocalArtifactStore()) == {"experiment_id": e, "fallback_reason": "unreadable"}


def test_a_table_whose_label_the_index_rules_do_not_know_runs_todays_rules(hera_home, monkeypatch):
    conn = db.connect(":memory:")
    e = plant_table(conn, MEASURED)

    def bad(c, h):
        raise ValueError("not a repository class")
    monkeypatch.setattr(R.index, "label_of", bad)
    assert R.load_routing_table(conn, LocalArtifactStore()) == {"experiment_id": e, "fallback_reason": "unreadable"}


# -- (4) the recorded table is re-validated on continue ---------------------------------------------
@pytest.mark.parametrize("rules", [NO_RETRY, TODAY, {"retries_after_diagnosis": 2, "retries_fresh": 2}])
def test_every_table_the_loader_can_produce_is_a_valid_record(rules):
    rec = {"experiment_id": "exp-" + "0" * 32, "table_hash": "a" * 64, "rules": dict(rules)}
    assert R.valid_recorded_table(rec) == rules
    assert sorted(map(lambda d: tuple(sorted(d.items())), R._reachable_rules())) == sorted(
        tuple(sorted(r.items())) for r in (NO_RETRY, TODAY, {"retries_after_diagnosis": 2, "retries_fresh": 2}))


GOOD = {"experiment_id": "exp-" + "0" * 32, "table_hash": "a" * 64, "rules": dict(NO_RETRY)}


@pytest.mark.parametrize("edit", [
    lambda d: d["rules"].update(retries_fresh=2),                 # not a value measured_rules can give
    lambda d: d["rules"].update(retries_fresh=True),
    lambda d: d["rules"].update(retries_fresh=0.0),
    lambda d: d["rules"].update(overfit_retries=0),
    lambda d: d["rules"].pop("retries_fresh"),
    lambda d: d.update(rules=[0, 0]),
    lambda d: d.update(table_hash="A" * 64),
    lambda d: d.update(table_hash="a" * 63),
    lambda d: d.update(experiment_id=7),
    lambda d: d.update(experiment_id=""),
    lambda d: d.update(extra=1),
    lambda d: d.pop("table_hash"),
    lambda d: d.update(fallback_reason="unreadable"),
])
def test_a_tampered_record_is_not_valid(edit):
    rec = copy.deepcopy(GOOD)
    edit(rec)
    assert R.valid_recorded_table(rec) is None
    assert R.valid_recorded_table(GOOD) == NO_RETRY


@pytest.mark.parametrize("rec", [None, [], "rules", {"experiment_id": "e", "fallback_reason": "unreadable"}])
def test_a_fallback_or_malformed_record_is_todays_rules(rec):
    assert R.valid_recorded_table(rec) is None


def _tamper(events, rules):
    events = copy.deepcopy(events)
    routing = next(ev["detail"] for ev in events if ev["kind"] == "routing")
    routing["routing_table"]["rules"] = rules
    return events


@pytest.mark.parametrize("rules", [{"retries_after_diagnosis": 0, "retries_fresh": 2},
                                   {"retries_after_diagnosis": 0, "retries_fresh": 0, "max_retries": 9},
                                   {"retries_after_diagnosis": -1, "retries_fresh": -1}, "x"])
def test_on_continue_an_invalid_recorded_table_runs_todays_rules(tmp_path, hera_home, rules):
    _, _, events, r, e = _run(tmp_path, "measured", lambda c: plant_table(c, MEASURED))
    run = orch._Run(r.conn, r.spec(), r.providers, r.policy, None)
    run._settle_rules(events)                                     # the untouched record: the measured rules
    assert run.spec.rules == dataclasses.replace(P.Rules(), **NO_RETRY)
    run = orch._Run(r.conn, r.spec(), r.providers, r.policy, None)
    run._settle_rules(_tamper(events, rules))                     # no refusal: today's rules
    assert run.spec.rules == P.Rules()


def test_the_rollback_note_is_in_the_module_docstrings():
    for doc in (orch.__doc__, R.__doc__):
        assert "rollback" in doc and "replay" in doc and "re-validated" in doc


# -- (5) core.load_policy reads its output link through read.output_hash -------------------------------
def test_output_hash(hera_home):
    conn = db.connect(":memory:")
    objects = LocalArtifactStore()
    e = _experiment(conn, objects)
    a = _art(conn, objects, "config", b"invented a\n")
    b = _art(conn, objects, "config", b"invented b\n")
    assert read.output_hash(conn, e, "one") is None
    ledger.link(conn, e, "output", "one", a)
    ledger.link(conn, e, "input", "two", b)
    assert read.output_hash(conn, e, "one") == a
    assert read.output_hash(conn, e, "two") is None               # an input is not an output
    ledger.link(conn, e, "output", "one", b)
    assert read.output_hash(conn, e, "one") is None               # two distinct hashes: none
    assert read.output_hash(conn, "exp-missing", "one") is None


_EXPERIMENT_TABLES = ("experiments", "experiment_artifacts", "experiment_events", "worker_contributions",
                      "evaluations", "decisions")
_SQL = re.compile(r"\b(SELECT|INSERT|UPDATE|DELETE|FROM|JOIN)\b", re.I)


def _sql_on_experiment_tables(path: Path) -> list[str]:
    tree = ast.parse(path.read_text())
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and _SQL.search(node.value):
            if any(re.search(rf"\b{t}\b", node.value) for t in _EXPERIMENT_TABLES) and "SELECT" in node.value.upper():
                found.append(node.value)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr.startswith("execute"):
            found.append(ast.unparse(node)[:80])
    return found


def test_core_runs_no_sql_and_reads_its_output_link_through_read():
    assert _sql_on_experiment_tables(DECIDE / "core.py") == []
    calls = {f"read.{n.func.attr}" for n in ast.walk(ast.parse((DECIDE / "core.py").read_text()))
             if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
             and isinstance(n.func.value, ast.Name) and n.func.value.id == "read"}
    assert calls == {"read.incumbent", "read.usable", "read.output_hash"}


def test_the_sql_detector_catches_a_planted_read(tmp_path):
    planted = tmp_path / "planted.py"
    planted.write_text('def f(conn, e):\n    return conn.execute(\n'
                       '        "SELECT hash FROM experiment_artifacts WHERE experiment_id=?", (e,))\n')
    assert len(_sql_on_experiment_tables(planted)) == 2
