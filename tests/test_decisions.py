"""DL.1: decision log schema v11 and recorder (docs/DECISIONS.md sections 8 and 10). Invented data only."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from fractions import Fraction

import pytest

from hera import decisions as D
from hera.artifacts import gc, index
from hera.artifacts.store import LocalArtifactStore
from hera.store import db
from test_store import _DROP_V11, _DROP_V12, _V8_ROWS, _V9_EXTRA, _V11_TABLES, _V12_TABLES, _DROP_V15, _V15_TABLES

Q = {"id": "route.impl", "version": 1, "decision_type": "route.impl"}


@pytest.fixture
def c(tmp_path):
    conn = db.connect(tmp_path / "state.sqlite")
    yield conn
    conn.close()


@pytest.fixture
def objs(tmp_path):
    return LocalArtifactStore(tmp_path / "objects")


def args(**over):
    base = dict(decision_type="route.impl", subject="task:t1", task_id="t1", question=Q,
                policy_id="rules:route.impl/1", mode="rules", served_by="rules",
                context={"tier": "default", "attempts": 0, "versions": {"hera": "0.0", "schema": 11}},
                label="public", candidates=["default", "local"], filtered_out=[{"option": "bare", "reason": "arm"}],
                chosen="default", propensities={"default": Fraction(1)}, now=100.0)
    base.update(over)
    return base


def add_receipt(c, rid, task, verdict="PASS"):
    c.execute("INSERT INTO receipts(id,task_id,candidate_commit,checkset_hash,receipt_json,created_at) "
              "VALUES(?,?,?,?,?,?)", (rid, task, "c0ffee", "cs", "{}", 1.0))
    if verdict is not None:
        c.execute("INSERT INTO verdicts(receipt_id,verdict,reasons_json) VALUES(?,?,?)", (rid, verdict, "[]"))


def row_of(c, did):
    return tuple(c.execute("SELECT * FROM decision_log WHERE id=?", (did,)).fetchone())


def raw_log_insert(c, verb="INSERT", **over):
    row, _ = D.build_row(**args(**over))
    cols = list(row)
    c.execute(f"{verb} INTO decision_log({','.join(cols)}) VALUES({','.join('?' * len(cols))})",
              tuple(row[k] for k in cols))
    return row


# -- 1. migration ----------------------------------------------------------------------------------
_V10_EXTRA = [
    "INSERT INTO tool_packs(hash,name,kind,host,imported_at) VALUES('" + "a" * 64 + "','pack','command',NULL,3)",
    "INSERT INTO tool_pack_decisions(pack_hash,decision,decider,may_leave_machine,decided_at) "
    "VALUES('" + "a" * 64 + "','approved','human:alex',0,3)",
    "INSERT INTO attempt_tools(attempt_id,pack_hash,tool_name,offered,reason,recorded_at) "
    "VALUES('t-a1','" + "a" * 64 + "','lint',1,NULL,3)",
    "INSERT INTO tool_uses(task_id,attempt_id,turn_seq,call_index,execution,pack_hash,kind,outcome,duration_ms,"
    "n_args,result_bytes,truncated,result_artefact_id,created_at) "
    "VALUES('t','t-a1',1,0,1,'" + "a" * 64 + "','command','ok',5,0,0,0,'tool-result:x',3)",
]


def _tables(conn):
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}


def _schema(conn):
    return sorted(tuple(r) for r in conn.execute("SELECT type, name, sql FROM sqlite_master"))


def test_populated_v10_store_migrates_to_v11_with_every_old_row_intact(tmp_path):
    p = tmp_path / "v10.sqlite"
    conn = db.connect(p)
    conn.executescript(_DROP_V15 + _DROP_V12 + _DROP_V11 + "PRAGMA user_version=10;")          # step back to a genuine v10 store
    conn.close()
    raw = sqlite3.connect(p)
    raw.execute("PRAGMA foreign_keys=ON")
    assert not _V11_TABLES & _tables(raw)
    assert not raw.execute("SELECT name FROM sqlite_master WHERE name LIKE '%outcome%' "
                           "OR name LIKE 'decision_log%'").fetchall()
    for sql in [*_V8_ROWS.values(), *_V9_EXTRA, *_V10_EXTRA]:
        raw.execute(sql)
    raw.commit()
    tables = sorted(_tables(raw)) + ["sqlite_sequence"]
    before = {t: sorted(tuple(r) for r in raw.execute(f"SELECT * FROM {t}")) for t in tables}
    assert all(before[t] for t in tables)                               # every v10 table has a row
    raw.close()
    conn = db.connect(p)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 15 == db.SCHEMA_VERSION
    assert {t: sorted(tuple(r) for r in conn.execute(f"SELECT * FROM {t}")) for t in tables} == before
    assert _tables(conn) == set(tables[:-1]) | _V11_TABLES | _V12_TABLES | _V15_TABLES
    triggers = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
    assert {f"{t}_{g}" for t in _V11_TABLES for g in ("no_update", "no_delete", "no_replace")} <= triggers
    assert {"decision_log_chosen_is_candidate", "decision_log_propensity_keys",
            "decision_outcomes_need_receipt"} <= triggers
    schema = _schema(conn)
    conn.close()
    conn = db.connect(p)                                                 # a v11 store opened twice is unchanged
    assert _schema(conn) == schema
    assert {t: sorted(tuple(r) for r in conn.execute(f"SELECT * FROM {t}")) for t in tables} == before
    conn.close()


def test_fresh_store_is_v11_with_both_tables(c):
    assert c.execute("PRAGMA user_version").fetchone()[0] == 15
    assert [r[1] for r in c.execute("PRAGMA table_info(decision_log)")] == list(D._LOG_COLUMNS)
    assert [r[1] for r in c.execute("PRAGMA table_info(decision_outcomes)")] == ["id", *D._OUTCOME_COLUMNS]
    assert "decisions" in _tables(c)                                    # the v9 ledger table keeps its name
    fks = {(r[2], r[3], r[4], r[6]) for r in c.execute("PRAGMA foreign_key_list(decision_log)")}
    assert fks == {("artifacts", "context_artifact", "hash", "RESTRICT")}


# -- 2 and 3. append-only and no-replace -----------------------------------------------------------
def test_update_and_delete_raise_on_both_tables(c):
    did = D.record(c, **args())
    add_receipt(c, "r1", "t1")
    D.join_outcome(c, did, "r1", measured={"wall_ms": 10}, now=101.0)
    for sql in ("UPDATE decision_log SET chosen='local'", "UPDATE decision_log SET created_at=0",
                "DELETE FROM decision_log", "UPDATE decision_outcomes SET verdict='FAIL'",
                "UPDATE decision_outcomes SET measured_json='{}'", "DELETE FROM decision_outcomes"):
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            c.execute(sql)
    assert c.execute("SELECT count(*) FROM decision_log").fetchone()[0] == 1
    assert c.execute("SELECT count(*) FROM decision_outcomes").fetchone()[0] == 1


def test_insert_or_replace_on_an_existing_id_raises(c):
    did = D.record(c, **args())
    before = row_of(c, did)
    with pytest.raises(sqlite3.IntegrityError, match="never replaced"):
        raw_log_insert(c, "INSERT OR REPLACE", chosen="local", propensities={"local": 1})
    with pytest.raises(sqlite3.IntegrityError, match="never replaced"):   # same row bytes, still refused
        raw_log_insert(c, "INSERT OR REPLACE")
    assert row_of(c, did) == before
    add_receipt(c, "r1", "t1")
    oid = D.join_outcome(c, did, "r1", measured={"wall_ms": 10}, now=101.0)
    out = tuple(c.execute("SELECT * FROM decision_outcomes").fetchone())
    with pytest.raises(sqlite3.IntegrityError, match="never replaced"):
        c.execute("INSERT OR REPLACE INTO decision_outcomes(id,decision_id,receipt_id,verdict,measured_json,"
                  "label_source,joined_at) VALUES(?,?,?,?,?,?,?)", (oid, did, "r1", "PASS", "{}", "oracle", 2.0))
    add_receipt(c, "r2", "t1")
    with pytest.raises(sqlite3.IntegrityError, match="never replaced"):   # new id, same receipt pair
        c.execute("INSERT INTO decision_outcomes(decision_id,receipt_id,verdict,measured_json,label_source,"
                  "joined_at) VALUES(?,?,?,?,?,?)", (did, "r1", "PASS", "{}", "oracle", 2.0))
    assert tuple(c.execute("SELECT * FROM decision_outcomes").fetchone()) == out


def test_a_second_row_for_the_same_type_and_subject_raises(c):
    did = D.record(c, **args())
    assert D.record(c, **args()) == did                                 # identical row: same id, no new row
    with pytest.raises(D.DecisionLogError, match="different row"):
        D.record(c, **args(chosen="local", propensities={"local": 1}))
    with pytest.raises(D.DecisionLogError, match="different row"):
        D.record(c, **args(now=200.0))
    row, _ = D.build_row(**args())
    row["id"] = "dec-" + "f" * 32                                        # raw SQL under another id
    with pytest.raises(sqlite3.IntegrityError, match="never replaced"):
        c.execute(f"INSERT INTO decision_log({','.join(row)}) VALUES({','.join('?' * len(row))})", tuple(row.values()))
    assert c.execute("SELECT count(*) FROM decision_log").fetchone()[0] == 1
    assert D.record(c, **args(subject="task:t2")) != did                # another subject is another row


# -- 4. exact propensities -------------------------------------------------------------------------
@pytest.mark.parametrize("probs", [
    {"default": Fraction(999, 1000)},
    {"default": Fraction(1001, 1000)},
    {"default": Fraction(1, 2), "local": Fraction(499, 1000)},
    {"default": Fraction(1, 2), "local": Fraction(501, 1000)},
    {"default": Fraction(1), "bare": Fraction(0)},                       # key outside the candidates
    {"default": 1.0},                                                    # floats are never exact here
    {"default": True},
    {"default": Fraction(3, 2), "local": Fraction(-1, 2)},               # sums to 1 but outside [0, 1]
    {"default": "1/1"},
])
def test_inexact_or_foreign_propensities_are_refused(c, probs):
    with pytest.raises(D.DecisionLogError):
        D.record(c, **args(mode="canary", served_by="candidate", propensities=probs))
    assert c.execute("SELECT count(*) FROM decision_log").fetchone()[0] == 0


def test_exact_propensities_are_stored_as_fractions_for_every_candidate(c):
    third = Fraction(1, 3)
    did = D.record(c, **args(mode="canary", served_by="candidate", candidates=["default", "local", "edge"],
                             chosen="local", propensities={"default": third, "local": 2 * third}))
    stored = json.loads(c.execute("SELECT propensities_json FROM decision_log WHERE id=?", (did,)).fetchone()[0])
    assert stored == {"default": "1/3", "local": "2/3", "edge": "0/1"}
    assert sum(Fraction(v) for v in stored.values()) == 1
    ppm = {"default": Fraction(333_333, 1_000_000), "local": Fraction(666_667, 1_000_000)}
    assert D.record(c, **args(subject="task:t2", mode="promoted", served_by="candidate", propensities=ppm))


def test_rules_mode_needs_propensity_one_and_rules_service(c):
    half = {"default": Fraction(1, 2), "local": Fraction(1, 2)}
    with pytest.raises(D.DecisionLogError, match="propensity 1"):
        D.record(c, **args(propensities=half))
    with pytest.raises(D.DecisionLogError, match="served by the rules"):
        D.record(c, **args(mode="shadow", served_by="candidate"))
    with pytest.raises(D.DecisionLogError, match="propensity 0"):
        D.record(c, **args(mode="canary", chosen="local", propensities={"default": 1}))


def test_chosen_or_propensity_outside_the_candidates_is_refused_by_the_trigger_through_raw_sql(c):
    row, _ = D.build_row(**args())
    cols = list(row)
    sql = f"INSERT INTO decision_log({','.join(cols)}) VALUES({','.join('?' * len(cols))})"
    for over in ({"chosen": "bare"}, {"chosen": "defaul"},
                 {"propensities_json": json.dumps({"default": "1/1", "bare": "0/1"})},
                 {"candidates_json": "[]", "chosen": "default", "propensities_json": "{}"}):
        bad = {**row, **over}
        with pytest.raises(sqlite3.IntegrityError):
            c.execute(sql, tuple(bad[k] for k in cols))
    for over in ({"candidates_json": "not json"}, {"advice_json": "[1,"}, {"shadow_json": "{}"},
                 {"mode": "manual"}, {"served_by": "candidate"}, {"label": "secret"},
                 {"decision_type": "route"}, {"fallback_reason": "because"}, {"id": "dec-xyz"},
                 {"context_json": None}, {"context_artifact": row["state_hash"]}, {"state_hash": "ab"},
                 {"explored": 2}, {"question_version": "v1"}, {"question_version": 1.5}):
        bad = {**row, **over}
        with pytest.raises(sqlite3.DatabaseError):
            c.execute(sql, tuple(bad[k] for k in cols))
    assert c.execute("SELECT count(*) FROM decision_log").fetchone()[0] == 0
    c.execute(sql, tuple(row[k] for k in cols))                          # the untouched row is accepted
    assert c.execute("SELECT count(*) FROM decision_log").fetchone()[0] == 1


def test_recorder_refuses_malformed_rows_before_sql(c):
    for over in ({"chosen": "bare"}, {"candidates": []}, {"candidates": ["a", "a"]}, {"candidates": "default"},
                 {"filtered_out": [{"option": "default", "reason": "dup"}]},
                 {"filtered_out": [{"option": "bare", "reason": "x", "note": "extra"}]},
                 {"mode": "manual"}, {"fallback_reason": "because"}, {"decision_type": "route"},
                 {"decision_type": "route."}, {"subject": ""}, {"now": float("nan")}, {"now": None},
                 {"question": {"id": "pick.role", "version": 1, "decision_type": "pick.role"}},
                 {"question": {"id": "route.impl", "version": "1"}},
                 {"context": {"x": float("inf")}}, {"context": ["not", "a", "mapping"]},
                 {"advice": {"probs": {"default": "1/1"}, "scores_raw": {"default": 1.5}}},
                 {"advice": {"scores_raw": {"default": float("nan")}}},
                 {"shadow": [{"advice": {"scores_raw": {"local": True}}, "would_choose": "local"}]}):
        with pytest.raises(D.DecisionLogError):
            D.record(c, **args(**over))
    assert c.execute("SELECT count(*) FROM decision_log").fetchone()[0] == 0


def test_advice_and_shadow_are_logged_canonically(c):
    advice = {"probs": {"default": Fraction(1, 4), "local": Fraction(3, 4)}, "abstain": False,
              "abstain_reason": "x" * 500, "scores_raw": {"default": -1_200_000, "local": -300_000},
              "backend": "planted", "model_ref": None, "prompt_hash": "ab" * 32, "cost": {"tokens_in": 12}}
    did = D.record(c, **args(mode="canary", served_by="candidate", chosen="local",
                             propensities={"default": Fraction(1, 4), "local": Fraction(3, 4)}, advice=advice,
                             shadow=[{"advice": advice, "would_choose": "local"}], label="nonsense"))
    r = c.execute("SELECT advice_json, shadow_json, label FROM decision_log WHERE id=?", (did,)).fetchone()
    logged = json.loads(r[0])
    assert logged["probs"] == {"default": "1/4", "local": "3/4"} and len(logged["abstain_reason"]) == 200
    assert r[0] == json.dumps(logged, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    assert json.loads(r[1])[0]["would_choose"] == "local"
    assert r[2] == "sensitive"                                           # unknown class -> sensitive


# -- 5. oversized contexts -------------------------------------------------------------------------
def test_a_context_over_the_cap_is_a_config_artifact_named_by_the_state_hash(c, objs):
    big = {"items": ["é" * 10] * 600, "note": "invented"}                # ASCII-escaped: well over 16,384 bytes
    did = D.record(c, **args(context=big, label="proprietary"), store=objs)
    r = c.execute("SELECT state_hash, context_json, context_artifact FROM decision_log WHERE id=?", (did,)).fetchone()
    data = objs.get(r["context_artifact"])
    assert len(data) > D.CONTEXT_CAP and r["context_json"] is None
    assert r["context_artifact"] == r["state_hash"] == hashlib.sha256(data).hexdigest()
    assert json.loads(data) == big and data == D.canonical(big).encode("ascii")
    art = index.get(c, r["state_hash"])
    assert art["kind"] == "config" and art["label"] == "proprietary" and art["origin"] == D.CONTEXT_ORIGIN
    with pytest.raises(sqlite3.IntegrityError):                          # the log holds the artifact row
        c.execute("DELETE FROM artifacts WHERE hash=?", (r["state_hash"],))


def test_gc_apply_keeps_a_decision_context_artifact_and_does_not_error(c, objs):
    did = D.record(c, **args(context={"items": ["x" * 40] * 500}), store=objs)
    h = c.execute("SELECT context_artifact FROM decision_log WHERE id=?", (did,)).fetchone()[0]
    assert ("decision_log", "context_artifact") in index.REFERENCING_TABLES
    spare = objs.put(b"invented unreferenced config")
    index.record(c, objs, spare, kind="config", label="public", origin="local:test")
    plan = gc.plan(c, objs, now=time.time() + 10 * gc.GRACE_SECONDS)      # past the grace period
    assert h not in {cand.ident for cand in plan.candidates} and spare in {cand.ident for cand in plan.candidates}
    removed, skipped = gc.apply(c, plan)
    assert spare in {r.ident for r in removed} and not skipped
    assert index.get(c, h) is not None and objs.get(h) == D.canonical({"items": ["x" * 40] * 500}).encode("ascii")


def test_a_context_at_the_cap_stays_inline_and_an_oversized_one_needs_a_store(c):
    filler = D.CONTEXT_CAP - len(D.canonical({"f": ""}))
    at_cap = {"f": "x" * filler}
    assert len(D.canonical(at_cap)) == D.CONTEXT_CAP
    did = D.record(c, **args(context=at_cap))
    r = c.execute("SELECT state_hash, context_json, context_artifact FROM decision_log WHERE id=?", (did,)).fetchone()
    assert r["context_artifact"] is None
    assert r["state_hash"] == hashlib.sha256(r["context_json"].encode("ascii")).hexdigest()
    with pytest.raises(D.DecisionLogError, match="no artifact store"):
        D.record(c, **args(subject="task:t2", context={"f": "x" * (filler + 1)}))
    assert c.execute("SELECT count(*) FROM decision_log").fetchone()[0] == 1


# -- 6. join_outcome only takes an oracle receipt --------------------------------------------------
def test_join_outcome_accepts_only_an_oracle_receipt_for_the_decision_task(c):
    did = D.record(c, **args())
    add_receipt(c, "r-noverdict", "t1", verdict=None)
    add_receipt(c, "r-other", "t2")
    add_receipt(c, "r-ok", "t1", verdict="FAIL")
    for rid in ("made-up", "r-noverdict", "r-other", "", None):
        with pytest.raises(D.DecisionLogError):
            D.join_outcome(c, did, rid, measured={"wall_ms": 1}, now=101.0)
    with pytest.raises(D.DecisionLogError, match="no decision"):
        D.join_outcome(c, "dec-" + "0" * 32, "r-ok", measured={}, now=101.0)
    sql = ("INSERT INTO decision_outcomes(decision_id,receipt_id,verdict,measured_json,label_source,joined_at) "
           "VALUES(?,?,?,'{}','oracle',1)")
    for rid, verdict in (("made-up", "PASS"), ("r-noverdict", "PASS"), ("r-ok", "PASS"), ("r-other", "PASS")):
        with pytest.raises(sqlite3.IntegrityError):                      # the trigger, through raw SQL
            c.execute(sql, (did, rid, verdict))
    assert c.execute("SELECT count(*) FROM decision_outcomes").fetchone()[0] == 0
    oid = D.join_outcome(c, did, "r-ok", measured={"wall_ms": 7, "retries": 0}, reported={"wall_ms": 3}, now=101.0)
    r = c.execute("SELECT * FROM decision_outcomes WHERE id=?", (oid,)).fetchone()
    assert (r["verdict"], r["label_source"], r["reviewed_by"]) == ("FAIL", "oracle", None)   # copied, not passed
    assert json.loads(r["reported_json"]) == {"wall_ms": 3}
    assert D.join_outcome(c, did, "r-ok", measured={"wall_ms": 7, "retries": 0}, reported={"wall_ms": 3},
                          now=101.0) == oid                              # identical re-join: same id
    with pytest.raises(D.DecisionLogError, match="different row"):
        D.join_outcome(c, did, "r-ok", measured={"wall_ms": 8}, now=101.0)


def test_a_decision_without_a_task_takes_no_outcome(c):
    did = D.record(c, **args(task_id=None))
    add_receipt(c, "r1", "t1")
    with pytest.raises(D.DecisionLogError, match="another task"):
        D.join_outcome(c, did, "r1", measured={}, now=1.0)
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("INSERT INTO decision_outcomes(decision_id,receipt_id,verdict,measured_json,label_source,"
                  "joined_at) VALUES(?,?,'PASS','{}','oracle',1)", (did, "r1"))


def test_human_labels_need_a_human_reviewer(c):
    did = D.record(c, **args())
    add_receipt(c, "r1", "t1")
    for kw in ({"label_source": "human"}, {"label_source": "model"}, {"reviewed_by": "model:x"},
               {"reviewed_by": "human:"}):
        with pytest.raises(D.DecisionLogError):
            D.join_outcome(c, did, "r1", measured={}, now=1.0, **kw)
    assert D.join_outcome(c, did, "r1", measured={}, label_source="human", reviewed_by="human:alex", now=1.0)


def test_a_cited_receipt_and_verdict_cannot_change_but_an_identical_reinsert_is_ignored(c):
    did = D.record(c, **args())
    add_receipt(c, "r1", "t1")
    add_receipt(c, "r-free", "t1")
    D.join_outcome(c, did, "r1", measured={}, now=1.0)
    for sql in ("UPDATE verdicts SET verdict='FAIL' WHERE receipt_id='r1'", "DELETE FROM verdicts WHERE receipt_id='r1'",
                "UPDATE receipts SET task_id='t2' WHERE id='r1'", "DELETE FROM receipts WHERE id='r1'",
                "INSERT OR REPLACE INTO verdicts(receipt_id,verdict,reasons_json) VALUES('r1','FAIL','[]')",
                "INSERT OR REPLACE INTO receipts(id,task_id,receipt_json) VALUES('r1','t2','{}')"):
        with pytest.raises(sqlite3.IntegrityError):
            c.execute(sql)
    c.execute("INSERT OR IGNORE INTO verdicts(receipt_id,verdict,reasons_json) VALUES('r1','PASS','[]')")
    c.execute("INSERT OR IGNORE INTO receipts(id,task_id,receipt_json) VALUES('r1','t1','{}')")
    assert c.execute("SELECT verdict FROM verdicts WHERE receipt_id='r1'").fetchone()[0] == "PASS"
    c.execute("UPDATE verdicts SET verdict='FAIL' WHERE receipt_id='r-free'")   # uncited rows are untouched
    c.execute("DELETE FROM verdicts WHERE receipt_id='r-free'")


def test_a_same_task_insert_or_replace_of_a_cited_receipt_raises_and_leaves_it_unchanged(c):
    fk = [r for r in c.execute("PRAGMA foreign_key_list(decision_outcomes)") if r[3] == "receipt_id"][0]
    assert (fk[2], fk[4], fk[6]) == ("receipts", "id", "RESTRICT")
    did = D.record(c, **args())
    add_receipt(c, "r1", "t1")
    D.join_outcome(c, did, "r1", measured={}, now=1.0)
    before = tuple(c.execute("SELECT * FROM receipts WHERE id='r1'").fetchone())
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("INSERT OR REPLACE INTO receipts(id,task_id,candidate_commit,checkset_hash,receipt_json,"
                  "created_at) VALUES('r1','t1','badc0de','cs2','{\"swapped\":true}',9.0)")
    assert tuple(c.execute("SELECT * FROM receipts WHERE id='r1'").fetchone()) == before


# -- 7. no clock, replayable -----------------------------------------------------------------------
def test_record_and_join_read_no_clock_and_replay_byte_identically(tmp_path, monkeypatch):
    def no_clock(*a, **k):
        raise AssertionError("the recorder read a clock")
    rows = []
    for n in (1, 2):
        conn = db.connect(tmp_path / f"s{n}.sqlite")
        add_receipt(conn, "r1", "t1")
        with monkeypatch.context() as m:
            for name in ("time", "time_ns", "monotonic", "monotonic_ns", "perf_counter", "localtime", "gmtime"):
                m.setattr(time, name, no_clock)
            did = D.record(conn, **args())
            D.join_outcome(conn, did, "r1", measured={"wall_ms": 5}, now=101.0)
        rows.append((did, row_of(conn, did), tuple(conn.execute("SELECT * FROM decision_outcomes").fetchone())))
        conn.close()
    assert rows[0] == rows[1]
    assert rows[0][0] == D.decision_id("route.impl", "task:t1")
    expected = "dec-" + hashlib.sha256(b"hera-decision/1\0route.impl\0task:t1").hexdigest()[:32]
    assert rows[0][0] == expected and rows[0][1][4] == 100.0             # created_at is the caller's now


def test_the_recorder_module_imports_no_clock():
    import ast
    import inspect
    tree = ast.parse(inspect.getsource(D))
    names = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))
             for a in n.names} | {n.module.split(".")[0] for n in ast.walk(tree)
                                  if isinstance(n, ast.ImportFrom) and n.module}
    assert not names & {"time", "datetime", "random", "socket"}
