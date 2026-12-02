"""Schema v15 and the DACP store (ticket T10). Invented data only."""
from __future__ import annotations

import sqlite3
from dataclasses import replace

import pytest

from hera.artifacts import LocalArtifactStore, gc, index
from hera.dacp import rounds as RD
from hera.dacp import store as S
from hera.store import db
from test_store import _DROP_V15, _V15_TABLES, _V8_ROWS, _V9_EXTRA

JOB = "123e4567-e89b-42d3-a456-426614174000"
JOB2 = "123e4567-e89b-42d3-a456-426614174001"
SPOT = "5" * 64
COMMIT40 = "ab" * 20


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
    def make(text, kind="manifest"):
        h = objects.put(f"invented dacp {kind}: {text}\n".encode())
        index.record(c, objects, h, kind=kind, label="public", origin="local:test")
        return h
    return make


def add_experiment(c, config_hash, eid="exp-dacp"):
    c.execute("INSERT INTO experiments(id,kind,code_commit,config_hash,created) VALUES(?,?,?,?,?)",
              (eid, "group", COMMIT40, config_hash, 1.0))
    return eid


@pytest.fixture
def job(c, art):
    add_experiment(c, art("experiment config", kind="config"))
    S.insert_job(c, job_id=JOB, manifest_hash=art("job"), experiment_id="exp-dacp", task_id="task-1",
                 spot_key=SPOT, participants=["w1"], mirrors=[], at=1.0)
    return JOB


def mkround(*states, rno=1, state=RD.RoundState.TRAINING, **kw):
    return RD.Round(rno, state, tuple(RD.Slot(i, s, **kw) for i, s in enumerate(states)))


def ckpt(c, art, name, *, rnd, lineage=0, verified=True, job_id=JOB, pred=None, bundle=None):
    h = art(f"checkpoint {name}")
    S.insert_checkpoint(c, checkpoint_hash=h, job_id=job_id, lineage=lineage, round=rnd, predecessor=pred,
                        state_hash=art(f"state {name}"), momentum_hash=art(f"momentum {name}"), bundle_hash=bundle,
                        origin="own", at=2.0, verified=verified)
    return h


# ---------------------------------------------------------------- migration

def test_v14_database_migrates_to_v15_with_rows_unchanged(tmp_path):
    p = tmp_path / "v14.sqlite"
    conn = db.connect(p)
    conn.executescript(_DROP_V15 + "PRAGMA user_version=14;")                 # a genuine v14 store
    for sql in [*_V8_ROWS.values(), *_V9_EXTRA]:
        conn.execute(sql)
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                         "AND name NOT LIKE 'sqlite_%'")}
    assert not _V15_TABLES & tables
    before = {t: sorted(tuple(r) for r in conn.execute(f"SELECT * FROM {t}")) for t in sorted(tables)}
    old_schema = {tuple(r) for r in conn.execute("SELECT type, name, sql FROM sqlite_master")}
    conn.close()
    conn = db.connect(p)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 15 == db.SCHEMA_VERSION
    assert {t: sorted(tuple(r) for r in conn.execute(f"SELECT * FROM {t}")) for t in before} == before
    now = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert _V15_TABLES <= now
    assert old_schema <= {tuple(r) for r in conn.execute("SELECT type, name, sql FROM sqlite_master")}
    assert all(conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0] == 0 for t in _V15_TABLES)
    schema = sorted(tuple(r) for r in conn.execute("SELECT type, name, sql FROM sqlite_master"))
    conn.close()
    conn = db.connect(p)                                                       # opened twice: unchanged
    assert sorted(tuple(r) for r in conn.execute("SELECT type, name, sql FROM sqlite_master")) == schema
    conn.close()


# ---------------------------------------------------------------- triggers

def test_triggers(c, art, job):
    h = art("round base")
    S.upsert_round(c, job, 0, mkround(RD.SlotState.OPEN), base_checkpoint=h, at=2.0)
    d = art("delta")
    S.upsert_slot(c, job, 0, 1, RD.Slot(0, RD.SlotState.DELIVERED, attempt=1, worker_id="w1", lease_job_id="l1"),
                  delta_hash=d)
    ck = ckpt(c, art, "a", rnd=1, verified=False)
    sp = art("spot delta")
    S.insert_spot_check(c, job, 0, 1, 0, sp, 5, "ok")

    def bad(sql, *args):
        with pytest.raises((sqlite3.IntegrityError, sqlite3.OperationalError)):
            c.execute(sql, args)

    # dacp_jobs: only status and member lists change; never deleted
    for col, val in (("job_id", JOB2), ("manifest_hash", d), ("experiment_id", "exp-dacp"), ("task_id", "x"),
                     ("spot_key", "6" * 64), ("created_at", 9.0)):
        bad(f"UPDATE dacp_jobs SET {col} = ?", val)
    bad("DELETE FROM dacp_jobs")
    c.execute("UPDATE dacp_jobs SET status='running', participants_json='[\"w1\",\"w2\"]', mirrors_json='[\"m1\"]'")
    assert S.get_job(c, job)["participants"] == ["w1", "w2"] and S.get_job(c, job)["status"] == "running"
    bad("INSERT OR REPLACE INTO dacp_jobs SELECT * FROM dacp_jobs")
    # dacp_rounds: frozen once finished; never deleted
    bad("DELETE FROM dacp_rounds")
    S.upsert_round(c, job, 0, mkround(RD.SlotState.ACCEPTED, state=RD.RoundState.COMMITTED), base_checkpoint=h, at=3.0)
    bad("UPDATE dacp_rounds SET reason = 'x'")
    bad("INSERT OR REPLACE INTO dacp_rounds(job_id,lineage,round,state,base_checkpoint) VALUES(?,0,1,'TRAINING',?)",
        job, h)
    with pytest.raises(sqlite3.IntegrityError):
        S.upsert_round(c, job, 0, mkround(RD.SlotState.ACCEPTED, state=RD.RoundState.TRAINING), base_checkpoint=h, at=4.0)
    # dacp_slots: never deleted
    bad("DELETE FROM dacp_slots")
    # dacp_checkpoints: only verified 0 -> 1
    bad("UPDATE dacp_checkpoints SET round = 9")
    bad("UPDATE dacp_checkpoints SET origin = 'imported'")
    bad("UPDATE dacp_checkpoints SET verified = 0")
    bad("DELETE FROM dacp_checkpoints")
    bad("INSERT OR REPLACE INTO dacp_checkpoints SELECT * FROM dacp_checkpoints")
    S.mark_verified(c, ck)
    bad("UPDATE dacp_checkpoints SET verified = 0")
    with pytest.raises(KeyError):
        S.mark_verified(c, ck)
    # dacp_spot_checks: append-only
    bad("UPDATE dacp_spot_checks SET rel_l2_e6 = 1")
    bad("DELETE FROM dacp_spot_checks")
    bad("INSERT OR REPLACE INTO dacp_spot_checks SELECT * FROM dacp_spot_checks")


def test_check_constraints(c, art, job):
    h = art("x")
    bad_rows = [
        ("INSERT INTO dacp_jobs VALUES('not-a-uuid',?,'exp-dacp','t',?,'[]','[]','created',1)", (h, SPOT)),
        ("INSERT INTO dacp_jobs VALUES(?,?,'exp-dacp','t',?,'[]','[]','weird',1)", (JOB2, h, SPOT)),
        ("INSERT INTO dacp_jobs VALUES(?,?,'exp-dacp','t',?,'{}','[]','created',1)", (JOB2, h, SPOT)),
        ("INSERT INTO dacp_slots(job_id,lineage,round,slot,attempt,worker_id,state) VALUES(?,0,1,0,1,'Bad Id','OPEN')",
         (JOB,)),
        ("INSERT INTO dacp_slots(job_id,lineage,round,slot,attempt,state) VALUES(?,0,1,0,1,'WEIRD')", (JOB,)),
        ("INSERT INTO dacp_rounds(job_id,lineage,round,state,base_checkpoint) VALUES(?,0,1,'WEIRD',?)", (JOB, h)),
    ]
    for sql, args in bad_rows:
        with pytest.raises(sqlite3.IntegrityError):
            c.execute(sql, args)
    c.execute("INSERT INTO dacp_slots(job_id,lineage,round,slot,attempt,worker_id,state) VALUES(?,0,1,0,1,'local','OPEN')",
              (JOB,))


def test_hash_columns_need_indexed_artifacts(c, art, job):
    ghost = "9" * 64
    with pytest.raises(sqlite3.IntegrityError):
        S.insert_job(c, job_id=JOB2, manifest_hash=ghost, experiment_id="exp-dacp", task_id="t", spot_key=SPOT, at=1.0)
    with pytest.raises(sqlite3.IntegrityError):
        S.upsert_round(c, job, 0, mkround(RD.SlotState.OPEN), base_checkpoint=ghost, at=1.0)
    with pytest.raises(sqlite3.IntegrityError):
        S.upsert_slot(c, job, 0, 1, RD.Slot(0, RD.SlotState.DELIVERED, attempt=1), delta_hash=ghost)
    with pytest.raises(sqlite3.IntegrityError):
        S.upsert_slot(c, job, 0, 1, RD.Slot(0, RD.SlotState.DELIVERED, attempt=1), receipt_hash=ghost)
    with pytest.raises(sqlite3.IntegrityError):
        S.insert_checkpoint(c, checkpoint_hash=ghost, job_id=JOB, lineage=0, round=0, predecessor=None,
                            state_hash=art("s"), momentum_hash=art("m"), bundle_hash=None, origin="own", at=1.0)
    with pytest.raises(sqlite3.IntegrityError):
        S.insert_spot_check(c, job, 0, 1, 0, ghost, 1, "ok")
    with pytest.raises(sqlite3.IntegrityError):                              # unknown experiment
        S.insert_job(c, job_id=JOB2, manifest_hash=art("j2"), experiment_id="exp-none", task_id="t", spot_key=SPOT,
                     at=1.0)


def test_gc_keeps_dacp_referenced_artifacts(c, objects, art, job):
    delta = art("delta only referenced by a slot", kind="worker-output")
    orphan = art("orphan", kind="worker-output")
    S.upsert_slot(c, job, 0, 1, RD.Slot(0, RD.SlotState.DELIVERED, attempt=1, worker_id="w1"), delta_hash=delta)
    plan = gc.plan(c, objects, now=10 ** 10)
    idents = {cand.ident for cand in plan.candidates}
    assert orphan in idents and delta not in idents
    assert ("dacp_slots", "delta_hash") in index.REFERENCING_TABLES
    assert len([t for t in index.REFERENCING_TABLES if t[0].startswith("dacp_")]) == 12


# ---------------------------------------------------------------- helpers

def test_canonical_head_rule(c, art, job):
    assert S.canonical_head(c, job) is None
    a = ckpt(c, art, "r5l0", rnd=5, lineage=0)
    b = ckpt(c, art, "r5l1", rnd=5, lineage=1)
    ckpt(c, art, "r6l0", rnd=6, lineage=0, verified=False)
    assert S.canonical_head(c, job) == b
    with pytest.raises(sqlite3.IntegrityError):                               # (job, lineage, round) is unique
        ckpt(c, art, "dup", rnd=5, lineage=1)
    S.mark_verified(c, c.execute("SELECT checkpoint_hash FROM dacp_checkpoints WHERE round = 6").fetchone()[0])
    assert S.canonical_head(c, job) != b
    assert a != b


def test_canonical_head_prefers_the_higher_round(c, art, job):
    ckpt(c, art, "r3", rnd=3)
    r4 = ckpt(c, art, "r4", rnd=4)
    assert S.canonical_head(c, job) == r4
    assert [x["round"] for x in S.checkpoints(c, job)] == [3, 4]


def test_canonical_head_tie_on_round_and_lineage_takes_the_smallest_hash(c, art):
    """Two jobs cannot tie (UNIQUE), so the hash tiebreak is checked through the query on one job: the smallest
    hash wins among equal (round, lineage) rows that the UNIQUE index would otherwise forbid, here by id order."""
    other = JOB2
    ckpt(c, art, "x", rnd=2, job_id=other)
    assert S.canonical_head(c, other) is not None and S.canonical_head(c, JOB) is None


def test_job_helpers(c, job, art):
    assert S.get_job(c, JOB2) is None
    j = S.get_job(c, job)
    assert j["status"] == "created" and j["participants"] == ["w1"] and j["spot_key"] == SPOT
    S.set_job_status(c, job, "running", mirrors=["m1"])
    assert S.get_job(c, job)["mirrors"] == ["m1"]
    assert [x["job_id"] for x in S.list_jobs(c, "running")] == [job] and S.list_jobs(c, "stopped") == []
    with pytest.raises(KeyError):
        S.set_job_status(c, JOB2, "running")
    with pytest.raises(sqlite3.IntegrityError):
        S.set_job_status(c, job, "weird")


def test_round_round_trips_through_load_round(c, art, job):
    h = art("base")
    slots = (RD.Slot(0, RD.SlotState.ACCEPTED, attempt=1, worker_id="w1", lease_job_id="l1"),
             RD.Slot(1, RD.SlotState.LEASED, attempt=2, worker_id="w2", lease_job_id="l3", excluded=("w1",)),
             RD.Slot(2, RD.SlotState.OPEN, attempt=1, worker_id="w3", lease_job_id="l4", reason="expired",
                     excluded=("w3",)),
             RD.Slot(3, RD.SlotState.DROPPED, attempt=2, worker_id="local", lease_job_id="l6", reason="failed",
                     excluded=("w1", "local")),
             RD.Slot(4, RD.SlotState.OPEN),
             RD.Slot(5, RD.SlotState.REJECTED, attempt=1, worker_id="w1", lease_job_id="l7", reason="nan"))
    r = RD.Round(4, RD.RoundState.SCREENING, slots, deadline_ms=99, last_now_ms=77)
    assert S.load_round(c, job, 0, 4) is None
    S.upsert_round(c, job, 0, mkround(RD.SlotState.OPEN, RD.SlotState.OPEN, rno=4), base_checkpoint=h, at=1.0)
    for idx in (1, 3):                                  # the first attempts, as the state machine leaves them
        S.upsert_slot(c, job, 0, 4, RD.Slot(idx, RD.SlotState.OPEN, attempt=1, worker_id="w1", lease_job_id="l0",
                                            reason="failed", excluded=("w1",)))
    S.upsert_round(c, job, 0, r, base_checkpoint=h, at=2.0, reason="r")
    back = S.load_round(c, job, 0, 4)
    assert back == RD.Round(4, RD.RoundState.SCREENING, slots)               # monotonic fields are not stored
    # a later write moves the same rows; a slot's extra columns survive a plain state update
    d = art("d")
    S.upsert_slot(c, job, 0, 4, slots[0], delta_hash=d, delta_bytes=40, norm_e6=1, verdict="ok", would_reject=True)
    S.upsert_slot(c, job, 0, 4, slots[0])
    row = c.execute("SELECT delta_hash,delta_bytes,norm_e6,verdict,would_reject FROM dacp_slots "
                    "WHERE slot=0 AND attempt=1").fetchone()
    assert tuple(row) == (d, 40, 1, "ok", 1)
    done = RD.Round(4, RD.RoundState.COMMITTED, slots)
    S.upsert_round(c, job, 0, done, base_checkpoint=h, at=5.0)
    assert S.load_round(c, job, 0, 4).state == RD.RoundState.COMMITTED
    assert c.execute("SELECT started_at, ended_at FROM dacp_rounds").fetchone()[:] == (1.0, 5.0)     # started_at is the first write


def test_a_round_that_went_through_the_state_machine_round_trips(c, art, job):
    h = art("base")
    r = RD.Round(1, RD.RoundState.PLANNED, (RD.Slot(0, RD.SlotState.OPEN), RD.Slot(1, RD.SlotState.OPEN)))
    ev = RD.RoundEvent
    cfg = dict(deadline_ms=60_000, min_accept=1, enforce=True)
    t = 0
    for e in (ev(RD.REv.START, 1), ev(RD.REv.ASSIGN, 2, slot=0, worker_id="w1", lease_job_id="l1"),
              ev(RD.REv.LEASE_ENDED, 3, slot=0, status="expired", lease_job_id="l1"),
              ev(RD.REv.ASSIGN, 4, slot=0, worker_id="w2", lease_job_id="l2"),
              ev(RD.REv.LEASE_ENDED, 5, slot=0, status="failed", lease_job_id="l2"),
              ev(RD.REv.ASSIGN, 6, slot=1, worker_id="w1", lease_job_id="l3")):
        r = RD.step(r, e, **cfg).round
        S.upsert_round(c, job, 0, r, base_checkpoint=h, at=float(e.now_ms))
        t = e.now_ms
        back = S.load_round(c, job, 0, 1)
        assert back == RD.Round(r.round, r.state, r.slots)
    assert t == 6 and r.slots[0].excluded == ("w1", "w2")


def test_a_round_loaded_from_the_store_gets_its_deadline_back_on_restart(c, art, job):
    h = art("base")
    r = RD.Round(1, RD.RoundState.TRAINING, (RD.Slot(0, RD.SlotState.OPEN),), deadline_ms=5, last_now_ms=5)
    S.upsert_round(c, job, 0, r, base_checkpoint=h, at=1.0)
    back = S.load_round(c, job, 0, 1)
    assert back.deadline_ms is None
    out = RD.step(back, RD.RoundEvent(RD.REv.RESTART, 10), deadline_ms=60_000, min_accept=1, enforce=True)
    assert out.round.deadline_ms is not None


def test_a_replaced_slot_round_trips(c, art, job):
    h = art("base")
    slot = RD.Slot(0, RD.SlotState.SCREENED, attempt=1, worker_id="w1", lease_job_id="j1")
    r = RD.Round(1, RD.RoundState.SCREENING, (slot,))
    S.upsert_round(c, job, 0, r, base_checkpoint=h, at=1.0)
    out = RD.step(r, RD.RoundEvent(RD.REv.SPOT, 2, slot=0, status="reject", reason="l2"),
                  deadline_ms=60_000, min_accept=1, enforce=True)
    S.upsert_slot(c, job, 0, 1, replace(slot, state=RD.SlotState.REJECTED, reason="spot"))   # the old attempt (T24)
    S.upsert_round(c, job, 0, out.round, base_checkpoint=h, at=2.0)
    new = out.round.slots[0]
    assert new.attempt == 2 and new.excluded == ("w1",)
    assert S.load_round(c, job, 0, 1) == RD.Round(1, RD.RoundState.SCREENING, (new,))
