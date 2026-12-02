"""W2.1 experiment ledger: schema v9 and the store (docs/EXPERIMENTS.md sections 3, 4, 11). Invented data."""
import ast
import json
import sqlite3
import time
from pathlib import Path

import pytest

from hera.artifacts import LocalArtifactStore
from hera.artifacts import index
from hera.experiments import store as ledger
from hera.experiments.store import LedgerError
from hera.store import db

COMMIT = "ab" * 20
LEDGER_TABLES = ("experiments", "experiment_events", "experiment_artifacts", "worker_contributions",
                 "evaluations", "decisions")


@pytest.fixture
def c(tmp_path):
    conn = db.connect(tmp_path / "state.sqlite")
    yield conn
    conn.close()


@pytest.fixture
def art(tmp_path, c):
    objects = LocalArtifactStore(tmp_path / "artifacts")

    def make(kind, text):
        h = objects.put(f"invented {kind}: {text}\n".encode())
        index.record(c, objects, h, kind=kind, label="public", origin="local:test")
        return h
    return make


@pytest.fixture
def world(art):
    """One artifact of each kind an experiment row names."""
    return {"config": art("config", "lr=0.1"), "weights": art("weights", "toy-7b"),
            "dataset": art("dataset", "train rows"), "heldout": art("dataset", "heldout t1 t2"),
            "adapter": art("weights", "toy adapter")}


def lora(c, w, **kw):
    args = dict(kind="lora", target="adapter:toy", code_commit=COMMIT, config_hash=w["config"],
                base_model_hash=w["weights"], dataset_hash=w["dataset"], heldout_hash=w["heldout"])
    args.update(kw)
    return ledger.create(c, **args)


def raw_insert(c, **kw):
    row = dict(id="exp-raw", parent=None, kind="group", target=None, code_commit=COMMIT,
               config_hash=None, base_model_hash=None, dataset_hash=None, heldout_hash=None, created=time.time())
    row.update(kw)
    c.execute(f"INSERT INTO experiments({','.join(row)}) VALUES({','.join('?' * len(row))})", tuple(row.values()))


def add_receipt(c, rid, task, subject, verdict="PASS"):
    c.execute("INSERT INTO receipts(id,task_id,candidate_commit,checkset_hash,receipt_json,created_at,subject_hash)"
              " VALUES(?,?,?,?,?,?,?)", (rid, task, "c0ffee", "cs", "{}", 1.0, subject))
    if verdict is not None:
        c.execute("INSERT INTO verdicts(receipt_id,verdict,reasons_json) VALUES(?,?,?)", (rid, verdict, "[]"))


def evaluate(c, exp, subject, rid, task="t1", purpose="heldout"):
    return ledger.insert_row(c, "evaluations", {"experiment_id": exp, "subject_hash": subject, "purpose": purpose,
                                                "task_id": task, "receipt_id": rid, "at": time.time()})


# -- 1. migration ----------------------------------------------------------------------------------
def _drop_v9(conn, version):
    conn.executescript(
        "DROP TRIGGER receipts_subject_hash_insert_only; DROP TRIGGER summaries_no_replace; DROP TRIGGER summary_decisions_no_replace; DROP TRIGGER trajectories_no_replace; DROP TRIGGER teacher_reviews_no_replace; "
        "DROP TRIGGER receipts_referenced_no_update; DROP TRIGGER receipts_referenced_no_delete; "
        "DROP TRIGGER verdicts_referenced_no_update; DROP TRIGGER verdicts_referenced_no_delete; "
        "DROP TRIGGER verdicts_referenced_no_replace; "
        + "".join(f"DROP TABLE {t}; " for t in reversed(LEDGER_TABLES))
        + f"ALTER TABLE receipts DROP COLUMN subject_hash; PRAGMA user_version={version};")


def test_v8_db_with_rows_migrates_to_v9_intact(tmp_path, art):
    p = tmp_path / "state.sqlite"
    h = art("config", "kept")
    conn = db.connect(p)
    add = "INSERT INTO receipts(id,task_id,candidate_commit,checkset_hash,receipt_json,created_at) VALUES(?,?,?,?,?,?)"
    conn.execute(add, ("rc", "t", "c0ffee", "cs", "{}", 1.0))
    conn.execute("INSERT INTO verdicts(receipt_id,verdict,reasons_json) VALUES('rc','PASS','[]')")
    _drop_v9(conn, 8)
    conn.close()
    raw = sqlite3.connect(p)
    tables = [r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
    assert not set(LEDGER_TABLES) & set(tables)
    before = {t: sorted(tuple(r) for r in raw.execute(f"SELECT * FROM {t}")) for t in tables}
    cols = {t: [r[1] for r in raw.execute(f"PRAGMA table_info({t})")] for t in tables}
    raw.close()
    conn = db.connect(p)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 16 == db.SCHEMA_VERSION
    assert {t: sorted(tuple(r) for r in conn.execute(f"SELECT {','.join(cols[t])} FROM {t}")) for t in tables} == before
    assert conn.execute("SELECT hash FROM artifacts").fetchone()[0] == h
    assert conn.execute("SELECT count(*) FROM experiments").fetchone()[0] == 0
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    conn.close()
    db.connect(p).close()                                            # reopening does nothing further


def test_v6_db_migrates_through_v9(tmp_path):
    p = tmp_path / "v6.sqlite"
    conn = db.connect(p)
    _drop_v9(conn, 9)
    conn.executescript("DROP TRIGGER labels_artifact_mirror; DROP TRIGGER labels_artifact_mirror_update; "
                       "DROP TABLE artifact_pins; DROP TABLE artifacts; DROP TABLE artifact_label_raises; "
                       "DROP TABLE teacher_reviews; DROP TABLE trajectories; PRAGMA user_version=6;")
    conn.close()
    conn = db.connect(p)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 16
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"trajectories", "artifacts", *LEDGER_TABLES} <= names
    conn.close()


def test_fresh_db_is_v9(c):
    assert c.execute("PRAGMA user_version").fetchone()[0] == 16
    assert [r[1] for r in c.execute("PRAGMA table_info(experiments)")] == [
        "id", "parent", "kind", "target", "code_commit", "config_hash", "base_model_hash", "dataset_hash",
        "heldout_hash", "created"]
    assert [r[1] for r in c.execute("PRAGMA table_info(experiment_events)")] == [
        "seq", "experiment_id", "at", "type", "payload_json", "prev_hash", "this_hash"]
    assert [r[1] for r in c.execute("PRAGMA table_info(evaluations)")] == [
        "id", "experiment_id", "subject_hash", "purpose", "task_id", "receipt_id", "at"]


# -- 2. append-only ----------------------------------------------------------------------------------
def test_update_and_delete_on_ledger_tables_raise(c, world):
    e = lora(c, world)
    ledger.link(c, e, "output", "adapter", world["adapter"])
    ledger.append(c, e, "started")
    add_receipt(c, "r1", "t1", world["adapter"])
    evaluate(c, e, world["adapter"], "r1")
    ledger.insert_row(c, "worker_contributions", {"experiment_id": e, "worker_id": "pc1", "role": "train-shard",
                                                  "input_hash": world["dataset"], "started": 1.0})
    ledger.insert_row(c, "decisions", {
        "target": "adapter:toy", "action": "promote", "experiment_id": e, "actor": "human:alex",
        "rule_result_json": "{}", "thresholds_json": "{}", "evidence_json": "[1]", "chain_head": ledger.head(c),
        "overridden": 1, "decided_at": 1.0}, _writer=ledger._DECISION_WRITER)
    for table, col in (("experiments", "code_commit"), ("experiment_events", "type"), ("experiment_artifacts", "name"),
                       ("worker_contributions", "worker_id"), ("evaluations", "task_id"), ("decisions", "note")):
        assert c.execute(f"SELECT count(*) FROM {table}").fetchone()[0] >= 1
        with pytest.raises(sqlite3.IntegrityError, match="immutable|append-only"):
            c.execute(f"UPDATE {table} SET {col}={col}")
        with pytest.raises(sqlite3.IntegrityError, match="immutable|append-only"):
            c.execute(f"DELETE FROM {table}")
    assert ledger.verify(c) == (True, None)


# -- 3. parents ----------------------------------------------------------------------------------------
def test_self_parent_and_missing_parent_are_refused(c, world):
    with pytest.raises(sqlite3.IntegrityError):                        # CHECK (parent <> id)
        raw_insert(c, id="exp-self", parent="exp-self")
    with pytest.raises(sqlite3.IntegrityError):                        # foreign key
        raw_insert(c, id="exp-orphan", parent="exp-nope")
    with pytest.raises(LedgerError, match="no such parent"):
        lora(c, world, parent="exp-nope")
    g = ledger.create(c, kind="group", code_commit=COMMIT, config_hash=world["config"])
    child = lora(c, world, parent=g)
    assert ledger.get(c, child)["parent"] == g
    assert ledger.ancestors(c, child) == [child, g]


def test_chain_deeper_than_64_is_refused(c, world):
    parent = None
    for _ in range(ledger.MAX_DEPTH + 1):                          # root plus 64 descendants
        parent = ledger.create(c, kind="group", code_commit=COMMIT, config_hash=world["config"], parent=parent)
    assert len(ledger.ancestors(c, ledger.get(c, parent)["parent"])) == 64   # the deepest has 64 ancestors
    before = c.execute("SELECT count(*) FROM experiments").fetchone()[0]
    with pytest.raises(LedgerError, match="deeper than 64"):
        ledger.create(c, kind="group", code_commit=COMMIT, config_hash=world["config"], parent=parent)
    assert c.execute("SELECT count(*) FROM experiments").fetchone()[0] == before


def test_a_parent_cycle_is_refused(c, world):
    # rows never change, so a cycle can only exist if someone switched the guards off by hand
    c.execute("PRAGMA foreign_keys=OFF")
    raw_insert(c, id="exp-a", parent="exp-b", config_hash=world["config"])
    raw_insert(c, id="exp-b", parent="exp-a", config_hash=world["config"])
    c.execute("PRAGMA foreign_keys=ON")
    with pytest.raises(LedgerError, match="loops"):
        ledger.create(c, kind="group", code_commit=COMMIT, config_hash=world["config"], parent="exp-a")
    with pytest.raises(LedgerError, match="loops"):
        ledger.ancestors(c, "exp-a")


# -- 4. columns ----------------------------------------------------------------------------------------
def test_bad_columns_are_refused_by_the_store(c, world, art):
    bad = [dict(kind="training"), dict(target="adapter"), dict(target=None), dict(target=":x"),
           dict(code_commit="ab" * 19), dict(code_commit="AB" * 20), dict(code_commit="zz" * 20),
           dict(config_hash="0" * 63), dict(config_hash="F" * 64), dict(config_hash="f" * 64),   # unindexed
           dict(config_hash=world["weights"]),                                                    # wrong kind
           dict(base_model_hash=None), dict(heldout_hash=None), dict(heldout_hash=world["config"])]
    for kw in bad:
        with pytest.raises(LedgerError):
            lora(c, world, **kw)
    with pytest.raises(LedgerError, match="no base model"):
        ledger.create(c, kind="routing", target="routing:stage-a", code_commit=COMMIT, config_hash=world["config"],
                      base_model_hash=world["weights"], heldout_hash=world["heldout"])
    for kind in ledger.PROMOTABLE:
        with pytest.raises(LedgerError, match="held-out"):
            ledger.create(c, kind=kind, target="prompt:coder", code_commit=COMMIT, config_hash=world["config"],
                          base_model_hash=world["weights"] if kind in ledger.NEEDS_BASE_MODEL else None)
    assert c.execute("SELECT count(*) FROM experiments").fetchone()[0] == 0
    assert c.execute("SELECT count(*) FROM experiment_events").fetchone()[0] == 0
    ok = ledger.create(c, kind="routing", target="routing:stage-a", code_commit="cd" * 32,
                       config_hash=world["config"], dataset_hash=world["dataset"], heldout_hash=world["heldout"])
    assert ledger.get(c, ok)["kind"] == "routing"


def test_bad_columns_are_refused_by_the_schema(c, world):
    good = dict(kind="lora", target="adapter:toy", config_hash=world["config"], base_model_hash=world["weights"],
                heldout_hash=world["heldout"])
    bad = [dict(kind="training"), dict(target="adapter"), dict(target=None), dict(code_commit="ab" * 19),
           dict(code_commit="AB" * 20), dict(config_hash="0" * 63), dict(config_hash="f" * 64),
           dict(base_model_hash=None), dict(heldout_hash=None), dict(id="raw-1")]
    for i, kw in enumerate(bad):
        with pytest.raises(sqlite3.IntegrityError):
            raw_insert(c, **{**good, "id": f"exp-{i}", **kw})
    with pytest.raises(sqlite3.IntegrityError):
        raw_insert(c, id="exp-r", kind="routing", target="routing:a", config_hash=world["config"],
                   base_model_hash=world["weights"], heldout_hash=world["heldout"])
    raw_insert(c, **{**good, "id": "exp-good"})                       # the same row with good columns passes


def test_heldout_indexed_after_created_is_refused(c, world):
    late = "e" * 64
    c.execute("INSERT INTO artifacts(hash,kind,size,created,label,origin) VALUES(?,?,?,?,?,?)",
              (late, "dataset", 1, time.time() + 3600, "public", "local:test"))
    with pytest.raises(LedgerError, match="indexed after"):
        lora(c, world, heldout_hash=late)
    with pytest.raises(sqlite3.IntegrityError, match="indexed after"):
        raw_insert(c, id="exp-late", kind="lora", target="adapter:toy", config_hash=world["config"],
                   base_model_hash=world["weights"], heldout_hash=late)
    assert c.execute("SELECT count(*) FROM experiments").fetchone()[0] == 0


def test_links(c, world):
    e = lora(c, world)
    ledger.link(c, e, "input", "train-split", world["dataset"])
    ledger.link(c, e, "output", "adapter", world["adapter"])
    other = lora(c, world)
    ledger.link(c, other, "output", "adapter", world["adapter"])     # deterministic rerun: two producers
    assert [(r["role"], r["name"]) for r in ledger.links(c, e)] == [("input", "train-split"), ("output", "adapter")]
    assert [r["hash"] for r in ledger.links(c, e, "output")] == [world["adapter"]]
    for args in (("both", "adapter", world["adapter"]), ("output", "Adapter", world["adapter"]),
                 ("output", "a/b", world["adapter"]), ("output", "", world["adapter"]),
                 ("output", "adapter", "f" * 64)):
        with pytest.raises(LedgerError):
            ledger.link(c, e, *args)
    with pytest.raises(LedgerError, match="no such experiment"):
        ledger.link(c, "exp-nope", "output", "adapter", world["adapter"])
    with pytest.raises(sqlite3.IntegrityError):                         # primary key
        ledger.link(c, e, "output", "adapter", world["adapter"])
    assert ledger.verify(c) == (True, None)


# -- 5. events and the chain -------------------------------------------------------------------------
def test_every_row_writes_its_event_in_the_same_transaction(c, world):
    e = lora(c, world)
    ev = ledger.events(c, e)
    assert [x["type"] for x in ev] == ["created"]
    assert json.loads(ev[0]["payload_json"]) == dict(ledger.get(c, e))
    assert ev[0]["prev_hash"] == ledger.GENESIS
    ledger.link(c, e, "output", "adapter", world["adapter"])
    assert [x["type"] for x in ledger.events(c, e)] == ["created", "linked"]
    assert json.loads(ledger.events(c, e)[-1]["payload_json"])["hash"] == world["adapter"]
    assert ledger.events(c, e)[1]["prev_hash"] == ev[0]["this_hash"]
    assert ledger.head(c) == ledger.events(c, e)[-1]["this_hash"]


def test_a_failed_event_write_leaves_no_row(c, world, monkeypatch):
    e = lora(c, world)

    def boom(*a, **k):
        raise RuntimeError("invented failure")
    monkeypatch.setattr(ledger, "_write_event", boom)
    with pytest.raises(RuntimeError):
        lora(c, world)
    with pytest.raises(RuntimeError):
        ledger.link(c, e, "output", "adapter", world["adapter"])
    assert c.execute("SELECT count(*) FROM experiments").fetchone()[0] == 1
    assert c.execute("SELECT count(*) FROM experiment_artifacts").fetchone()[0] == 0
    assert not c.in_transaction
    monkeypatch.undo()
    # a caller's open transaction is kept: the ledger uses a savepoint inside it
    c.execute("BEGIN IMMEDIATE")
    monkeypatch.setattr(ledger, "_write_event", boom)
    with pytest.raises(RuntimeError):
        ledger.link(c, e, "output", "adapter", world["adapter"])
    assert c.in_transaction
    c.execute("COMMIT")
    assert c.execute("SELECT count(*) FROM experiment_artifacts").fetchone()[0] == 0


def test_a_refused_row_writes_no_event(c, world):
    with pytest.raises(sqlite3.IntegrityError):
        ledger.insert_row(c, "experiments", {"id": "exp-x", "kind": "bogus", "code_commit": COMMIT,
                                             "config_hash": world["config"], "created": 1.0})
    with pytest.raises(LedgerError):
        ledger.insert_row(c, "receipts", {"id": "x"})
    assert c.execute("SELECT count(*) FROM experiment_events").fetchone()[0] == 0


def test_free_events(c, world):
    e = lora(c, world)
    ledger.append(c, e, "started")
    for step, loss in enumerate((2.5, 1.75, 1)):
        ledger.append(c, e, "metric", {"step": step, "name": "loss", "value": loss})
    ledger.append(c, e, "checkpoint", {"step": 2, "hash": world["adapter"]})
    ledger.append(c, e, "finished", {})
    assert [x["type"] for x in ledger.events(c, e)] == ["created", "started", "metric", "metric", "metric",
                                                         "checkpoint", "finished"]
    for type_, payload in (("created", {}), ("linked", {}), ("evaluation", {}), ("decision", {}),
                           ("contribution", {}), ("progress", {}),
                           ("metric", {"step": 1, "name": "loss"}), ("metric", {"step": -1, "name": "l", "value": 1}),
                           ("metric", {"step": 1, "name": "loss", "value": float("nan")}),
                           ("metric", {"step": True, "name": "loss", "value": 1}),
                           ("note", {"path": "src/secret.py"}), ("note", {"text": "line one\nline two"}),
                           ("note", {"blob": "x" * 300}), ("note", {"n": [1.0] * 2000}), ("note", "text")):
        with pytest.raises(LedgerError):
            ledger.append(c, e, type_, payload)
    with pytest.raises(LedgerError, match="no such experiment"):
        ledger.append(c, "exp-nope", "started")
    with pytest.raises(sqlite3.IntegrityError):                     # the 4 KiB limit is in the schema too
        c.execute("INSERT INTO experiment_events(experiment_id,at,type,payload_json,prev_hash,this_hash) "
                  "VALUES(?,1,'note',?,?,?)", (e, "x" * 4097, "0" * 64, "0" * 64))
    assert ledger.verify(c) == (True, None)


def test_verify_detects_an_edited_event(c, world):
    assert ledger.verify(c) == (True, None)                        # empty chain
    e = lora(c, world)
    ledger.append(c, e, "started")
    ledger.append(c, e, "metric", {"step": 0, "name": "loss", "value": 2.0})
    ledger.append(c, e, "finished")
    assert ledger.verify(c) == (True, None)
    target = ledger.events(c, e)[2]["seq"]
    c.execute("DROP TRIGGER experiment_events_no_update")
    c.execute("UPDATE experiment_events SET payload_json=? WHERE seq=?",
              ('{"name":"loss","step":0,"value":0.5}', target))
    assert ledger.verify(c) == (False, target)


def test_verify_detects_an_edited_experiment_row(c, world, art):
    first = lora(c, world)
    second = lora(c, world)
    ledger.link(c, second, "output", "adapter", world["adapter"])
    assert ledger.verify(c) == (True, None)
    created = [x["seq"] for x in ledger.events(c, second) if x["type"] == "created"][0]
    c.execute("DROP TRIGGER experiments_no_update")
    c.execute("UPDATE experiments SET code_commit=? WHERE id=?", ("cd" * 20, second))
    assert ledger.verify(c) == (False, created)
    c.execute("UPDATE experiments SET code_commit=? WHERE id=?", (COMMIT, second))
    assert ledger.verify(c) == (True, None)                         # restored row matches again
    assert first != second


def test_verify_detects_an_edited_link_and_a_row_without_event(c, world):
    e = lora(c, world)
    ledger.link(c, e, "output", "adapter", world["adapter"])
    linked = ledger.events(c, e)[-1]["seq"]
    c.execute("DROP TRIGGER experiment_artifacts_no_update")
    c.execute("UPDATE experiment_artifacts SET at=at+1")
    assert ledger.verify(c) == (False, linked)
    c.execute("UPDATE experiment_artifacts SET at=at-1")
    assert ledger.verify(c) == (True, None)
    c.execute("INSERT INTO experiment_artifacts(experiment_id,role,name,hash,at) VALUES(?,?,?,?,?)",
              (e, "input", "train-split", world["dataset"], 1.0))     # written behind the store's back
    assert ledger.verify(c) == (False, None)


# -- oracle rows cited by the ledger --------------------------------------------------------------------
def test_evaluation_needs_a_matching_receipt(c, world):
    e = lora(c, world)
    add_receipt(c, "r-ok", "t1", world["adapter"])
    add_receipt(c, "r-other-subject", "t1", world["weights"])
    add_receipt(c, "r-no-verdict", "t1", world["adapter"], verdict=None)
    add_receipt(c, "r-other-task", "t2", world["adapter"])
    add_receipt(c, "r-unbound", "t1", None)
    for rid in ("r-missing", "r-other-subject", "r-no-verdict", "r-other-task", "r-unbound"):
        with pytest.raises(sqlite3.IntegrityError, match="oracle receipt"):
            evaluate(c, e, world["adapter"], rid)
    row = evaluate(c, e, world["adapter"], "r-ok")
    assert row["receipt_id"] == "r-ok"
    assert c.execute("SELECT count(*) FROM experiment_events WHERE type='evaluation'").fetchone()[0] == 1
    assert ledger.verify(c) == (True, None)


def test_cited_receipts_and_verdicts_are_immutable_uncited_ones_are_not(c, world):
    e = lora(c, world)
    add_receipt(c, "r-cited", "t1", world["adapter"])
    add_receipt(c, "r-free", "t1", world["adapter"])
    evaluate(c, e, world["adapter"], "r-cited")
    with pytest.raises(sqlite3.IntegrityError, match="cited"):
        c.execute("UPDATE receipts SET receipt_json='{\"x\":1}' WHERE id='r-cited'")
    with pytest.raises(sqlite3.IntegrityError, match="cited"):
        c.execute("DELETE FROM receipts WHERE id='r-cited'")
    with pytest.raises(sqlite3.IntegrityError, match="cited"):
        c.execute("UPDATE verdicts SET verdict='FAIL' WHERE receipt_id='r-cited'")
    with pytest.raises(sqlite3.IntegrityError, match="cited"):
        c.execute("DELETE FROM verdicts WHERE receipt_id='r-cited'")
    with pytest.raises(sqlite3.IntegrityError, match="cited"):
        c.execute("UPDATE verdicts SET receipt_id='r-cited' WHERE receipt_id='r-free'")
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("INSERT OR REPLACE INTO verdicts(receipt_id,verdict,reasons_json) VALUES('r-cited','FAIL','[]')")
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("INSERT OR REPLACE INTO receipts(id,task_id,receipt_json) VALUES('r-cited','t1','{}')")
    # the oracle's own write is INSERT OR IGNORE: unchanged on a cited receipt
    c.execute("INSERT OR IGNORE INTO receipts(id,task_id,receipt_json) VALUES('r-cited','t1','{\"later\":1}')")
    assert c.execute("SELECT verdict FROM verdicts WHERE receipt_id='r-cited'").fetchone()[0] == "PASS"
    assert c.execute("SELECT receipt_json FROM receipts WHERE id='r-cited'").fetchone()[0] == "{}"
    # uncited rows behave as before
    c.execute("UPDATE receipts SET receipt_json='{\"x\":1}' WHERE id='r-free'")
    c.execute("UPDATE verdicts SET verdict='FAIL' WHERE receipt_id='r-free'")
    c.execute("DELETE FROM verdicts WHERE receipt_id='r-free'")
    c.execute("DELETE FROM receipts WHERE id='r-free'")
    add_receipt(c, "r-new", "t3", None)                             # an uncited receipt can still be inserted
    assert c.execute("SELECT count(*) FROM receipts").fetchone()[0] == 2


# -- no INSERT OR REPLACE over an existing key --------------------------------------------------------
def _populate(c, world):
    """One row in each of the ten append-only tables."""
    e = lora(c, world)
    ledger.link(c, e, "output", "adapter", world["adapter"])
    ledger.append(c, e, "started")
    add_receipt(c, "r1", "t1", world["adapter"])
    evaluate(c, e, world["adapter"], "r1")
    ledger.insert_row(c, "worker_contributions", {"experiment_id": e, "worker_id": "pc1", "role": "rollout",
                                                  "input_hash": world["dataset"], "started": 1.0})
    ledger.insert_row(c, "decisions", {
        "target": "adapter:toy", "action": "promote", "experiment_id": e, "actor": "human:alex",
        "rule_result_json": "{}", "thresholds_json": "{}", "evidence_json": "[1]", "chain_head": ledger.head(c),
        "overridden": 1, "decided_at": 1.0}, _writer=ledger._DECISION_WRITER)
    c.execute("INSERT INTO summaries(hash,task_id,summary_json,created_at) VALUES('s','t','{}',1)")
    c.execute("INSERT INTO summary_decisions(summary_hash,decision,decider,may_leave_machine,decided_at) "
              "VALUES('s','approved','human:a',0,1)")
    c.execute("INSERT INTO attempts(id,task_id,seq,status) VALUES('t-a1','t',1,'submitted')")
    c.execute("INSERT INTO trajectories(attempt_id,task_id,receipt_id,repo_class,steps_json,steps_sha256,"
              "created_at) VALUES('t-a1','t','r1','public','[]','sha',1)")
    c.execute("INSERT INTO teacher_reviews(task_id,attempt_id,action,rung,outcome,text,created_at)"
              " VALUES('t','t-a1','diagnose',3,'ok','invented review',1)")
    return e


def _dump(c, table):
    return sorted(tuple(r) for r in c.execute(f"SELECT * FROM {table}"))


REPLACE_CASES = [  # (table, column changed, column dropped so the key is a UNIQUE one, not the primary key)
    ("experiments", "created", None), ("experiment_events", "at", None), ("experiment_artifacts", "at", None),
    ("worker_contributions", "started", None), ("evaluations", "at", None),
    ("evaluations", "at", "id"),                                           # same UNIQUE triple, new id
    ("decisions", "note", None), ("summaries", "summary_json", None), ("summary_decisions", "note", None),
    ("trajectories", "created_at", None), ("trajectories", "created_at", "id"),   # same attempt_id, new id
    ("teacher_reviews", "created_at", None)]


@pytest.mark.parametrize("table,col,drop", REPLACE_CASES)
def test_insert_or_replace_over_an_existing_key_is_refused(c, world, table, col, drop):
    _populate(c, world)
    before = {t: _dump(c, t) for t in (table, "experiment_events")}
    row = dict(c.execute(f"SELECT * FROM {table} ORDER BY rowid LIMIT 1").fetchone())
    value = row[col]
    row[col] = "changed" if value is None else value + 1 if isinstance(value, (int, float)) else value + " "
    if drop:
        del row[drop]
    for verb in ("INSERT OR REPLACE", "INSERT"):
        with pytest.raises(sqlite3.IntegrityError, match="never replaced"):
            c.execute(f"{verb} INTO {table}({','.join(row)}) VALUES({','.join('?' * len(row))})",
                      tuple(row.values()))
    assert {t: _dump(c, t) for t in before} == before                 # the row is intact
    assert ledger.verify(c) == (True, None)


def test_an_event_replaced_by_seq_is_refused_so_verify_is_not_fooled(c, world):
    e = lora(c, world)
    ledger.append(c, e, "metric", {"step": 0, "name": "loss", "value": 2.0})
    ledger.append(c, e, "finished")
    ev = ledger.events(c, e)
    forged = '{"name":"loss","step":0,"value":0.1}'
    this = ledger._digest(ev[1]["prev_hash"], ev[1]["at"], e, "metric", forged)
    with pytest.raises(sqlite3.IntegrityError, match="never replaced"):
        c.execute("INSERT OR REPLACE INTO experiment_events(seq,experiment_id,at,type,payload_json,prev_hash,this_hash)"
                  " VALUES(?,?,?,?,?,?,?)", (ev[1]["seq"], e, ev[1]["at"], "metric", forged, ev[1]["prev_hash"], this))
    assert [tuple(r) for r in ledger.events(c, e)] == [tuple(r) for r in ev]
    assert ledger.verify(c) == (True, None)


def test_a_summary_reimport_of_the_same_content_is_still_ignored(c):
    c.execute("INSERT INTO summaries(hash,task_id,summary_json,created_at) VALUES('s','t','{}',1)")
    c.execute("INSERT OR IGNORE INTO summaries(hash,task_id,summary_json,created_at) VALUES('s','t','{}',2)")
    c.execute("INSERT OR REPLACE INTO summaries(hash,task_id,summary_json,created_at) VALUES('s','t','{}',3)")
    assert _dump(c, "summaries") == [("s", "t", "{}", 1.0)]


def test_receipt_subject_hash_is_set_on_insert_only(c, world):
    add_receipt(c, "r-bound", "t1", world["adapter"])
    add_receipt(c, "r-unbound", "t1", None)
    for rid, value in (("r-bound", world["weights"]), ("r-bound", None), ("r-unbound", world["adapter"])):
        with pytest.raises(sqlite3.IntegrityError, match="insert only"):
            c.execute("UPDATE receipts SET subject_hash=? WHERE id=?", (value, rid))
    assert c.execute("SELECT subject_hash FROM receipts WHERE id='r-bound'").fetchone()[0] == world["adapter"]
    c.execute("UPDATE receipts SET receipt_json='{\"x\":1}' WHERE id='r-unbound'")    # other columns as before


# -- decision floors (schema only; the recorder is W2.3) -------------------------------------------------
def test_decision_floors(c, world):
    e = lora(c, world)

    def decide(action, exp=e, target="adapter:toy"):
        return ledger.insert_row(c, "decisions", {
            "target": target, "action": action, "experiment_id": exp, "actor": "human:alex",
            "rule_result_json": "{}", "thresholds_json": "{}", "evidence_json": "[]",
            "chain_head": ledger.head(c), "overridden": 1, "decided_at": 1.0}, _writer=ledger._DECISION_WRITER)
    with pytest.raises(sqlite3.IntegrityError, match="promotion needs"):
        decide("promote")                                             # no output link, no evaluation
    ledger.link(c, e, "output", "adapter", world["adapter"])
    add_receipt(c, "r-fail", "t1", world["adapter"], verdict="FAIL")
    evaluate(c, e, world["adapter"], "r-fail")
    with pytest.raises(sqlite3.IntegrityError, match="promotion needs"):
        decide("promote")                                             # no passed held-out evaluation
    with pytest.raises(sqlite3.IntegrityError, match="never promoted"):
        decide("rollback")
    add_receipt(c, "r-pass", "t2", world["adapter"])
    evaluate(c, e, world["adapter"], "r-pass", task="t2")
    with pytest.raises(sqlite3.IntegrityError, match="target"):
        decide("promote", target="adapter:other")
    decide("promote")
    decide("rollback")
    for actor in ("alex", "human:", "model:x"):
        with pytest.raises(sqlite3.IntegrityError):
            ledger.insert_row(c, "decisions", {
                "target": "adapter:toy", "action": "rollback", "experiment_id": e, "actor": actor,
                "rule_result_json": "{}", "thresholds_json": "{}", "evidence_json": "[]",
                "chain_head": ledger.head(c), "overridden": 0, "decided_at": 1.0}, _writer=ledger._DECISION_WRITER)
    assert ledger.verify(c) == (True, None)


# -- 6. gc roots -------------------------------------------------------------------------------------
def test_every_ledger_artifact_column_is_a_gc_root(c, world, art):
    fks = {(t, fk[3]) for t in LEDGER_TABLES for fk in c.execute(f"PRAGMA foreign_key_list({t})")
           if fk[2] == "artifacts"}
    assert set(index.REFERENCING_TABLES) - {("tool_packs", "hash"), ("decision_log", "context_artifact"), ("job_results", "output_manifest_hash")} - {p for p in index.REFERENCING_TABLES if p[0].startswith("dacp_")} == fks and len(fks) == 8   # TP.2 adds the tool-pack root
    for t, col in fks:
        fk = [f for f in c.execute(f"PRAGMA foreign_key_list({t})") if f[3] == col][0]
        assert (fk[4], fk[6]) == ("hash", "RESTRICT")
    out, inp = art("worker-output", "shard 0"), art("dataset", "shard input")
    e = lora(c, world)
    ledger.link(c, e, "output", "adapter", world["adapter"])
    ledger.insert_row(c, "worker_contributions", {"experiment_id": e, "worker_id": "pc1", "role": "train-shard",
                                                  "input_hash": inp, "output_hash": out, "started": 1.0})
    add_receipt(c, "r1", "t1", world["adapter"])
    evaluate(c, e, world["adapter"], "r1")
    spare = art("config", "unreferenced")
    roots = set()
    for table, col in index.REFERENCING_TABLES:                     # what gc treats as live
        roots |= {r[0] for r in c.execute(f"SELECT {col} FROM {table} WHERE {col} IS NOT NULL")}
    assert roots == set(world.values()) | {out, inp}
    assert spare not in roots
    for h in roots:
        with pytest.raises(sqlite3.IntegrityError):
            c.execute("DELETE FROM artifacts WHERE hash=?", (h,))
    c.execute("DELETE FROM artifacts WHERE hash=?", (spare,))         # an unreferenced row still can go
    assert ledger.verify(c) == (True, None)


# -- authority rule 5 -------------------------------------------------------------------------------
def test_experiments_imports_nothing_from_providers_or_agent():
    pkg = Path(ledger.__file__).parent
    files = sorted(pkg.rglob("*.py"))
    assert files
    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                base = ("." * node.level) + (node.module or "")
                names = [base] + [f"{base}.{a.name}" for a in node.names]
            for name in names:
                parts = name.replace("..", ".").strip(".").split(".")
                assert "providers" not in parts and "agent" not in parts, f"{path.name} imports {name}"
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "__import__":
                pytest.fail(f"{path.name} uses __import__")
