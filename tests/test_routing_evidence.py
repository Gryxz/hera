"""W5.A2c: the measured routing table is recomputed from its linked report, its label is exactly the
class derived from the report's, and a recorded table that is not one the loader could have returned
has a fixed reason (``rules.recorded_table_problem``) that a continue logs. All data is invented.

(1) ``load_routing_table`` reads the incumbent's single ``report`` input link back and refuses a table
whose bytes are not ``table_from_report`` of it (``read.usable(derived=...)``), so a planted ``{}`` or a
forged summary is refused; (2) the table's class must equal ``derived_class`` of the report's class
(the strictest input, as ``privacy.labels.derive``), so neither a looser nor a stricter class passes;
(3) a continue that runs today's rules because its recorded table is invalid appends
``routing_table_invalid`` with the reason, and is otherwise exactly a continue without a table.
"""
from __future__ import annotations

import copy
import json

import pytest

from hera import report
from hera.artifacts import LocalArtifactStore, index
from hera.decide import rules as R
from hera.experiments import read, records
from hera.experiments import store as ledger
from hera.store import db
from hera.types import RepoClass
from hera.agent import orchestrator as orch
from hera.agent.orchestrator import ContinueRefused, continue_task, fold, load_events
from hera.config import Budget
from scripted_llm import step
from test_measured_routing import BASELINE, MEASURED, TASKS, plant_table, summary
from test_orchestrator import GOOD as GOOD_SCRIPT, cached_baseline, rig  # noqa: F401  (fixtures)

COMMIT = "ef" * 20
NO_RETRY = {"retries_after_diagnosis": 0, "retries_fresh": 0}
FALLBACK = "unreadable"


def report_bytes(ok: int, bad: int, *, attempts: int = 0) -> bytes:
    """An invented ``hera report --json`` document whose retry success rate is ok/(ok+bad)."""
    doc = {"summary": summary(ok, bad), "check_health": {}, "attempts": [{"n": i} for i in range(attempts)]}
    return (json.dumps(doc, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _art(conn, objects, kind, data, label="public"):
    h = objects.put(data)
    index.record(conn, objects, h, kind=kind, label=label, origin="local:test")
    return h


def plant(conn, table: bytes, report: bytes | None, *, table_label="public", report_label="public",
          report_links=1, report_role="input", kind="baseline"):
    """A promoted ``routing:stage-a`` experiment whose ``rules`` output is ``table`` and whose input link
    ``report`` is ``report`` (``report_links`` distinct copies; None: no link)."""
    objects = LocalArtifactStore()
    config = _art(conn, objects, "config", b"invented routing config w5a2c\n")
    heldout = _art(conn, objects, "dataset", json.dumps({"format": "hera-heldout/1", "tasks": TASKS},
                                                        sort_keys=True, separators=(",", ":")).encode())
    e = ledger.create(conn, kind=kind, target=R.ROUTING_TARGET, code_commit=COMMIT, config_hash=config,
                      heldout_hash=heldout)
    if report is not None:
        for i in range(report_links):
            rep = _art(conn, objects, "evaluation", report + b" " * i, label=report_label)
            ledger.link(conn, e, report_role, R.REPORT_LINK, rep)
    h = _art(conn, objects, "config", table, label=table_label)
    ledger.link(conn, e, "output", R.ROUTING_LINK, h)
    ledger.append(conn, e, "started")
    ledger.append(conn, e, "finished")
    for n, task in enumerate(TASKS):
        rid = f"r-{e}-{n}"
        conn.execute("INSERT INTO receipts(id,task_id,candidate_commit,checkset_hash,receipt_json,created_at,"
                     "subject_hash) VALUES(?,?,?,?,?,?,?)", (rid, task, "c0ffee", "cs", "{}", float(n), h))
        conn.execute("INSERT INTO verdicts(receipt_id,verdict,reasons_json) VALUES(?,?,?)", (rid, "PASS", "[]"))
        records.add_evaluation(conn, e, subject_hash=h, purpose="heldout", task_id=task, receipt_id=rid,
                               objects=objects)
    records.add_decision(conn, "promote", experiment_id=e, actor="human:alex", objects=objects, override=True)
    return e


def load(conn):
    return R.load_routing_table(conn, LocalArtifactStore())


def refused(conn, e):
    return load(conn) == {"experiment_id": e, "fallback_reason": FALLBACK}


# -- (1) recomputed from the linked report -----------------------------------------------------------
def test_table_from_report_is_the_computation_that_made_the_table():
    assert R.table_from_report(report_bytes(0, 6)) == MEASURED
    assert R.table_from_report(report_bytes(0, 6, attempts=3)) == MEASURED     # only the summary is read
    assert R.table_from_report((json.dumps({"summary": report.summary([])}) + "\n").encode()) == BASELINE
    for bad in (b"{}\n", b"[]", b"not json", b'{"summary": []}', b'{"summary": {}}', "text",
                b'{"summary": {"retries": {"success_rate": {"num": 1, "den": 7}}}, "summary": {}}'):
        with pytest.raises(ValueError):
            R.table_from_report(bad)


def test_a_table_recomputed_from_its_report_is_in_force(hera_home):
    conn = db.connect(":memory:")
    e = plant(conn, MEASURED, report_bytes(0, 6))
    got = load(conn)
    assert got == {"experiment_id": e, "table_hash": read.output_hash(conn, e, R.ROUTING_LINK), "rules": NO_RETRY}


def test_the_planted_empty_evidence_of_the_w5a2_fixture_is_refused(hera_home):
    conn = db.connect(":memory:")
    e = plant_table(conn, MEASURED, report_bytes=b"{}\n")        # planted {} evidence: nothing to recompute
    assert refused(conn, e)
    assert R.valid_recorded_table(load(conn)) is None


@pytest.mark.parametrize("ok,bad", [(5, 1), (2, 3), (0, 4), (6, 0)])
def test_forged_evidence_is_refused(hera_home, ok, bad):
    # a well-formed table (it parses: its rules are the measured rules of its evidence) whose evidence is
    # not what the linked report says
    conn = db.connect(":memory:")
    e = plant(conn, MEASURED, report_bytes(ok, bad))
    assert R.parse_routing_table(MEASURED) == NO_RETRY
    assert refused(conn, e)


def test_a_forged_report_matching_neither_counts_nor_bytes_is_refused(hera_home):
    conn = db.connect(":memory:")
    forged = json.loads(MEASURED)
    forged["evidence"]["retries.success_rate"] = {"num": 1, "den": 7}       # still rules 0/0
    data = R.table_bytes(forged)
    assert R.parse_routing_table(data) == NO_RETRY
    e = plant(conn, data, report_bytes(0, 6))
    assert refused(conn, e)


def test_a_table_with_the_right_content_in_other_bytes_is_refused(hera_home):
    conn = db.connect(":memory:")
    respaced = json.dumps(json.loads(MEASURED), indent=1).encode("ascii")
    assert R.parse_routing_table(respaced) == NO_RETRY and respaced != MEASURED
    e = plant(conn, respaced, report_bytes(0, 6))
    assert refused(conn, e)


@pytest.mark.parametrize("how", ["none", "two", "as_output"])
def test_the_report_must_be_the_single_input_link(hera_home, how):
    conn = db.connect(":memory:")
    kw = {"none": {"report": None}, "two": {"report_links": 2}, "as_output": {"report_role": "output"}}[how]
    e = plant(conn, MEASURED, kw.pop("report", report_bytes(0, 6)), **kw)
    assert refused(conn, e)


def test_an_unindexed_report_is_refused(hera_home, monkeypatch):
    conn = db.connect(":memory:")
    rep = report_bytes(0, 6)
    e = plant(conn, MEASURED, rep)
    assert load(conn)["rules"] == NO_RETRY
    rep_hash = LocalArtifactStore().put(rep)
    real = R.index.get
    monkeypatch.setattr(R.index, "get", lambda c, h: None if h == rep_hash else real(c, h))
    assert refused(conn, e)


def test_a_report_that_cannot_be_read_back_is_refused(hera_home):
    conn = db.connect(":memory:")
    rep = report_bytes(0, 6)
    e = plant(conn, MEASURED, rep)
    store = LocalArtifactStore()
    path = store.object_path(store.put(rep))
    path.chmod(0o600)
    path.write_bytes(rep.replace(b"summary", b"summarx"))       # corrupt on disk: the hash check fails
    assert refused(conn, e)


# -- read.usable(derived=...) ------------------------------------------------------------------------
def _usable(conn, e, derived, **kw):
    h = read.output_hash(conn, e, R.ROUTING_LINK)
    kw.setdefault("objects", LocalArtifactStore())
    return read.usable(conn, h, "routing", kw.pop("experiment_id", e), kinds=R.ROUTING_KINDS, derived=derived, **kw)


def test_usable_with_derived(hera_home):
    conn = db.connect(":memory:")
    e = plant(conn, MEASURED, report_bytes(0, 6))
    seen = []

    def ok(h, inp, out):
        seen.append((h, inp, out))
        return True
    assert _usable(conn, e, None) and _usable(conn, e, ("report", ok))
    assert seen and seen[0][2] == MEASURED and R.table_from_report(seen[0][1]) == MEASURED

    def boom(h, inp, out):
        raise RuntimeError("x")
    for derived in (("report", lambda *a: False), ("report", lambda *a: 1), ("report", boom),
                    ("other", ok), ("", ok), ("report", "notcallable"), ["report", ok], ("report",)):
        assert not _usable(conn, e, derived), derived
    assert not _usable(conn, e, ("report", ok), experiment_id=None)          # derived needs the experiment
    assert not _usable(conn, e, ("report", ok), objects=None)


# -- (2) the label is exactly the class derived from the report's ------------------------------------
def test_derived_class_is_the_strictest_input():
    P, S, X = RepoClass.PUBLIC, RepoClass.SENSITIVE, RepoClass.PROPRIETARY
    assert R.derived_class([P]) is P and R.derived_class([S]) is S
    assert R.derived_class([P, X]) is X and R.derived_class([S, P, X]) is S
    for bad in ([], ["public"], [None]):
        with pytest.raises(ValueError):
            R.derived_class(bad)


@pytest.mark.parametrize("table_label,report_label,in_force", [
    ("public", "public", True),
    ("sensitive", "sensitive", True),             # what `report.snapshot` labels a report: sensitive
    ("personal", "personal", True),
    ("public", "sensitive", False),               # a looser class than its evidence: refused
    ("personal", "proprietary", False),
    ("sensitive", "public", False),               # not the derived class either: refused
    ("proprietary", "personal", False),
])
def test_the_table_label_must_be_exactly_the_derived_class(hera_home, table_label, report_label, in_force):
    conn = db.connect(":memory:")
    e = plant(conn, MEASURED, report_bytes(0, 6), table_label=table_label, report_label=report_label)
    assert index.label_of(conn, read.output_hash(conn, e, R.ROUTING_LINK)) is RepoClass(table_label)
    got = load(conn)
    assert (got == {"experiment_id": e, "table_hash": got.get("table_hash"), "rules": NO_RETRY}) is in_force
    assert (got.get("fallback_reason") == FALLBACK) is not in_force


# -- recorded_table_problem (pure): a fixed reason for a record the loader could not have returned ----
GOOD = {"experiment_id": "exp-" + "0" * 32, "table_hash": "a" * 64, "rules": dict(NO_RETRY)}


@pytest.mark.parametrize("rec", [GOOD, {"experiment_id": "e", "fallback_reason": FALLBACK},
                                 {"experiment_id": None, "fallback_reason": FALLBACK}])
def test_a_record_the_loader_can_return_has_no_problem(rec):
    assert R.recorded_table_problem(rec) is None


@pytest.mark.parametrize("rec,reason", [
    ({**GOOD, "rules": {"retries_after_diagnosis": 0, "retries_fresh": 2}}, "rules or identifiers not producible"),
    ({**GOOD, "table_hash": "A" * 64}, "rules or identifiers not producible"),
    ({**GOOD, "extra": 1}, "not a routing table record"),
    ({"experiment_id": "e", "fallback_reason": "other"}, "malformed fallback record"),
    ({"experiment_id": 7, "fallback_reason": FALLBACK}, "malformed fallback record"),
    ({"experiment_id": "", "fallback_reason": FALLBACK}, "malformed fallback record"),
    ([], "not a routing table record"), ("x", "not a routing table record"), (None, "not a routing table record"),
])
def test_a_record_the_loader_could_not_return_has_a_fixed_reason(rec, reason):
    assert R.recorded_table_problem(copy.deepcopy(rec)) == reason
    assert R.valid_recorded_table(rec) is None


def test_every_loader_result_is_a_record_without_a_problem(hera_home):
    conn = db.connect(":memory:")
    plant(conn, MEASURED, report_bytes(0, 6))
    assert R.recorded_table_problem(load(conn)) is None
    conn = db.connect(":memory:")
    plant_table(conn, MEASURED, report_bytes=b"{}\n")            # refused: a fallback record
    assert R.recorded_table_problem(load(conn)) is None



# -- (3) an invalid recorded table on continue emits routing_table_invalid ---------------------------
BIG = step("", ("list_files", {}), usage=(10000, 2000))           # $0.04 at the default price
TAMPERED = {**GOOD, "rules": {"retries_after_diagnosis": 0, "retries_fresh": 2}}
STEPS = ["continued", "retry", "attempt_started", "attempt_ended", "verified", "stopped"]


def _censored(rig):
    """A task stopped as BUDGET_CENSORED that a continue with room finishes as PASSED (test_continue.py)."""
    rig.budget = Budget(per_task_usd=0.1, per_day_usd=100, per_month_usd=1000)
    default = rig.add("default", "openai", [BIG, BIG])
    assert rig.run().status == "BUDGET_CENSORED"
    default.script.extend(GOOD_SCRIPT)


def _record(monkeypatch, table):
    """Every log read sees ``table`` recorded in the task's routing event (a tampered log)."""
    real = orch.load_events

    def tampered(conn, task_id):
        events = copy.deepcopy(real(conn, task_id))
        for ev in events:
            if ev["kind"] == "routing":
                ev["detail"]["routing_table"] = table
        return events
    monkeypatch.setattr(orch, "load_events", tampered)


def _cont(rig, **kw):
    return continue_task(rig.conn, "toy", spec=rig.spec(), providers=rig.providers, policy=rig.policy, **kw)


def _tail(conn, old):
    new = load_events(conn, "toy")
    assert new[:len(old)] == old                                  # append-only
    return new, [(e["kind"], e["detail"]) for e in new[len(old):]]


@pytest.mark.parametrize("table,reason", [(TAMPERED, "rules or identifiers not producible"),
                                          ({"experiment_id": "e", "fallback_reason": "x"}, "malformed fallback record"),
                                          ("x", "not a routing table record")])
def test_a_continue_on_an_invalid_recorded_table_says_so_and_otherwise_runs_as_today(rig, conn, monkeypatch,
                                                                                     table, reason):
    _censored(rig)
    old = load_events(conn, "toy")
    _record(monkeypatch, table)
    with pytest.raises(ContinueRefused, match="per-task"):     # a refused continue still logs nothing
        _cont(rig)
    assert load_events(conn, "toy") == old
    out = _cont(rig, max_usd=1.0)
    assert out.status == "PASSED" and out.verdict == "PASS" and out.attempts == 2
    new, tail = _tail(conn, old)
    assert [k for k, _ in tail] == [STEPS[0], "routing_table_invalid", *STEPS[1:]]
    assert tail[1][1] == {"reason": reason, "via": "continue"}
    spec = rig.spec()
    without_notice = [e for e in new if e["kind"] != "routing_table_invalid"]
    assert fold(new, spec.limits, spec.rules) == fold(without_notice, spec.limits, spec.rules)


@pytest.mark.parametrize("table", [None, {"experiment_id": None, "fallback_reason": FALLBACK}])
def test_a_continue_with_no_table_or_a_recorded_fallback_emits_nothing(rig, conn, monkeypatch, table):
    _censored(rig)
    old = load_events(conn, "toy")
    if table is not None:
        _record(monkeypatch, table)
    out = _cont(rig, max_usd=1.0)
    assert out.status == "PASSED" and out.attempts == 2
    assert [k for k, _ in _tail(conn, old)[1]] == STEPS


# -- (4) rules.py reads its output link through read.output_hash and runs no SQL ----------------------
def test_rules_runs_no_sql_on_the_ledger():
    from test_measured_routing_authority import DECIDE, _sql_on_experiment_tables
    assert _sql_on_experiment_tables(DECIDE / "rules.py") == []
