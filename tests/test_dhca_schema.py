"""W4.2: schema v12 (DHCA worker leases): migration and the guards on every v12 table. Invented data only."""
from __future__ import annotations

import json
import sqlite3

import pytest

from hera import decisions as D
from hera.store import db
from test_decisions import _V10_EXTRA, add_receipt, args
from test_store import _DROP_V12, _V8_ROWS, _V9_EXTRA, _V12_TABLES, _DROP_V15, _V15_TABLES

H = {k: k * 64 for k in "abcdef"}
N1, N2 = "11" * 32, "22" * 32
FP = "f" * 64


@pytest.fixture
def c(tmp_path):
    conn = db.connect(tmp_path / "state.sqlite")
    yield conn
    conn.close()


def _tables(conn):
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}


def _schema(conn):
    return sorted(tuple(r) for r in conn.execute("SELECT type, name, sql FROM sqlite_master"))


def _dump(conn, t):
    return sorted(tuple(r) for r in conn.execute(f"SELECT * FROM {t}"))


def add_artifact(c, h, kind="manifest"):
    c.execute("INSERT INTO artifacts(hash,kind,size,created,label,origin) VALUES(?,?,?,?,?,?)",
              (h, kind, 3, 1.0, "proprietary", "worker:pc-1"))


def add_snapshot(c, h=H["a"], body='{"v":1}'):
    c.execute("INSERT INTO capability_snapshots(hash,snapshot_json,created_at) VALUES(?,?,?)", (h, body, 1.0))


def add_worker(c, wid="pc-1", verb="INSERT", labels='["public"]'):
    c.execute(f"{verb} INTO workers(worker_id,name,endpoint_url,cert_fingerprint,allowed_labels_json,enabled,"
              "added_by,added_at) VALUES(?,?,?,?,?,?,?,?)",
              (wid, "the PC", "https://10.0.0.2:7443", FP, labels, 1, "human:alex", 1.0))


def add_lease(c, job="j1", state="OFFERED", epoch=1, verb="INSERT", worker="pc-1", nonce=N1):
    c.execute(f"{verb} INTO job_leases(job_id,task_id,worker_id,epoch,attempt_no,state,lease_nonce,snapshot_hash,"
              "granted_at,last_poll_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
              (job, "t1", worker, epoch, 1, state, nonce, H["a"], 1.0, None))


def set_state(c, state, job="j1"):
    c.execute("UPDATE job_leases SET state=? WHERE job_id=?", (state, job))


def collecting(c, job="j1"):
    add_lease(c, job)
    for s in ("RUNNING", "COLLECTING"):
        set_state(c, s, job)


# -- DONE 1: a populated v11 copy migrates to v12 --------------------------------------------------
def test_populated_v11_store_migrates_to_v12_with_every_old_row_intact(tmp_path):
    p = tmp_path / "v11.sqlite"
    conn = db.connect(p)
    conn.executescript(_DROP_V15 + _DROP_V12 + "PRAGMA user_version=11;")           # step back to a genuine v11 store
    assert not _V12_TABLES & _tables(conn)
    for sql in [*_V8_ROWS.values(), *_V9_EXTRA, *_V10_EXTRA]:
        conn.execute(sql)
    add_receipt(conn, "r-v11", "t")
    did = D.record(conn, **args(task_id="t"))
    D.join_outcome(conn, did, "r-v11", measured={"wall_ms": 10}, now=101.0)
    conn.close()
    raw = sqlite3.connect(p)
    assert raw.execute("PRAGMA user_version").fetchone()[0] == 11
    tables = sorted(_tables(raw)) + ["sqlite_sequence"]
    before = {t: _dump(raw, t) for t in tables}
    assert all(before[t] for t in tables)                               # every v11 table has a row
    old_schema = [s for s in _schema(raw)]
    raw.close()
    conn = db.connect(p)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 15 == db.SCHEMA_VERSION
    assert {t: _dump(conn, t) for t in tables} == before                # all old rows intact
    assert _tables(conn) == set(tables[:-1]) | _V12_TABLES | _V15_TABLES
    assert set(old_schema) <= set(_schema(conn))                        # no old object changed
    assert all(conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0] == 0 for t in _V12_TABLES)
    schema = _schema(conn)
    conn.close()
    conn = db.connect(p)                                                 # a v12 store opened twice is unchanged
    assert _schema(conn) == schema
    conn.close()


def test_fresh_store_is_v12_with_the_four_tables(c):
    assert c.execute("PRAGMA user_version").fetchone()[0] == 15
    cols = {t: [r[1] for r in c.execute(f"PRAGMA table_info({t})")] for t in _V12_TABLES}
    assert cols == {
        "workers": ["worker_id", "name", "endpoint_url", "cert_fingerprint", "allowed_labels_json", "enabled",
                    "added_by", "added_at"],
        "capability_snapshots": ["hash", "snapshot_json", "created_at"],
        "job_leases": ["job_id", "task_id", "worker_id", "epoch", "attempt_no", "state", "lease_nonce",
                       "snapshot_hash", "granted_at", "last_poll_at"],
        "job_results": ["job_id", "epoch", "output_manifest_hash", "accepted_at"],
    }
    fks = {(t, r[2], r[3], r[6]) for t in _V12_TABLES for r in c.execute(f"PRAGMA foreign_key_list({t})")}
    assert fks == {("job_leases", "capability_snapshots", "snapshot_hash", "RESTRICT"),
                   ("job_results", "job_leases", "job_id", "RESTRICT"),
                   ("job_results", "artifacts", "output_manifest_hash", "RESTRICT")}


# -- job_results: append-only, never replaced, only under the accepted lease ------------------------
def accepted(c, job="j1", manifest=H["b"]):
    add_snapshot(c)
    add_artifact(c, manifest)
    collecting(c, job)
    set_state(c, "ACCEPTED", job)
    c.execute("INSERT INTO job_results(job_id,epoch,output_manifest_hash,accepted_at) VALUES(?,?,?,?)",
              (job, 1, manifest, 2.0))


def test_job_results_are_append_only_and_never_replaced(c):
    accepted(c)
    add_artifact(c, H["c"])
    row = _dump(c, "job_results")
    for sql in ("UPDATE job_results SET output_manifest_hash='" + H["c"] + "'",
                "DELETE FROM job_results",
                "INSERT INTO job_results(job_id,epoch,output_manifest_hash,accepted_at) "
                "VALUES('j1',1,'" + H["c"] + "',3)",
                "INSERT OR REPLACE INTO job_results(job_id,epoch,output_manifest_hash,accepted_at) "
                "VALUES('j1',1,'" + H["c"] + "',3)",
                "REPLACE INTO job_results(job_id,epoch,output_manifest_hash,accepted_at) "
                "VALUES('j1',1,'" + H["c"] + "',3)"):
        with pytest.raises(sqlite3.IntegrityError):
            c.execute(sql)
    assert _dump(c, "job_results") == row


@pytest.mark.parametrize("state,epoch", [("COLLECTING", 1), ("EXPIRED", 1), ("ACCEPTED", 2)])
def test_job_result_needs_the_lease_accepted_at_the_same_epoch(c, state, epoch):
    add_snapshot(c)
    add_artifact(c, H["b"])
    collecting(c)
    if state == "EXPIRED":
        set_state(c, "EXPIRED")
    elif state == "ACCEPTED":
        set_state(c, "ACCEPTED")
    with pytest.raises(sqlite3.IntegrityError, match="accepted at the same epoch"):
        c.execute("INSERT INTO job_results(job_id,epoch,output_manifest_hash,accepted_at) VALUES('j1',?,?,2)",
                  (epoch, H["b"]))


def test_result_manifest_artifact_cannot_be_deleted(c):
    accepted(c)
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("DELETE FROM artifacts WHERE hash=?", (H["b"],))
    add_artifact(c, H["c"])
    c.execute("DELETE FROM artifacts WHERE hash=?", (H["c"],))          # an unreferenced row still can go
    collecting(c, "j2")
    set_state(c, "ACCEPTED", "j2")
    with pytest.raises(sqlite3.IntegrityError):                          # unindexed manifest: foreign key
        c.execute("INSERT INTO job_results(job_id,epoch,output_manifest_hash,accepted_at) VALUES('j2',1,?,2)",
                  (H["d"],))


# -- capability_snapshots: immutable, content-addressed ---------------------------------------------
def test_capability_snapshots_are_immutable(c):
    add_snapshot(c)
    add_snapshot(c)                                                      # identical content: skipped
    assert _dump(c, "capability_snapshots") == [(H["a"], '{"v":1}', 1.0)]
    for sql in ("UPDATE capability_snapshots SET snapshot_json='{\"v\":2}'", "DELETE FROM capability_snapshots",
                "INSERT INTO capability_snapshots VALUES('" + H["a"] + "','{\"v\":2}',2)",
                "INSERT OR REPLACE INTO capability_snapshots VALUES('" + H["a"] + "','{\"v\":2}',2)"):
        with pytest.raises(sqlite3.IntegrityError):
            c.execute(sql)
    assert _dump(c, "capability_snapshots") == [(H["a"], '{"v":1}', 1.0)]
    with pytest.raises(sqlite3.IntegrityError):
        add_snapshot(c, "x" * 64)


# -- job_leases: one mutable row per job, fenced ----------------------------------------------------
def test_job_lease_row_is_never_replaced_or_deleted(c):
    add_snapshot(c)
    add_lease(c, epoch=3)
    for sql in ("DELETE FROM job_leases",):
        with pytest.raises(sqlite3.IntegrityError):
            c.execute(sql)
    for verb in ("INSERT", "INSERT OR REPLACE", "REPLACE"):             # replacing would reset the epoch
        with pytest.raises(sqlite3.IntegrityError):
            add_lease(c, epoch=1, verb=verb)
    assert c.execute("SELECT epoch FROM job_leases").fetchone()[0] == 3


def test_job_lease_starts_at_an_offer(c):
    add_snapshot(c)
    for state in ("QUEUED", "RUNNING", "COLLECTING", "ACCEPTED"):
        with pytest.raises(sqlite3.IntegrityError):
            add_lease(c, state=state)
    with pytest.raises(sqlite3.IntegrityError):
        add_lease(c, epoch=0)
    with pytest.raises(sqlite3.IntegrityError):                          # held state needs worker and nonce
        add_lease(c, nonce=None)
    with pytest.raises(sqlite3.IntegrityError):                          # unknown snapshot: foreign key
        c.execute("INSERT INTO job_leases(job_id,task_id,worker_id,epoch,attempt_no,state,lease_nonce,"
                  "snapshot_hash) VALUES('j2','t1','pc-1',1,1,'OFFERED',?,?)", (N1, H["e"]))


def test_job_lease_epoch_moves_forward_only_at_an_offer(c):
    add_snapshot(c)
    add_snapshot(c, H["b"], '{"v":1,"x":1}')
    add_lease(c, epoch=2)
    with pytest.raises(sqlite3.IntegrityError, match="never goes backward|only at an offer"):
        c.execute("UPDATE job_leases SET epoch=1")
    with pytest.raises(sqlite3.IntegrityError, match="only at an offer"):
        c.execute("UPDATE job_leases SET epoch=3")                       # OFFERED -> OFFERED, new epoch
    with pytest.raises(sqlite3.IntegrityError, match="only at an offer"):
        c.execute("UPDATE job_leases SET snapshot_hash=?", (H["b"],))
    with pytest.raises(sqlite3.IntegrityError, match="only at an offer"):
        c.execute("UPDATE job_leases SET worker_id='mac-1'")
    set_state(c, "EXPIRED")
    c.execute("UPDATE job_leases SET state='QUEUED', worker_id=NULL, lease_nonce=NULL")
    with pytest.raises(sqlite3.IntegrityError, match="only at an offer"):  # QUEUED -> OFFERED needs epoch + 1
        c.execute("UPDATE job_leases SET state='OFFERED', worker_id='mac-1', lease_nonce=?", (N2,))
    with pytest.raises(sqlite3.IntegrityError, match="never goes backward"):   # an offer with a lower epoch
        c.execute("UPDATE job_leases SET state='OFFERED', epoch=1, worker_id='mac-1', lease_nonce=?", (N2,))
    c.execute("UPDATE job_leases SET state='OFFERED', epoch=3, worker_id='mac-1', lease_nonce=?, snapshot_hash=?",
              (N2, H["b"]))
    assert tuple(c.execute("SELECT state, epoch, worker_id FROM job_leases").fetchone()) == ("OFFERED", 3, "mac-1")


def test_expired_lease_never_comes_back_and_terminal_is_frozen(c):
    add_snapshot(c)
    add_lease(c)
    set_state(c, "RUNNING")
    set_state(c, "EXPIRED")
    for s in ("RUNNING", "COLLECTING", "OFFERED", "OFFERED_UNSURE", "ACCEPTED"):
        with pytest.raises(sqlite3.IntegrityError):
            set_state(c, s)
    set_state(c, "FAILED")
    for s in ("QUEUED", "EXPIRED"):
        with pytest.raises(sqlite3.IntegrityError, match="terminal"):
            set_state(c, s)


@pytest.mark.parametrize("before", ["OFFERED", "OFFERED_UNSURE", "RUNNING"])
def test_accepted_only_from_collecting(c, before):
    add_snapshot(c)
    add_lease(c)
    if before != "OFFERED":
        set_state(c, before)
    with pytest.raises(sqlite3.IntegrityError, match="only from COLLECTING"):
        set_state(c, "ACCEPTED")


def test_accepted_lease_is_frozen(c):
    accepted(c)
    for sql in ("UPDATE job_leases SET state='EXPIRED'", "UPDATE job_leases SET last_poll_at=9",
                "DELETE FROM job_leases"):
        with pytest.raises(sqlite3.IntegrityError):
            c.execute(sql)
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("UPDATE job_leases SET job_id='j2'")


# -- workers: coordinator config ---------------------------------------------------------------------
def test_workers_config_rows(c):
    add_worker(c)
    for verb in ("INSERT", "INSERT OR REPLACE", "REPLACE"):
        with pytest.raises(sqlite3.IntegrityError):
            add_worker(c, verb=verb)
    c.execute("UPDATE workers SET enabled=0, allowed_labels_json='[\"public\",\"proprietary\"]'")
    for sql in ("UPDATE workers SET worker_id='pc-2'", "UPDATE workers SET added_by='human:sam'",
                "UPDATE workers SET allowed_labels_json='[\"secret\"]'", "UPDATE workers SET enabled=2",
                "UPDATE workers SET cert_fingerprint='abc'", "UPDATE workers SET endpoint_url='http://x'"):
        with pytest.raises(sqlite3.IntegrityError):
            c.execute(sql)
    with pytest.raises(sqlite3.IntegrityError, match="unknown or sensitive label"):
        add_worker(c, "pc-2", labels='["public","everything"]')
    for bad in ("PC 3", "pc.3", "pc_3", "a" * 33, ""):
        with pytest.raises(sqlite3.IntegrityError):
            add_worker(c, bad)
    add_worker(c, "a" * 32)
    add_snapshot(c)
    add_lease(c)
    with pytest.raises(sqlite3.IntegrityError, match="disable it instead"):
        c.execute("DELETE FROM workers WHERE worker_id='pc-1'")
    add_worker(c, "pc-9")
    c.execute("DELETE FROM workers WHERE worker_id='pc-9'")              # never leased: may go
    assert json.loads(c.execute("SELECT allowed_labels_json FROM workers").fetchone()[0]) == ["public", "proprietary"]


def test_workers_never_hold_local_or_sensitive(c):
    with pytest.raises(sqlite3.IntegrityError):                          # the coordinator is not a worker row
        add_worker(c, "local")
    with pytest.raises(sqlite3.IntegrityError, match="sensitive"):
        add_worker(c, "pc-1", labels='["public","sensitive"]')
    add_worker(c, "pc-1")
    with pytest.raises(sqlite3.IntegrityError, match="sensitive"):
        c.execute("UPDATE workers SET allowed_labels_json='[\"sensitive\"]'")
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("UPDATE workers SET worker_id='local'")
    assert c.execute("SELECT allowed_labels_json FROM workers").fetchone()[0] == '["public"]'


def test_job_lease_worker_id_format(c):
    add_snapshot(c)
    for bad in ("PC-1", "pc.1", "a" * 33):
        with pytest.raises(sqlite3.IntegrityError):
            add_lease(c, worker=bad)
    add_lease(c, worker="local")                                         # the coordinator may hold a lease
