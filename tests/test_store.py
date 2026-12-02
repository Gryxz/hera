from hera.store import db


def test_schema_creates_and_is_idempotent(tmp_path):
    p = tmp_path / "state.sqlite"
    c = db.connect(p)
    assert c.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    names = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"tasks", "model_calls", "transmissions", "grants", "receipts", "verdicts"} <= names
    c.close()
    db.connect(p).close()                       # reopening must not fail or re-create


def test_newer_schema_is_refused(tmp_path):
    import pytest
    p = tmp_path / "s.sqlite"
    c = db.connect(p)
    c.execute("PRAGMA user_version=99")
    c.close()
    with pytest.raises(RuntimeError):
        db.connect(p)


def test_v1_store_migrates_to_v2(tmp_path):
    import sqlite3
    from importlib import resources
    p = tmp_path / "old.sqlite"
    raw = sqlite3.connect(p)
    raw.executescript(resources.files("hera.store").joinpath("schema.sql").read_text(encoding="utf-8"))
    raw.execute("INSERT INTO grants(id,content_hashes_json,destinations_json,purpose,expires_at,created_at)"
                " VALUES('g','[]','[]','x',1,1)")
    raw.execute("PRAGMA user_version=1")
    raw.commit(); raw.close()
    c = db.connect(p)
    assert c.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION   # now 4; see the later tests
    assert c.execute("SELECT declassified FROM grants WHERE id='g'").fetchone()[0] == 0


def test_v2_store_migrates_to_v3_and_gets_disputes_table(tmp_path):
    import sqlite3
    from importlib import resources
    p = tmp_path / "v2.sqlite"
    raw = sqlite3.connect(p)
    raw.executescript(resources.files("hera.store").joinpath("schema.sql").read_text(encoding="utf-8"))
    raw.execute("ALTER TABLE grants ADD COLUMN declassified INTEGER NOT NULL DEFAULT 0")
    raw.execute("INSERT INTO requirements(id,task_id,text,created_at) VALUES('t:R-1','t','x',1)")
    raw.execute("PRAGMA user_version=2")
    raw.commit()
    assert not raw.execute("SELECT name FROM sqlite_master WHERE name='disputes'").fetchall()
    raw.close()
    c = db.connect(p)
    assert c.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION       # connect() migrates all the way up (v4 since S8a)
    cols = [r[1] for r in c.execute("PRAGMA table_info(disputes)")]
    assert cols == ["id", "task_id", "checkset_hash", "check_id", "requirement_id", "argument", "status",
                    "outcome", "resolver", "new_checkset_hash", "opened_at", "resolved_at"]
    assert c.execute("SELECT text FROM requirements WHERE id='t:R-1'").fetchone()[0] == "x"   # data kept
    c.close()
    db.connect(p).close()                      # reopening does nothing further


def test_v3_store_migrates_to_v4_and_gets_attempts_and_turns(tmp_path):
    import sqlite3
    p = tmp_path / "v3.sqlite"
    c = db.connect(p)
    c.execute("INSERT INTO requirements(id,task_id,text,created_at) VALUES('t:R-1','t','x',1)")
    # step back to a genuine v3 store: drop the v4 tables and reset the version
    c.executescript("DROP TABLE attempts; DROP TABLE turns; PRAGMA user_version=3;")
    c.close()
    raw = sqlite3.connect(p)
    assert not raw.execute("SELECT name FROM sqlite_master WHERE name IN ('attempts','turns')").fetchall()
    raw.close()
    c = db.connect(p)
    assert c.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION      # connect() migrates all the way up
    assert [r[1] for r in c.execute("PRAGMA table_info(attempts)")] == [
        "id", "task_id", "seq", "tier", "provider", "model_id", "candidate", "status", "base_commit",
        "final_commit", "summary", "declared_scope_json", "twin_pattern", "started_at", "ended_at"]
    assert [r[1] for r in c.execute("PRAGMA table_info(turns)")] == [
        "attempt_id", "seq", "request_sha256", "reply_json", "tool_results_json", "checkpoint_commit",
        "usd", "created_at"]
    assert c.execute("SELECT text FROM requirements WHERE id='t:R-1'").fetchone()[0] == "x"
    c.execute("INSERT INTO attempts(id,task_id,seq,status) VALUES('a','t',1,'running')")
    import pytest
    with pytest.raises(sqlite3.IntegrityError):          # UNIQUE(task_id, seq)
        c.execute("INSERT INTO attempts(id,task_id,seq,status) VALUES('b','t',1,'running')")
    c.close()
    db.connect(p).close()                                 # reopening does nothing further


def test_v4_store_migrates_to_v5_and_gets_task_events(tmp_path):
    import sqlite3
    import pytest
    p = tmp_path / "v4.sqlite"
    c = db.connect(p)
    c.execute("INSERT INTO requirements(id,task_id,text,created_at) VALUES('t:R-1','t','x',1)")
    c.execute("INSERT INTO attempts(id,task_id,seq,status) VALUES('t-a1','t',1,'submitted')")
    c.executescript("DROP TABLE task_events; PRAGMA user_version=4;")      # step back to a genuine v4 store
    c.close()
    raw = sqlite3.connect(p)
    assert not raw.execute("SELECT name FROM sqlite_master WHERE name='task_events'").fetchall()
    raw.close()
    c = db.connect(p)
    assert c.execute("PRAGMA user_version").fetchone()[0] == 16 == db.SCHEMA_VERSION    # connect() migrates all the way up
    assert [r[1] for r in c.execute("PRAGMA table_info(task_events)")] == [
        "task_id", "seq", "at", "kind", "detail_json"]
    assert c.execute("SELECT text FROM requirements WHERE id='t:R-1'").fetchone()[0] == "x"     # data kept
    assert c.execute("SELECT status FROM attempts WHERE id='t-a1'").fetchone()[0] == "submitted"
    c.execute("INSERT INTO task_events(task_id,seq,at,kind,detail_json) VALUES('t',1,1.0,'routing','{}')")
    with pytest.raises(sqlite3.IntegrityError):                  # PRIMARY KEY(task_id, seq)
        c.execute("INSERT INTO task_events(task_id,seq,at,kind,detail_json) VALUES('t',1,2.0,'stopped','{}')")
    with pytest.raises(sqlite3.IntegrityError):                  # kind is required
        c.execute("INSERT INTO task_events(task_id,seq,at,kind,detail_json) VALUES('t',2,2.0,NULL,'{}')")
    c.close()
    db.connect(p).close()                                         # reopening does nothing further


def test_v5_store_migrates_to_v6_and_gets_summaries_and_the_checkset_column(tmp_path):
    import sqlite3
    import pytest
    p = tmp_path / "v5.sqlite"
    c = db.connect(p)
    c.execute("INSERT INTO checksets(hash,task_id,runner_cmd,manifest_json,frozen_at) VALUES('h1','t','pytest','{}',1)")
    # step back to a genuine v5 store: no summary tables (their triggers go with them), no checksets.summary_hash
    c.executescript("DROP TABLE summary_decisions; DROP TABLE summaries; "
                    "ALTER TABLE checksets DROP COLUMN summary_hash; PRAGMA user_version=5;")
    c.close()
    raw = sqlite3.connect(p)
    assert not raw.execute("SELECT name FROM sqlite_master WHERE name LIKE 'summar%'").fetchall()
    assert "summary_hash" not in [r[1] for r in raw.execute("PRAGMA table_info(checksets)")]
    raw.close()
    c = db.connect(p)
    assert c.execute("PRAGMA user_version").fetchone()[0] == 16 == db.SCHEMA_VERSION
    assert [r[1] for r in c.execute("PRAGMA table_info(summaries)")] == ["hash", "task_id", "summary_json", "created_at"]
    assert [r[1] for r in c.execute("PRAGMA table_info(summary_decisions)")] == [
        "id", "summary_hash", "decision", "decider", "note", "may_leave_machine", "decided_at"]
    assert c.execute("SELECT hash, summary_hash FROM checksets").fetchone()[:] == ("h1", None)   # data kept, no summary
    c.execute("INSERT INTO summaries(hash,task_id,summary_json,created_at) VALUES('s','t','{}',1)")
    c.execute("INSERT INTO summary_decisions(summary_hash,decision,decider,may_leave_machine,decided_at) "
              "VALUES('s','approved','human:a',0,1)")
    with pytest.raises(sqlite3.IntegrityError):                  # an approval carries the flag, a rejection does not
        c.execute("INSERT INTO summary_decisions(summary_hash,decision,decider,decided_at) VALUES('s','approved','human:a',1)")
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("INSERT INTO summary_decisions(summary_hash,decision,decider,may_leave_machine,decided_at) "
                  "VALUES('s','rejected','human:a',1,1)")
    with pytest.raises(sqlite3.IntegrityError):                  # only approved or rejected
        c.execute("INSERT INTO summary_decisions(summary_hash,decision,decider,decided_at) VALUES('s','maybe','h',1)")
    with pytest.raises(sqlite3.IntegrityError):                  # a decision needs its summary
        c.execute("INSERT INTO summary_decisions(summary_hash,decision,decider,may_leave_machine,decided_at) "
                  "VALUES('nope','approved','human:a',0,1)")
    with pytest.raises(sqlite3.IntegrityError):                  # immutable and append-only
        c.execute("UPDATE summaries SET task_id='x'")
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("DELETE FROM summary_decisions")
    c.close()
    db.connect(p).close()                                        # reopening does nothing further


# one invented row for every table a v6 store has; the v6->v7 test checks this list is complete
_V6_ROWS = {
    "tasks": "INSERT INTO tasks(id,repo_id,objective,status,created_at,updated_at) VALUES('t','r','obj','new',1,1)",
    "model_calls": "INSERT INTO model_calls(at,task_id,purpose,destination,tier,model_id,usd)"
                   " VALUES(1,'t','diagnose','dest','strong','m',0.1)",
    "repo_policy": "INSERT INTO repo_policy(repo_id,class,set_at) VALUES('r','internal',1)",
    "labels": "INSERT INTO labels(artefact_id,repo_class,content_hash) VALUES('a1','internal','h')",
    "grants": "INSERT INTO grants(id,content_hashes_json,destinations_json,purpose,expires_at,created_at,declassified)"
              " VALUES('g','[]','[]','x',1,1,0)",
    "transmissions": "INSERT INTO transmissions(at,destination,decision,prev_hash,this_hash) VALUES(1,'d','allow','0','1')",
    "requirements": "INSERT INTO requirements(id,task_id,text,created_at) VALUES('t:R-1','t','x',1)",
    "checksets": "INSERT INTO checksets(hash,task_id,runner_cmd,manifest_json,frozen_at,summary_hash)"
                 " VALUES('cs','t','pytest','{}',1,'s')",
    "checks": "INSERT INTO checks(id,checkset_hash,requirement_id,kind) VALUES('v1','cs','R-1','unit')",
    "receipts": "INSERT INTO receipts(id,task_id,candidate_commit,checkset_hash,receipt_json,created_at)"
                " VALUES('rc','t','c0ffee','cs','{}',1)",
    "verdicts": "INSERT INTO verdicts(receipt_id,verdict,reasons_json) VALUES('rc','PASS','[]')",
    "attributions": "INSERT INTO attributions(receipt_id,label,confidence,rule) VALUES('rc','NONE','high','r1')",
    "disputes": "INSERT INTO disputes(id,task_id,argument) VALUES('d1','t','arg')",
    "attempts": "INSERT INTO attempts(id,task_id,seq,status) VALUES('t-a1','t',1,'submitted')",
    "turns": "INSERT INTO turns(attempt_id,seq,request_sha256,reply_json) VALUES('t-a1',1,'sha','{}')",
    "task_events": "INSERT INTO task_events(task_id,seq,at,kind,detail_json) VALUES('t',1,1,'routing','{}')",
    "summaries": "INSERT INTO summaries(hash,task_id,summary_json,created_at) VALUES('s','t','{}',1)",
    "summary_decisions": "INSERT INTO summary_decisions(summary_hash,decision,decider,may_leave_machine,decided_at)"
                         " VALUES('s','approved','human:a',0,1)",
}


# v15 objects (DACP); every v15 trigger lives on a v15 table, so dropping the tables drops them (children first)
_DROP_V15 = ("DROP TABLE dacp_spot_checks; DROP TABLE dacp_slots; DROP TABLE dacp_rounds; "
             "DROP TABLE dacp_checkpoints; DROP TABLE dacp_jobs; ")

_V15_TABLES = {"dacp_jobs", "dacp_rounds", "dacp_slots", "dacp_checkpoints", "dacp_spot_checks"}


# v12 objects (DHCA worker leases); every v12 trigger lives on a v12 table, so dropping the tables drops them
_DROP_V12 = "DROP TABLE job_results; DROP TABLE job_leases; DROP TABLE capability_snapshots; DROP TABLE workers; "

_V12_TABLES = {"workers", "capability_snapshots", "job_leases", "job_results"}

# v11 objects (decision log); the six oracle guards live on receipts and verdicts, so they are dropped by name
_DROP_V11 = ("DROP TRIGGER receipts_outcome_no_update; DROP TRIGGER receipts_outcome_no_delete; "
             "DROP TRIGGER receipts_outcome_no_replace; DROP TRIGGER verdicts_outcome_no_update; "
             "DROP TRIGGER verdicts_outcome_no_delete; DROP TRIGGER verdicts_outcome_no_replace; "
             "DROP TABLE decision_outcomes; DROP TABLE decision_log; ")

_V11_TABLES = {"decision_log", "decision_outcomes"}

# v10 objects (tool packs); every v10 trigger lives on a v10 table, so dropping the tables drops them
_DROP_V10 = "DROP TABLE tool_uses; DROP TABLE attempt_tools; DROP TABLE tool_pack_decisions; DROP TABLE tool_packs; "

_V10_TABLES = {"tool_packs", "tool_pack_decisions", "attempt_tools", "tool_uses"}

# v9 objects (the oracle triggers live on receipts and verdicts, so they are dropped by name); the
# nullable receipts.subject_hash column (also v9) stays, so old rows compare equal column for column
_DROP_V9 = ("DROP TRIGGER receipts_subject_hash_insert_only; DROP TRIGGER summaries_no_replace; DROP TRIGGER summary_decisions_no_replace; DROP TRIGGER trajectories_no_replace; DROP TRIGGER teacher_reviews_no_replace; "
            "DROP TRIGGER receipts_referenced_no_update; DROP TRIGGER receipts_referenced_no_delete; "
            "DROP TRIGGER verdicts_referenced_no_update; DROP TRIGGER verdicts_referenced_no_delete; "
            "DROP TRIGGER verdicts_referenced_no_replace; DROP TABLE decisions; DROP TABLE evaluations; "
            "DROP TABLE worker_contributions; DROP TABLE experiment_artifacts; DROP TABLE experiment_events; "
            "DROP TABLE experiments; ")

_V9_TABLES = {"experiments", "experiment_events", "experiment_artifacts", "worker_contributions",
              "evaluations", "decisions"}

_DROP_V8 = ("DROP TRIGGER labels_artifact_mirror; DROP TRIGGER labels_artifact_mirror_update; "
            "DROP TABLE artifact_pins; DROP TABLE artifacts; DROP TABLE artifact_label_raises; ")

_V8_TABLES = {"artifacts", "artifact_pins", "artifact_label_raises"}

_V7_ROWS = {
    **_V6_ROWS,
    "trajectories": "INSERT INTO trajectories(attempt_id,task_id,receipt_id,repo_class,steps_json,steps_sha256,"
                    "created_at) VALUES('t-a1','t','rc','public','[]','sha',1)",
    "teacher_reviews": "INSERT INTO teacher_reviews(task_id,attempt_id,action,rung,outcome,text,created_at)"
                       " VALUES('t','t-a1','diagnose',3,'ok','invented review',1)",
}


def _tables(c):
    return {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}


def _dump(c, table):
    return sorted(tuple(r) for r in c.execute(f"SELECT * FROM {table}"))


def test_v6_store_with_rows_everywhere_migrates_to_v7_intact(tmp_path):
    import sqlite3
    p = tmp_path / "v6.sqlite"
    c = db.connect(p)
    # step back to a genuine v6 store: drop the v7 tables (their indexes and triggers go with them)
    # and the v8 objects (the mirror triggers live on labels, so they are dropped by name)
    c.executescript(_DROP_V15 + _DROP_V12 + _DROP_V11 + _DROP_V10 + _DROP_V9 + _DROP_V8 + "DROP TABLE teacher_reviews; DROP TABLE trajectories; PRAGMA user_version=6;")
    c.close()
    raw = sqlite3.connect(p)
    assert set(_V6_ROWS) == _tables(raw)                       # every v6 table gets a row
    for sql in _V6_ROWS.values():
        raw.execute(sql)
    raw.commit()
    before = {t: _dump(raw, t) for t in _V6_ROWS}
    assert all(len(rows) == 1 for rows in before.values())
    raw.close()
    c = db.connect(p)
    assert c.execute("PRAGMA user_version").fetchone()[0] == 16 == db.SCHEMA_VERSION
    assert {t: _dump(c, t) for t in _V6_ROWS} == before            # all old rows intact
    assert _tables(c) == set(_V6_ROWS) | {"trajectories", "teacher_reviews"} | _V8_TABLES | _V9_TABLES | _V10_TABLES | _V11_TABLES | _V12_TABLES | _V15_TABLES
    assert [r[1] for r in c.execute("PRAGMA table_info(trajectories)")] == [
        "id", "attempt_id", "task_id", "receipt_id", "repo_class", "steps_json", "steps_sha256", "created_at"]
    assert [r[1] for r in c.execute("PRAGMA table_info(teacher_reviews)")] == [
        "id", "task_id", "attempt_id", "action", "rung", "event_seq", "model_call_id", "provider", "model_id",
        "outcome", "text", "label_artefact_id", "created_at"]
    triggers = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
    assert {"trajectories_no_update", "trajectories_no_delete",
            "teacher_reviews_no_update", "teacher_reviews_no_delete"} <= triggers
    c.close()
    db.connect(p).close()                                          # reopening does nothing further


def test_fresh_store_is_created_at_v7(tmp_path):
    import sqlite3
    p = tmp_path / "fresh.sqlite"
    db.connect(p).close()
    raw = sqlite3.connect(p)
    assert raw.execute("PRAGMA user_version").fetchone()[0] == 16 == db.SCHEMA_VERSION
    assert {"trajectories", "teacher_reviews"} <= _tables(raw)
    raw.close()


def test_v7_store_with_rows_everywhere_migrates_to_v8_intact(tmp_path):
    import sqlite3
    p = tmp_path / "v7.sqlite"
    c = db.connect(p)
    c.executescript(_DROP_V15 + _DROP_V12 + _DROP_V11 + _DROP_V10 + _DROP_V9 + _DROP_V8 + "PRAGMA user_version=7;")       # step back to a genuine v7 store
    c.close()
    raw = sqlite3.connect(p)
    assert set(_V7_ROWS) == _tables(raw)                       # every v7 table gets a row
    assert not raw.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE '%artifact%'").fetchall()
    for sql in _V7_ROWS.values():
        raw.execute(sql)
    raw.commit()
    before = {t: _dump(raw, t) for t in _V7_ROWS}
    assert all(len(rows) == 1 for rows in before.values())
    raw.close()
    c = db.connect(p)
    assert c.execute("PRAGMA user_version").fetchone()[0] == 16 == db.SCHEMA_VERSION
    assert {t: _dump(c, t) for t in _V7_ROWS} == before            # all old rows intact
    assert _tables(c) == set(_V7_ROWS) | _V8_TABLES | _V9_TABLES | _V10_TABLES | _V11_TABLES | _V12_TABLES | _V15_TABLES
    assert [r[1] for r in c.execute("PRAGMA table_info(artifacts)")] == [
        "hash", "kind", "size", "created", "label", "origin", "scanned_at"]
    triggers = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
    assert {"artifacts_identity_immutable", "artifacts_label_only_stricter", "artifacts_label_only_via_record",
            "artifacts_label_raise_consumed", "artifacts_no_delete_pinned", "artifacts_no_replace",
            "artifacts_insert_not_looser",
            "labels_artifact_mirror", "labels_artifact_mirror_update"} <= triggers
    c.close()
    db.connect(p).close()                                          # reopening does nothing further


def test_fresh_store_is_created_at_v8(tmp_path):
    import sqlite3
    p = tmp_path / "fresh8.sqlite"
    db.connect(p).close()
    raw = sqlite3.connect(p)
    assert raw.execute("PRAGMA user_version").fetchone()[0] == 16 == db.SCHEMA_VERSION
    assert _V8_TABLES <= _tables(raw)
    raw.close()


_V8_ROWS = {
    **_V7_ROWS,
    "artifacts": "INSERT INTO artifacts(hash,kind,size,created,label,origin) "
                 "VALUES('" + "a" * 64 + "','config',3,1,'sensitive','local:test')",
    "artifact_pins": "INSERT INTO artifact_pins(hash,name,actor,pinned_at) "
                     "VALUES('" + "a" * 64 + "','keep','human:alex',1)",
    "artifact_label_raises": "INSERT INTO artifact_label_raises(hash,label) VALUES('" + "b" * 64 + "','sensitive')",
}


def test_v8_store_with_rows_everywhere_migrates_to_v9_intact(tmp_path):
    import sqlite3
    p = tmp_path / "v8.sqlite"
    c = db.connect(p)
    # step back to a genuine v8 store, without the v9 receipts column either
    c.executescript(_DROP_V15 + _DROP_V12 + _DROP_V11 + _DROP_V10 + _DROP_V9 + "ALTER TABLE receipts DROP COLUMN subject_hash; PRAGMA user_version=8;")
    c.close()
    raw = sqlite3.connect(p)
    assert set(_V8_ROWS) == _tables(raw)                       # every v8 table gets a row
    assert "subject_hash" not in [r[1] for r in raw.execute("PRAGMA table_info(receipts)")]
    for sql in _V8_ROWS.values():
        raw.execute(sql)
    raw.commit()
    cols = {t: [r[1] for r in raw.execute(f"PRAGMA table_info({t})")] for t in _V8_ROWS}
    before = {t: _dump(raw, t) for t in _V8_ROWS}
    assert all(len(rows) == 1 for rows in before.values())
    raw.close()
    c = db.connect(p)
    assert c.execute("PRAGMA user_version").fetchone()[0] == 16 == db.SCHEMA_VERSION
    after = {t: sorted(tuple(r) for r in c.execute(f"SELECT {','.join(cols[t])} FROM {t}")) for t in _V8_ROWS}
    assert after == before                                         # all old rows intact
    assert c.execute("SELECT subject_hash FROM receipts").fetchone()[0] is None
    assert _tables(c) == set(_V8_ROWS) | _V9_TABLES | _V10_TABLES | _V11_TABLES | _V12_TABLES | _V15_TABLES
    triggers = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
    assert {"experiments_no_update", "experiments_no_delete", "experiments_promotable_has_heldout",
            "experiment_events_no_update", "experiment_events_no_delete",
            "experiment_artifacts_no_update", "experiment_artifacts_no_delete",
            "evaluations_need_receipt", "decisions_promote_floor", "decisions_rollback_floor",
            "receipts_referenced_no_update", "receipts_referenced_no_delete",
            "verdicts_referenced_no_update", "verdicts_referenced_no_delete"} <= triggers
    c.close()
    db.connect(p).close()                                          # reopening does nothing further


def test_fresh_store_is_created_at_v9(tmp_path):
    import sqlite3
    p = tmp_path / "fresh9.sqlite"
    db.connect(p).close()
    raw = sqlite3.connect(p)
    assert raw.execute("PRAGMA user_version").fetchone()[0] == 16 == db.SCHEMA_VERSION
    assert _V9_TABLES <= _tables(raw)
    assert "subject_hash" in [r[1] for r in raw.execute("PRAGMA table_info(receipts)")]
    raw.close()


# one invented row for every v9 ledger table, on top of _V8_ROWS (statements, in order)
_V9_EXTRA = [
    "INSERT INTO receipts(id,task_id,candidate_commit,checkset_hash,receipt_json,created_at,subject_hash) "
    "VALUES('rc9','t','c0ffee','cs','{}',1,'" + "a" * 64 + "')",
    "INSERT INTO verdicts(receipt_id,verdict,reasons_json) VALUES('rc9','PASS','[]')",
    "INSERT INTO experiments(id,kind,target,code_commit,config_hash,heldout_hash,created) "
    "VALUES('exp-r','routing','route:t','" + "ab" * 20 + "','" + "a" * 64 + "','" + "a" * 64 + "',2)",
    "INSERT INTO experiment_events(experiment_id,at,type,payload_json,prev_hash,this_hash) "
    "VALUES('exp-r',2,'created','{}','" + "0" * 64 + "','" + "1" * 64 + "')",
    "INSERT INTO experiment_artifacts(experiment_id,role,name,hash,at) VALUES('exp-r','output','routes','"
    + "a" * 64 + "',2)",
    "INSERT INTO worker_contributions(experiment_id,worker_id,role,input_hash,started) "
    "VALUES('exp-r','w1','rollout','" + "a" * 64 + "',2)",
    "INSERT INTO evaluations(experiment_id,subject_hash,purpose,task_id,receipt_id,at) "
    "VALUES('exp-r','" + "a" * 64 + "','heldout','t','rc9',2)",
    "INSERT INTO decisions(target,action,experiment_id,actor,rule_result_json,thresholds_json,evidence_json,"
    "chain_head,overridden,decided_at) VALUES('route:t','promote','exp-r','human:alex','{}','{}','{}','"
    + "2" * 64 + "',0,2)",
]


def test_v9_store_with_rows_everywhere_migrates_to_v10_intact(tmp_path):
    import sqlite3
    p = tmp_path / "v9.sqlite"
    c = db.connect(p)
    c.executescript(_DROP_V15 + _DROP_V12 + _DROP_V11 + _DROP_V10 + "PRAGMA user_version=9;")             # step back to a genuine v9 store
    c.close()
    raw = sqlite3.connect(p)
    raw.execute("PRAGMA foreign_keys=ON")
    assert _tables(raw) == set(_V8_ROWS) | _V9_TABLES
    assert not raw.execute("SELECT name FROM sqlite_master WHERE name LIKE '%tool%'").fetchall()
    for sql in [*_V8_ROWS.values(), *_V9_EXTRA]:
        raw.execute(sql)
    raw.commit()
    tables = sorted(_tables(raw)) + ["sqlite_sequence"]
    before = {t: _dump(raw, t) for t in tables}
    assert all(before[t] for t in tables)                             # every v9 table has a row
    raw.close()
    c = db.connect(p)
    assert c.execute("PRAGMA user_version").fetchone()[0] == 16 == db.SCHEMA_VERSION
    assert {t: _dump(c, t) for t in tables} == before                 # all old rows unchanged
    assert _tables(c) == set(_V8_ROWS) | _V9_TABLES | _V10_TABLES | _V11_TABLES | _V12_TABLES | _V15_TABLES
    assert all(c.execute(f"SELECT count(*) FROM {t}").fetchone()[0] == 0 for t in _V10_TABLES)
    triggers = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
    assert {f"{t}_{g}" for t in _V10_TABLES for g in ("no_update", "no_delete", "no_replace")} <= triggers
    assert "tool_pack_decisions_http_needs_yes" in triggers
    c.close()
    db.connect(p).close()                                             # reopening does nothing further
    raw = sqlite3.connect(p)
    assert {t: _dump(raw, t) for t in tables} == before
    raw.close()


def test_fresh_store_is_created_at_v10(tmp_path):
    import sqlite3
    p = tmp_path / "fresh10.sqlite"
    db.connect(p).close()
    raw = sqlite3.connect(p)
    assert raw.execute("PRAGMA user_version").fetchone()[0] == 16 == db.SCHEMA_VERSION
    assert _V10_TABLES <= _tables(raw)
    raw.close()


def test_a_store_newer_than_the_supported_schema_is_refused(tmp_path):
    import sqlite3
    import pytest
    p = tmp_path / "future.sqlite"
    db.connect(p).close()
    raw = sqlite3.connect(p)
    future = db.SCHEMA_VERSION + 1
    raw.execute(f"PRAGMA user_version={future}")
    raw.close()
    with pytest.raises(RuntimeError, match=f"schema {future}"):
        db.connect(p)
