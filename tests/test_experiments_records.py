"""W2.2 worker contributions and evaluations (docs/EXPERIMENTS.md sections 3 and 11). Invented data."""
import ast
import json
import sqlite3
import time
from pathlib import Path

import pytest

from hera import experiments
from hera.artifacts import LocalArtifactStore, index
from hera.experiments import records
from hera.experiments import store as ledger
from hera.experiments.store import LedgerError
from hera.store import db

COMMIT = "cd" * 20
SRC = Path(__file__).resolve().parents[1] / "src" / "hera" / "experiments"


@pytest.fixture
def c(tmp_path):
    conn = db.connect(tmp_path / "state.sqlite")
    yield conn
    conn.close()


@pytest.fixture
def objects(tmp_path):
    return LocalArtifactStore(tmp_path / "artifacts")


@pytest.fixture
def art(c, objects):
    def make(kind, data, origin="local:test"):
        data = data if isinstance(data, bytes) else f"invented {kind}: {data}\n".encode()
        h = objects.put(data)
        index.record(c, objects, h, kind=kind, label="public", origin=origin)
        return h
    return make


def heldout_doc(tasks):
    return json.dumps({"format": "hera-heldout/1", "tasks": sorted(tasks)}, sort_keys=True,
                      separators=(",", ":")).encode()


@pytest.fixture
def w(art):
    return {"config": art("config", "lr=0.2"), "weights": art("weights", "toy-base"),
            "dataset": art("dataset", "train rows"), "heldout": art("dataset", heldout_doc(["t1", "t2", "t3"])),
            "adapter": art("weights", "toy adapter a"), "other": art("weights", "toy adapter b"),
            "shard": art("dataset", "shard 0"),
            "wout": art("worker-output", "rollout batch", origin="worker:pc-01")}


@pytest.fixture
def exp(c, w):
    e = ledger.create(c, kind="lora", target="adapter:toy", code_commit=COMMIT, config_hash=w["config"],
                      base_model_hash=w["weights"], dataset_hash=w["dataset"], heldout_hash=w["heldout"])
    ledger.link(c, e, "output", "adapter", w["adapter"])
    ledger.link(c, e, "input", "base", w["other"])
    return e


def receipt(c, rid, task, subject, verdict="PASS", created=1000.0):
    c.execute("INSERT INTO receipts(id,task_id,candidate_commit,checkset_hash,receipt_json,created_at,subject_hash)"
              " VALUES(?,?,?,?,?,?,?)", (rid, task, "c0ffee", "cs", "{}", created, subject))
    if verdict is not None:
        c.execute("INSERT INTO verdicts(receipt_id,verdict,reasons_json) VALUES(?,?,?)", (rid, verdict, "[]"))


def ev(c, objects, e, subject, rid, task="t1", purpose="heldout"):
    return records.add_evaluation(c, e, subject_hash=subject, purpose=purpose, task_id=task, receipt_id=rid,
                                  objects=objects)


def raw_ev(c, e, subject, rid, task="t1", purpose="heldout"):
    return ledger.insert_row(c, "evaluations", {"experiment_id": e, "subject_hash": subject, "purpose": purpose,
                                                "task_id": task, "receipt_id": rid, "at": time.time()})


def count(c, table):
    return c.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def events_of(c, type_):
    return [json.loads(r["payload_json"]) for r in ledger.events(c) if r["type"] == type_]


# -- 7. an evaluation needs a receipt; nowhere to write a score ------------------------------------
def test_evaluation_needs_a_matching_receipt_with_a_verdict(c, objects, w, exp):
    receipt(c, "r-task2", "t2", w["adapter"])
    receipt(c, "r-noverdict", "t1", w["adapter"], verdict=None)
    for rid, task in (("r-missing", "t1"), ("r-task2", "t1"), ("r-noverdict", "t1")):
        with pytest.raises(LedgerError):
            ev(c, objects, exp, w["adapter"], rid, task)
        with pytest.raises(sqlite3.IntegrityError):
            raw_ev(c, exp, w["adapter"], rid, task)
    assert count(c, "evaluations") == 0 and events_of(c, "evaluation") == []


def test_there_is_no_column_for_a_score_or_verdict():
    conn = db.connect(":memory:")
    for table in ("evaluations", "worker_contributions"):
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        assert not {col for col in cols for word in ("score", "verdict", "metric", "result", "reward", "pass")
                    if word in col}, table
    assert [r[1] for r in conn.execute("PRAGMA table_info(evaluations)")] == [
        "id", "experiment_id", "subject_hash", "purpose", "task_id", "receipt_id", "at"]
    with pytest.raises(TypeError):
        records.add_evaluation(conn, "exp-x", subject_hash="0" * 64, purpose="live", task_id="t1",
                               receipt_id="r", verdict="PASS")
    conn.close()


# -- 8. held-out membership ------------------------------------------------------------------------
def test_heldout_evaluation_outside_the_list_is_refused(c, objects, w, exp):
    receipt(c, "r-t9", "t9", w["adapter"])
    with pytest.raises(LedgerError, match="not in the experiment's held-out list"):
        ev(c, objects, exp, w["adapter"], "r-t9", "t9")
    with pytest.raises(LedgerError, match="artifact store"):
        records.add_evaluation(c, exp, subject_hash=w["adapter"], purpose="heldout", task_id="t9",
                               receipt_id="r-t9")
    assert count(c, "evaluations") == 0
    row = ev(c, objects, exp, w["adapter"], "r-t9", "t9", purpose="live")        # live: no list check
    assert row["purpose"] == "live"
    receipt(c, "r-t1", "t1", w["adapter"])
    assert ev(c, objects, exp, w["adapter"], "r-t1", "t1")["purpose"] == "heldout"


def test_an_unreadable_or_malformed_heldout_list_is_refused(c, objects, art, w):
    for data in (b"not json", json.dumps({"format": "other/1", "tasks": ["t1"]}).encode(),
                 json.dumps({"format": "hera-heldout/1", "tasks": "t1"}).encode()):
        bad = art("dataset", data)
        e = ledger.create(c, kind="prompt", target="prompt:toy", code_commit=COMMIT, config_hash=w["config"],
                          heldout_hash=bad)
        ledger.link(c, e, "output", "prompt", w["other"])
        receipt(c, f"r-{bad[:8]}", "t1", w["other"])
        with pytest.raises(LedgerError, match="held-out list"):
            ev(c, objects, e, w["other"], f"r-{bad[:8]}")
    assert count(c, "evaluations") == 0
    assert records.heldout_tasks(objects, w["heldout"]) == {"t1", "t2", "t3"}


# -- 9. cited oracle rows are immutable ------------------------------------------------------------
def test_cited_receipts_and_verdicts_are_immutable(c, objects, w, exp):
    assert c.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    receipt(c, "r1", "t1", w["adapter"])
    ev(c, objects, exp, w["adapter"], "r1")
    for sql in ("UPDATE receipts SET receipt_json='{\"x\":1}' WHERE id='r1'",
                "DELETE FROM receipts WHERE id='r1'",
                "UPDATE verdicts SET verdict='FAIL' WHERE receipt_id='r1'",
                "DELETE FROM verdicts WHERE receipt_id='r1'"):
        with pytest.raises(sqlite3.IntegrityError):
            c.execute(sql)
    assert c.execute("SELECT verdict FROM verdicts WHERE receipt_id='r1'").fetchone()[0] == "PASS"
    receipt(c, "r-uncited", "t2", w["adapter"])                                   # still insertable
    c.execute("UPDATE verdicts SET verdict='FAIL' WHERE receipt_id='r-uncited'")  # and not frozen
    fresh = db.connect(":memory:")
    assert fresh.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    fresh.close()


# -- 10. one event per row, same transaction -------------------------------------------------------
def test_each_insert_writes_exactly_one_event(c, objects, w, exp):
    receipt(c, "r1", "t1", w["adapter"])
    before = len(ledger.events(c))
    e_row = ev(c, objects, exp, w["adapter"], "r1")
    c_row = records.add_contribution(c, exp, worker_id="pc-01", role="rollout", input_hash=w["shard"],
                                     output_hash=w["wout"], lease_id="lease-7", started=10.0, finished=20.0)
    evs = ledger.events(c)[before:]
    assert [r["type"] for r in evs] == ["evaluation", "contribution"]
    assert json.loads(evs[0]["payload_json"]) == dict(e_row)
    assert json.loads(evs[1]["payload_json"]) == dict(c_row)
    assert all(r["experiment_id"] == exp for r in evs)
    assert ledger.verify(c) == (True, None)


def test_a_failed_event_write_leaves_no_row(c, objects, w, exp, monkeypatch):
    receipt(c, "r1", "t1", w["adapter"])

    def boom(*a, **k):
        raise RuntimeError("invented failure")
    monkeypatch.setattr(ledger, "_write_event", boom)
    with pytest.raises(RuntimeError):
        ev(c, objects, exp, w["adapter"], "r1")
    with pytest.raises(RuntimeError):
        records.add_contribution(c, exp, worker_id="pc-01", role="rollout", input_hash=w["shard"], started=1.0)
    assert count(c, "evaluations") == 0 and count(c, "worker_contributions") == 0
    assert not c.in_transaction


def test_a_refused_row_writes_no_event(c, objects, w, exp):
    before = len(ledger.events(c))
    with pytest.raises(LedgerError):
        ev(c, objects, exp, w["adapter"], "r-missing")
    with pytest.raises(LedgerError):
        records.add_contribution(c, exp, worker_id="pc-01", role="bogus", input_hash=w["shard"], started=1.0)
    assert len(ledger.events(c)) == before


# -- 10a. receipt-to-subject binding ---------------------------------------------------------------
def test_receipt_for_a_different_artifact_is_refused(c, objects, w, exp):
    receipt(c, "r-other", "t1", w["other"])
    with pytest.raises(LedgerError, match="different artifact"):
        ev(c, objects, exp, w["adapter"], "r-other")
    with pytest.raises(sqlite3.IntegrityError, match="evaluation needs an oracle receipt"):
        raw_ev(c, exp, w["adapter"], "r-other")
    receipt(c, "r-match", "t1", w["adapter"])
    assert ev(c, objects, exp, w["adapter"], "r-match")["subject_hash"] == w["adapter"]


def test_receipt_without_subject_hash_is_refused(c, objects, w, exp):
    receipt(c, "r-null", "t1", None)
    with pytest.raises(LedgerError, match="not bound to an artifact"):
        ev(c, objects, exp, w["adapter"], "r-null")
    with pytest.raises(sqlite3.IntegrityError, match="evaluation needs an oracle receipt"):
        raw_ev(c, exp, w["adapter"], "r-null")
    assert count(c, "evaluations") == 0


def test_subject_must_be_an_output_link_of_the_experiment(c, objects, w, exp):
    receipt(c, "r-input", "t1", w["other"])                 # w["other"] is only an input link
    with pytest.raises(LedgerError, match="not an output link"):
        ev(c, objects, exp, w["other"], "r-input")
    receipt(c, "r-unlinked", "t1", w["weights"])
    with pytest.raises(LedgerError, match="not an output link"):
        ev(c, objects, exp, w["weights"], "r-unlinked")
    with pytest.raises(LedgerError):
        ev(c, objects, exp, "f" * 64, "r-unlinked")         # not an indexed artifact
    assert count(c, "evaluations") == 0


# -- 10b. dispute supersession ---------------------------------------------------------------------
def test_newer_pass_supersedes_older_dispute(c, objects, w, exp):
    receipt(c, "r-old", "t1", w["adapter"], verdict="ORACLE_DISPUTED", created=1000.0)
    receipt(c, "r-new", "t1", w["adapter"], verdict="PASS", created=2000.0)
    receipt(c, "r-t2", "t2", w["adapter"], verdict="FAIL", created=1500.0)
    ev(c, objects, exp, w["adapter"], "r-old")
    assert records.disputed_tasks(c, exp) == ["t1"]
    ev(c, objects, exp, w["adapter"], "r-t2", "t2")
    ev(c, objects, exp, w["adapter"], "r-new")
    newest = records.newest_per_task(c, exp)
    assert [(r["task_id"], r["receipt_id"], r["verdict"]) for r in newest] == [
        ("t1", "r-new", "PASS"), ("t2", "r-t2", "FAIL")]
    assert records.disputed_tasks(c, exp) == []
    assert [r["receipt_id"] for r in records.evaluations(c, exp)] == ["r-old", "r-t2", "r-new"]
    assert count(c, "evaluations") == 3


def test_newer_dispute_holds_and_an_older_receipt_cannot_clear_it(c, objects, w, exp):
    receipt(c, "r-pass", "t1", w["adapter"], verdict="PASS", created=1000.0)
    receipt(c, "r-disp", "t1", w["adapter"], verdict="ORACLE_DISPUTED", created=2000.0)
    receipt(c, "r-stale", "t1", w["adapter"], verdict="PASS", created=1500.0)
    ev(c, objects, exp, w["adapter"], "r-pass")
    ev(c, objects, exp, w["adapter"], "r-disp")
    assert records.disputed_tasks(c, exp) == ["t1"]
    with pytest.raises(LedgerError, match="older than the newest"):
        ev(c, objects, exp, w["adapter"], "r-stale")
    assert [r["receipt_id"] for r in records.newest_per_task(c, exp)] == ["r-disp"]


def test_newest_per_task_is_per_experiment(c, objects, w, exp):
    other = ledger.create(c, kind="lora", target="adapter:toy", code_commit=COMMIT, config_hash=w["config"],
                          base_model_hash=w["weights"], heldout_hash=w["heldout"])
    ledger.link(c, other, "output", "adapter", w["adapter"])
    receipt(c, "r-a", "t1", w["adapter"], verdict="ORACLE_DISPUTED", created=1000.0)
    receipt(c, "r-b", "t1", w["adapter"], verdict="PASS", created=2000.0)
    ev(c, objects, exp, w["adapter"], "r-a")
    ev(c, objects, other, w["adapter"], "r-b")
    assert records.disputed_tasks(c, exp) == ["t1"] and records.disputed_tasks(c, other) == []


# -- worker contributions --------------------------------------------------------------------------
def test_contribution_records_worker_lease_and_hashes(c, w, exp):
    row = records.add_contribution(c, exp, worker_id="pc-01", role="rollout", input_hash=w["shard"],
                                   output_hash=w["wout"], lease_id="lease-7.attempt-2", started=10.0,
                                   finished=25.5)
    assert (row["worker_id"], row["lease_id"], row["input_hash"], row["output_hash"], row["role"]) == (
        "pc-01", "lease-7.attempt-2", w["shard"], w["wout"], "rollout")
    assert (row["started"], row["finished"], row["receipt_id"]) == (10.0, 25.5, None)
    assert [dict(r) for r in records.contributions(c, exp)] == [dict(row)]
    assert events_of(c, "contribution") == [dict(row)]
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("UPDATE worker_contributions SET worker_id='pc-02'")


@pytest.mark.parametrize("kw, match", [
    (dict(worker_id=""), "worker_id"),
    (dict(worker_id="pc/01"), "worker_id"),
    (dict(role="score"), "role"),
    (dict(lease_id="lease 7"), "lease_id"),
    (dict(finished=5.0), "finish before"),
    (dict(started=float("nan")), "started"),
    (dict(input_hash="0" * 64), "input_hash"),
    (dict(output_hash="ADAPTER"), "output_hash"),
    (dict(receipt_id="r-missing"), "no such receipt"),
])
def test_bad_contributions_are_refused(c, w, exp, kw, match):
    args = dict(worker_id="pc-01", role="rollout", input_hash=w["shard"], started=10.0)
    args.update(kw)
    with pytest.raises(LedgerError, match=match):
        records.add_contribution(c, exp, **args)
    assert count(c, "worker_contributions") == 0


def test_contribution_output_must_be_that_workers_output(c, art, w, exp):
    with pytest.raises(LedgerError, match="worker-output"):
        records.add_contribution(c, exp, worker_id="pc-01", role="rollout", input_hash=w["shard"],
                                 output_hash=w["adapter"], started=1.0)
    with pytest.raises(LedgerError, match="not produced by worker:pc-02"):
        records.add_contribution(c, exp, worker_id="pc-02", role="rollout", input_hash=w["shard"],
                                 output_hash=w["wout"], started=1.0)
    with pytest.raises(LedgerError, match="no such experiment"):
        records.add_contribution(c, "exp-missing", worker_id="pc-01", role="rollout", input_hash=w["shard"],
                                 started=1.0)
    assert count(c, "worker_contributions") == 0


def test_a_contribution_is_advisory_and_never_reaches_a_verdict(c, objects, w, exp):
    # even with a coordinator receipt that PASSed, a contribution is no evidence for a decision
    receipt(c, "r-coord", "t1", w["wout"], verdict="PASS")
    row = records.add_contribution(c, exp, worker_id="pc-01", role="eval-run", input_hash=w["shard"],
                                   output_hash=w["wout"], started=1.0, finished=2.0, receipt_id="r-coord")
    assert row["receipt_id"] == "r-coord"
    assert records.newest_per_task(c, exp) == [] and records.evaluations(c, exp) == []
    assert records.disputed_tasks(c, exp) == []
    # the worker output is not an output link of the experiment, so its receipt cannot be cited
    with pytest.raises(LedgerError, match="not an output link"):
        ev(c, objects, exp, w["wout"], "r-coord")
    # and the promotion floor is not met by a contribution
    with pytest.raises(sqlite3.IntegrityError, match="promotion needs"):
        ledger.insert_row(c, "decisions", {
            "target": "adapter:toy", "action": "promote", "experiment_id": exp, "previous_id": None,
            "actor": "human:tester", "rule_result_json": "{}", "thresholds_json": "{}", "evidence_json": "[]",
            "chain_head": ledger.head(c), "overridden": 1, "note": None, "decided_at": time.time()},
            _writer=ledger._DECISION_WRITER)
    assert count(c, "decisions") == 0


def test_evaluation_code_never_reads_contributions():
    """Static: only the contribution functions of records.py name worker_contributions."""
    tree = ast.parse((SRC / "records.py").read_text(encoding="utf-8"))
    readers = {node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)
               and "worker_contributions" in ast.get_source_segment((SRC / "records.py").read_text(
                   encoding="utf-8"), node)}
    assert readers == {"add_contribution", "contributions"}
    assert "worker_contributions" not in records.NEWEST_PER_TASK_SQL


def test_experiments_import_nothing_from_providers_or_agent():
    for path in SRC.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [("." * node.level) + (node.module or "")] + [a.name for a in node.names]
            for name in names:
                assert "providers" not in name and "agent" not in name, (path.name, name)


def test_package_exports():
    assert experiments.add_evaluation is records.add_evaluation
    assert experiments.add_contribution is records.add_contribution
    assert experiments.newest_per_task is records.newest_per_task
