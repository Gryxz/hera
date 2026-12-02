"""W4.2: pure scheduler (DHCA v2 section 3), exactly-once acceptance (section 4) and the W4.1 review
follow-up on the lease machine. Invented workers, jobs and hashes only."""
from __future__ import annotations

import ast
import copy
import json
import sqlite3
import time
from dataclasses import replace
from pathlib import Path

import pytest

from hera.artifacts import gc, index, manifest
from hera.artifacts.store import LocalArtifactStore
from hera.dhca import policies, scheduler as S
from hera.dhca.leases import Ev, Event, Lease, LeaseConfig, LeaseError, State, coordinator_step
from hera.store import db

GIB = 1024 ** 3
JOB = "0f8e2a1c-3b4d-4e5f-8a9b-0c1d2e3f4a5b"
TASK = "7a6b5c4d-3e2f-4a1b-9c8d-7e6f5a4b3c2d"
N1, N2 = "11" * 32, "22" * 32
MANIFEST, OTHER = "b" * 64, "c" * 64
VERSIONS = S.Versions(worker_program_versions=("0.3.0",))
CFG = LeaseConfig()


def record(wid, **over):
    r = {"worker_id": wid, "schema_version": 1, "protocol_version": 1, "worker_program_version": "0.3.0",
         "probe_time_ms": 1_700_000_000_000, "probe_hash": "d" * 64, "os": "linux", "arch": "x86_64",
         "sandbox_mechanism": "bwrap", "sandbox_ok": True, "cpu_cores": 16, "total_ram_bytes": 64 * GIB,
         "free_ram_bytes_at_probe": 48 * GIB, "backends": ["cuda", "cpu"],
         "gpus": [{"vendor": "nvidia", "vram_bytes": 24 * GIB, "unified_memory": False}],
         "runtimes": [{"name": "llama.cpp", "version": "4100"}], "mode": "jobs"}
    r.update(over)
    return r


def config(wid, labels=("public", "proprietary"), enabled=True):
    return S.WorkerConfig(worker_id=wid, endpoint_url=f"https://{wid}.lan:7443", cert_fingerprint="f" * 64,
                          allowed_labels=labels, enabled=enabled)


MAC = record("mac-1", os="darwin", arch="arm64", backends=["metal", "cpu"], free_ram_bytes_at_probe=20 * GIB,
             gpus=[{"vendor": "apple", "vram_bytes": 0, "unified_memory": True}])
PC = record("pc-1")
SMALL = record("pc-2", gpus=[{"vendor": "nvidia", "vram_bytes": 8 * GIB, "unified_memory": False}])


def job(**over):
    base = dict(job_id=JOB, labels=("proprietary",), min_mem_bytes=6 * GIB)
    base.update(over)
    return S.JobRequirements(**base)


def snap(j=None, records=None, configs=None, in_flight=None, benchmarks=None, versions=VERSIONS):
    records = {"mac-1": MAC, "pc-1": PC, "pc-2": SMALL} if records is None else records
    configs = [config(w) for w in records] if configs is None else configs
    return S.build_snapshot(j or job(), configs, records, in_flight or {}, versions, benchmarks)


# -- DONE 4: same snapshot hash -> same assignment, ranked by policies.tuple_rank -------------------
def test_same_snapshot_same_assignment_and_hash():
    a = S.assign(snap())
    shuffled = S.build_snapshot(job(), [config("pc-2"), config("mac-1"), config("pc-1")],
                                {"pc-2": SMALL, "pc-1": PC, "mac-1": MAC}, {}, VERSIONS)
    b = S.assign(shuffled)
    c = S.assign(json.loads(S.canonical_json(snap())))                 # read back from the store form
    assert a == b == c
    assert a.snapshot_hash == S.snapshot_hash(shuffled) == b.snapshot_hash
    assert a.ranked == ("pc-1", "mac-1", "pc-2") and a.worker_id == "pc-1"   # headroom 18, 14, 2 GiB


def test_assignment_is_policies_tuple_rank(monkeypatch):
    calls = []
    real = policies.tuple_rank

    def spy(spec, views):
        calls.append((spec, tuple(views)))
        return real(spec, views)

    monkeypatch.setattr(policies, "tuple_rank", spy)
    a = S.assign(snap())
    assert len(calls) == 1
    spec, views = calls[0]
    assert a.ranked == tuple(real(spec, views))
    assert {v.worker_id: (v.backend, v.free_ram_bytes) for v in views} == {
        "pc-1": ("cuda", 24 * GIB), "pc-2": ("cuda", 8 * GIB), "mac-1": ("metal", 20 * GIB)}


def test_different_snapshot_different_hash_and_tie_break_by_worker_id():
    twins = {"pc-b": record("pc-b"), "pc-a": record("pc-a")}
    a = S.assign(snap(records=twins))
    assert a.ranked == ("pc-a", "pc-b")                                  # equal score: lexicographic id
    slower = S.assign(snap(records=twins, benchmarks={"pc-a": 500}))
    assert slower.ranked == ("pc-b", "pc-a") and slower.snapshot_hash != a.snapshot_hash


def test_best_backend_that_fits_is_used():
    # 30 GiB model: the 24 GiB GPU does not fit, but the worker's CPU path (48 GiB free RAM) does
    a = S.assign(snap(j=job(min_mem_bytes=30 * GIB)))
    assert a.ranked == ("pc-1", "pc-2") and dict(a.rejected) == {"mac-1": "memory"}


def test_assign_reads_no_clock_and_mutates_nothing():
    s = snap()
    before = copy.deepcopy(s)
    S.assign(s)
    assert s == before
    tree = ast.parse(Path(S.__file__).read_text(encoding="utf-8"))
    imported = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    imported |= {(n.module or "").split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert not imported & {"time", "datetime", "random", "secrets", "socket", "urllib", "http", "os"}


# -- DONE 5: trust fields come from coordinator config only ------------------------------------------
def test_worker_supplied_trust_fields_are_ignored():
    liar = record("pc-1", enabled=True, allowed_labels=["public", "proprietary", "sensitive"],
                  endpoint_url="https://evil.example:1", cert_fingerprint="0" * 64, pinned=True)
    s = snap(records={"pc-1": liar}, configs=[config("pc-1", labels=("public",), enabled=False)])
    w = s["workers"][0]
    assert not S.TRUST_FIELDS & set(w["record"]) and "pinned" not in w["record"]
    assert w["config"] == {"endpoint_url": "https://pc-1.lan:7443", "cert_fingerprint": "f" * 64,
                           "allowed_labels": ["public"], "enabled": False}
    a = S.assign(s)
    assert a.ranked == () and a.rejected == (("pc-1", "privacy:proprietary"),)
    a = S.assign(snap(j=job(labels=("public",)), records={"pc-1": liar},
                      configs=[config("pc-1", labels=("public",), enabled=False)]))
    assert a.rejected == (("pc-1", "disabled"),)
    honest = S.assign(snap(records={"pc-1": PC}, configs=[config("pc-1")]))
    assert honest.ranked == ("pc-1",)
    assert S.snapshot_hash(snap(records={"pc-1": liar}, configs=[config("pc-1")])) == honest.snapshot_hash


def test_trust_fields_read_from_the_workers_table(tmp_path):
    c = db.connect(tmp_path / "s.sqlite")
    c.execute("INSERT INTO workers VALUES('pc-1','the PC','https://10.0.0.2:7443',?,'[\"public\"]',0,'human:alex',1)",
              ("f" * 64,))
    (cfg,) = S.load_worker_configs(c)
    assert cfg == S.WorkerConfig("pc-1", "https://10.0.0.2:7443", "f" * 64, ("public",), False)
    a = S.assign(snap(j=job(labels=("public",)), records={"pc-1": record("pc-1", enabled=True)}, configs=[cfg]))
    assert a.rejected == (("pc-1", "disabled"),)
    c.close()


def test_sensitive_never_goes_to_a_remote_worker():
    j = job(labels=("sensitive",))
    local = replace(config("local", labels=("sensitive",)), endpoint_url="")
    a = S.assign(snap(j=j, records={"pc-1": PC, "local": record("local")},
                      configs=[config("pc-1", labels=("sensitive",)), local]))
    assert a.ranked == ("local",) and dict(a.rejected) == {"pc-1": "privacy:sensitive"}
    remote_local = config("local", labels=("sensitive",))             # named local, but with a remote URL
    a = S.assign(snap(j=j, records={"local": record("local")}, configs=[remote_local]))
    assert a.ranked == () and a.rejected == (("local", "privacy:sensitive"),)


@pytest.mark.parametrize("enabled", ["yes", 1, "true", None])
def test_enabled_counts_only_when_exactly_true(enabled):
    s = snap(j=job(labels=("public",)), records={"pc-1": PC}, configs=[replace(config("pc-1"), enabled=enabled)])
    assert s["workers"][0]["config"]["enabled"] is False
    assert S.assign(s).rejected == (("pc-1", "disabled"),)


@pytest.mark.parametrize("wid", ["PC-1", "pc_1", "pc.1", "pc 1", "", "a" * 33, "pc-1\n", 7])
def test_worker_id_format_is_enforced(wid, tmp_path):
    with pytest.raises(ValueError, match="a-z0-9-"):
        snap(records={}, configs=[replace(config("pc-1"), worker_id=wid)])
    c = db.connect(tmp_path / "s.sqlite")
    with pytest.raises(LeaseError, match="a-z0-9-"):
        S.save_lease(c, Lease(JOB, State.OFFERED, epoch=1, worker_id=wid or "x" * 40, lease_nonce=N1),
                     task_id=TASK, snapshot_hash="a" * 64, at=1.0)
    c.close()
    assert S.WORKER_ID.fullmatch("a" * 32) and S.WORKER_ID.fullmatch("pc-1")


# -- DONE 6: missing required capability field -> ineligible (default-deny) --------------------------
@pytest.mark.parametrize("field", sorted(S.REQUIRED_FIELDS))
def test_missing_required_field_is_ineligible(field):
    r = record("pc-1")
    del r[field]
    a = S.assign(snap(records={"pc-1": r}))
    assert a.ranked == () and a.rejected == (("pc-1", f"missing:{field}"),)
    assert "no eligible worker" in a.blocked_reason


@pytest.mark.parametrize("field,bad", [("sandbox_ok", 1), ("cpu_cores", True), ("free_ram_bytes_at_probe", 1.5),
                                       ("backends", ["cuda", "tpu"]), ("gpus", [{"vendor": "nvidia"}]),
                                       ("mode", "both"), ("probe_hash", "zz"), ("os", "")])
def test_malformed_required_field_is_ineligible(field, bad):
    a = S.assign(snap(records={"pc-1": record("pc-1", **{field: bad})}))
    assert a.rejected == (("pc-1", f"invalid:{field}"),)


def test_missing_optional_field_never_makes_a_worker_ineligible():
    r = record("pc-1", power_class="sideways", extra_unknown={"x": 1})
    assert "max_concurrent" not in r and "disk_free_bytes" not in r
    assert S.assign(snap(records={"pc-1": r})).ranked == ("pc-1",)


def test_worker_without_a_record_or_config():
    a = S.assign(S.build_snapshot(job(), [config("pc-1")], {"pc-9": PC}, {}, VERSIONS))
    assert a.rejected == (("pc-1", "no_capability_record"),)
    assert [w["worker_id"] for w in S.build_snapshot(job(), [], {"pc-1": PC}, {}, VERSIONS)["workers"]] == []


# -- hard filter, each predicate names its reason ---------------------------------------------------
@pytest.mark.parametrize("over,j,reason", [
    ({"worker_id": "pc-x"}, {}, "worker_id_mismatch"),
    ({"protocol_version": 2}, {}, "version_mismatch"),
    ({"schema_version": 2}, {}, "version_mismatch"),
    ({"worker_program_version": "0.2.9"}, {}, "version_mismatch"),
    ({}, {"os": ("darwin",)}, "os_arch"),
    ({}, {"arch": ("arm64",)}, "os_arch"),
    ({}, {"backends": ("metal",)}, "backend"),
    ({}, {"runtime": "vllm"}, "runtime"),
    ({}, {"runtime": "llama.cpp", "runtime_version": "4200"}, "runtime"),
    ({"free_ram_bytes_at_probe": 10 * GIB}, {"min_mem_bytes": 22 * GIB}, "memory"),
    ({"sandbox_mechanism": "none"}, {}, "sandbox"),
    ({"sandbox_ok": False}, {}, "sandbox"),
    ({"mode": "serve"}, {}, "mode"),
    ({}, {"labels": ("proprietary", "personal")}, "privacy:personal"),
    ({}, {"labels": ("secret",)}, "privacy:secret"),
])
def test_hard_filter_reasons(over, j, reason):
    a = S.assign(snap(j=job(**j), records={"pc-1": record("pc-1", **over)}))
    assert a.ranked == () and a.rejected == (("pc-1", reason),)


def test_memory_headroom_is_the_policy_constant():
    fits = 24 * GIB * 100 // (100 + policies.MEMORY_HEADROOM_PERCENT)
    assert S.assign(snap(j=job(min_mem_bytes=fits, backends=("cuda",)), records={"pc-1": PC})).ranked == ("pc-1",)
    a = S.assign(snap(j=job(min_mem_bytes=fits + 1, backends=("cuda",)), records={"pc-1": PC}))
    assert a.rejected == (("pc-1", "memory"),)


def test_in_flight_from_sqlite_reaches_max_concurrent(tmp_path):
    c = db.connect(tmp_path / "s.sqlite")
    h = S.record_snapshot(c, snap(), 1.0)
    S.save_lease(c, Lease("j-other", State.OFFERED, epoch=1, worker_id="pc-1", lease_nonce=N1),
                 task_id=TASK, snapshot_hash=h, at=1.0)
    counts = S.in_flight_counts(c)
    assert counts == {"pc-1": 1}
    a = S.assign(snap(in_flight=counts))
    assert dict(a.rejected) == {"pc-1": "at_max_concurrent"} and a.ranked == ("mac-1", "pc-2")
    two = S.assign(snap(records={"pc-1": record("pc-1", max_concurrent=2)}, in_flight=counts))
    assert two.ranked == ("pc-1",)
    c.close()


def test_orphaned_held_lease_is_not_counted_after_the_orphan_window(tmp_path):
    c = db.connect(tmp_path / "s.sqlite")
    h = S.record_snapshot(c, snap(), 1.0)
    S.save_lease(c, Lease("j-other", State.OFFERED, epoch=1, worker_id="pc-1", lease_nonce=N1),
                 task_id=TASK, snapshot_hash=h, at=1.0)
    assert S.in_flight_counts(c, now=100.0) == {"pc-1": 1}
    assert S.in_flight_counts(c, now=1.0 + S.ORPHAN_AFTER_S + 1) == {}
    c.close()


def test_busy_at_dispatch_moves_down_the_frozen_list():
    a = S.assign(snap())
    assert S.next_candidate(a, set()) == "pc-1"
    assert S.next_candidate(a, {"pc-1"}) == "mac-1"
    assert S.next_candidate(a, ["pc-1", "pc-2", "mac-1"]) is None


def test_bad_inputs_refused():
    for bad in (job(labels=()), job(min_mem_bytes=-1), job(job_id="")):
        with pytest.raises(ValueError):
            snap(j=bad)
    with pytest.raises(ValueError):
        snap(benchmarks={"pc-1": 0})
    with pytest.raises(ValueError):
        S.build_snapshot(job(), [config("pc-1"), config("pc-1")], {}, {}, VERSIONS)


# -- DONE 2 and 3: compare-and-set acceptance -------------------------------------------------------
@pytest.fixture
def c(tmp_path):
    conn = db.connect(tmp_path / "state.sqlite")
    for h in (MANIFEST, OTHER):
        conn.execute("INSERT INTO artifacts(hash,kind,size,created,label,origin) VALUES(?,?,?,?,?,?)",
                     (h, "manifest", 3, 1.0, "proprietary", "worker:pc-1"))
    yield conn
    conn.close()


def drive(c, events, lease=None, snapshot_hash=None):
    """Run the pure machine and persist every step, as the coordinator does."""
    lease = lease or Lease(JOB)
    for e in events:
        step = coordinator_step(lease, e, CFG)
        lease = step.lease
        if lease.state is not State.ACCEPTED and (lease.epoch > 0):
            S.save_lease(c, lease, task_id=TASK, at=float(e.now_ms), snapshot_hash=snapshot_hash,
                         polled=e.kind is Ev.POLL_REPLY)
    return lease


def to_collecting(c, nonce=N1, t0=0, lease=None):
    h = S.record_snapshot(c, snap(), 1.0)
    lease = lease or Lease(JOB)
    epoch = lease.epoch + 1
    return drive(c, [Event(Ev.PICK, t0, worker_id="pc-1", lease_nonce=nonce),
                     Event(Ev.OFFER_REPLY, t0 + 10, status="accepted", epoch=epoch),
                     Event(Ev.POLL_REPLY, t0 + 20, status="done", epoch=epoch)], lease, h)


def results(c):
    return [tuple(r) for r in c.execute("SELECT * FROM job_results")]


def events(c):
    return [(r[0], json.loads(r[1])) for r in c.execute("SELECT kind, detail_json FROM task_events "
                                                       "WHERE task_id=? ORDER BY seq", (TASK,))]


def test_accept_in_one_transaction(c):
    lease = to_collecting(c)
    assert lease.state is State.COLLECTING
    assert S.accept_result(c, job_id=JOB, epoch=1, output_manifest_hash=MANIFEST, at=5.0) is True
    assert results(c) == [(JOB, 1, MANIFEST, 5.0)]
    assert c.execute("SELECT state FROM job_leases").fetchone()[0] == "ACCEPTED"
    assert events(c) == [("result_accepted", {"job_id": JOB, "epoch": 1, "worker_id": "pc-1",
                                              "output_manifest_hash": MANIFEST})]
    assert coordinator_step(lease, Event(Ev.VERIFIED, 30, status="accepted")).lease.state is State.ACCEPTED


def _stale(c, epoch):
    assert S.accept_result(c, job_id=JOB, epoch=epoch, output_manifest_hash=OTHER, at=9.0) is False
    assert results(c) == []
    assert events(c)[-1] == ("result_rejected_stale", {"job_id": JOB, "epoch": epoch, "payload_hash": OTHER})


def test_result_under_an_expired_lease_is_rejected(c):
    lease = to_collecting(c)
    drive(c, [Event(Ev.TICK, 20 + CFG.ttl_ms)], lease)                 # COLLECTING expires on tick
    assert c.execute("SELECT state FROM job_leases").fetchone()[0] == "EXPIRED"
    _stale(c, 1)


def test_result_under_a_superseded_lease_is_rejected(c):
    lease = to_collecting(c)
    lease = drive(c, [Event(Ev.RESULT_REPLY, 30, status="fenced", epoch=1)], lease)
    t = lease.retry_at_ms
    lease = drive(c, [Event(Ev.TICK, t)], lease)
    assert lease.state is State.QUEUED
    lease = to_collecting(c, nonce=N2, t0=t, lease=lease)               # re-offered under epoch 2
    assert (lease.epoch, lease.state) == (2, State.COLLECTING)
    _stale(c, 1)                                                         # the epoch-1 result is superseded
    assert S.accept_result(c, job_id=JOB, epoch=2, output_manifest_hash=MANIFEST, at=10.0) is True


def test_result_with_a_stale_or_future_epoch_is_rejected(c):
    to_collecting(c)
    for e in (2, 7):
        assert S.accept_result(c, job_id=JOB, epoch=e, output_manifest_hash=OTHER, at=9.0) is False
    assert results(c) == []
    assert tuple(c.execute("SELECT state, epoch FROM job_leases").fetchone()) == ("COLLECTING", 1)


def test_result_before_collecting_is_rejected(c):
    h = S.record_snapshot(c, snap(), 1.0)
    drive(c, [Event(Ev.PICK, 0, worker_id="pc-1", lease_nonce=N1),
              Event(Ev.OFFER_REPLY, 10, status="accepted", epoch=1)], snapshot_hash=h)
    _stale(c, 1)


def test_second_result_for_one_job_is_rejected(c):
    to_collecting(c)
    assert S.accept_result(c, job_id=JOB, epoch=1, output_manifest_hash=MANIFEST, at=5.0) is True
    assert S.accept_result(c, job_id=JOB, epoch=1, output_manifest_hash=OTHER, at=6.0) is False
    for verb in ("INSERT", "INSERT OR REPLACE", "REPLACE", "INSERT OR IGNORE"):
        try:
            c.execute(f"{verb} INTO job_results(job_id,epoch,output_manifest_hash,accepted_at) VALUES(?,?,?,?)",
                      (JOB, 1, OTHER, 7.0))
        except sqlite3.IntegrityError:
            pass
        else:
            assert verb == "INSERT OR IGNORE"                            # ignored, never replaced
    assert results(c) == [(JOB, 1, MANIFEST, 5.0)]
    assert [k for k, _ in events(c)] == ["result_accepted", "result_rejected_stale"]


def test_unknown_job_and_bad_arguments(c):
    assert S.accept_result(c, job_id="nope", epoch=1, output_manifest_hash=MANIFEST, at=1.0) is False
    for kw in ({"epoch": 0}, {"epoch": True}, {"output_manifest_hash": "B" * 64}):
        with pytest.raises(ValueError):
            S.accept_result(c, **{"job_id": JOB, "epoch": 1, "output_manifest_hash": MANIFEST, "at": 1.0, **kw})


def test_injected_insert_failure_inside_a_caller_transaction_leaves_no_half_acceptance(c):
    to_collecting(c)
    c.execute("CREATE TEMP TRIGGER inject BEFORE INSERT ON job_results BEGIN SELECT RAISE(ABORT, 'injected'); END")
    c.execute("BEGIN IMMEDIATE")                                         # the caller's own transaction
    with pytest.raises(sqlite3.IntegrityError, match="injected"):
        S.accept_result(c, job_id=JOB, epoch=1, output_manifest_hash=MANIFEST, at=5.0)
    assert c.in_transaction                                              # the caller's transaction is left to it
    assert c.execute("SELECT state FROM job_leases").fetchone()[0] == "COLLECTING"
    c.execute("COMMIT")
    assert c.execute("SELECT state FROM job_leases").fetchone()[0] == "COLLECTING"
    assert results(c) == [] and events(c) == []
    c.execute("DROP TRIGGER temp.inject")
    c.execute("BEGIN IMMEDIATE")
    assert S.accept_result(c, job_id=JOB, epoch=1, output_manifest_hash=MANIFEST, at=6.0) is True
    c.execute("COMMIT")
    assert results(c) == [(JOB, 1, MANIFEST, 6.0)]


def test_failed_insert_rolls_the_acceptance_back(c):
    to_collecting(c)
    with pytest.raises(sqlite3.IntegrityError):                          # manifest not in the artifact index
        S.accept_result(c, job_id=JOB, epoch=1, output_manifest_hash="e" * 64, at=5.0)
    assert c.execute("SELECT state FROM job_leases").fetchone()[0] == "COLLECTING" and events(c) == []
    assert not c.in_transaction


def test_save_lease_rules(c):
    with pytest.raises(LeaseError, match="snapshot hash"):
        S.save_lease(c, Lease(JOB, State.OFFERED, epoch=1, worker_id="pc-1", lease_nonce=N1), task_id=TASK, at=1.0)
    lease = to_collecting(c)
    with pytest.raises(LeaseError, match="accept_result"):
        S.save_lease(c, replace(lease, state=State.ACCEPTED), task_id=TASK, at=2.0)
    with pytest.raises(LeaseError, match="another task"):
        S.save_lease(c, lease, task_id="other", at=2.0)
    S.save_lease(c, replace(lease, state=State.EXPIRED), task_id=TASK, at=3.0)
    with pytest.raises(sqlite3.IntegrityError, match="never comes back"):
        S.save_lease(c, lease, task_id=TASK, at=4.0)
    assert not c.in_transaction


def test_restart_reads_the_lease_back(c):
    lease = to_collecting(c)
    back = S.load_lease(c, JOB)
    assert (back.state, back.epoch, back.worker_id, back.lease_nonce, back.attempt_no) == (
        lease.state, lease.epoch, "pc-1", N1, 1)
    step = coordinator_step(back, Event(Ev.RESTART, 0), CFG)
    assert step.actions == ("fetch_result",) and step.lease.deadline_ms == CFG.ttl_ms
    assert S.load_lease(c, "nope") is None
    row = c.execute("SELECT granted_at, last_poll_at, snapshot_hash FROM job_leases").fetchone()
    assert tuple(row) == (0.0, 20.0, S.snapshot_hash(snap()))


def test_snapshot_stored_under_its_hash(c):
    s = snap()
    h = S.record_snapshot(c, s, 1.0)
    assert S.record_snapshot(c, s, 2.0) == h                             # same content again: no-op
    stored = json.loads(c.execute("SELECT snapshot_json FROM capability_snapshots WHERE hash=?", (h,)).fetchone()[0])
    assert S.assign(stored) == S.assign(s)


# -- DONE 7: W4.1 review follow-up on the lease machine ----------------------------------------------
T0 = 1_000
COLL = Lease(JOB, State.COLLECTING, epoch=2, worker_id="pc-1", lease_nonce=N1, deadline_ms=T0 + CFG.ttl_ms,
             started_ms=T0, last_now_ms=T0)
OFFERED = Lease(JOB, State.OFFERED, epoch=2, worker_id="pc-1", lease_nonce=N1, deadline_ms=T0 + CFG.ack_window_ms,
                last_now_ms=T0)


@pytest.mark.parametrize("start,event,state,actions,log", [
    (COLL, Event(Ev.TICK, T0 + CFG.ttl_ms), State.EXPIRED, ("send_release",), ("lease_expired",)),
    (COLL, Event(Ev.TICK, T0 + CFG.ttl_ms - 1), State.COLLECTING, (), ()),
    (replace(COLL, deadline_ms=T0 + 10 * CFG.max_lease_total_ms), Event(Ev.TICK, T0 + CFG.max_lease_total_ms),
     State.EXPIRED, ("send_release",), ("lease_expired",)),
    (COLL, Event(Ev.RESULT_REPLY, T0 + 5, status="fenced", epoch=2), State.EXPIRED, (), ("lease_expired",)),
    (COLL, Event(Ev.RESULT_REPLY, T0 + 5, status="unknown_job", epoch=2), State.EXPIRED, (), ("lease_expired",)),
    (COLL, Event(Ev.RESULT_REPLY, T0 + 5, status="fenced", epoch=1), State.COLLECTING, (), ("stale_reply",)),
    (COLL, Event(Ev.RESULT_REPLY, T0 + 5, status="ok", epoch=2), State.COLLECTING, (), ()),
    (COLL, Event(Ev.RESULT_REPLY, T0 + 5, status="not_done", epoch=2), State.COLLECTING, (), ()),
    (replace(COLL, state=State.ACCEPTED), Event(Ev.RESULT_REPLY, T0, status="ok", epoch=2), State.ACCEPTED,
     ("ack",), ()),
    (OFFERED, Event(Ev.TRANSPORT_ERROR, T0 + 3, epoch=1, may_have_arrived=False), State.OFFERED, (), ()),
    (OFFERED, Event(Ev.TRANSPORT_ERROR, T0 + 3, epoch=1, may_have_arrived=True), State.OFFERED, (), ()),
    (OFFERED, Event(Ev.TRANSPORT_ERROR, T0 + 3, epoch=2, may_have_arrived=False), State.EXPIRED, (),
     ("lease_expired",)),
    (OFFERED, Event(Ev.TRANSPORT_ERROR, T0 + 3, epoch=2, may_have_arrived=True), State.OFFERED_UNSURE,
     ("poll",), ()),
])
def test_lease_follow_up(start, event, state, actions, log):
    step = coordinator_step(start, event, CFG)
    assert (step.lease.state, step.actions, step.log) == (state, actions, log)
    if state is start.state:
        assert step.lease.deadline_ms == start.deadline_ms


def test_collecting_gets_its_own_deadline():
    running = replace(COLL, state=State.RUNNING)
    step = coordinator_step(running, Event(Ev.POLL_REPLY, T0 + 500, status="done", epoch=2), CFG)
    assert (step.lease.state, step.lease.deadline_ms, step.lease.started_ms) == (
        State.COLLECTING, T0 + 500 + CFG.ttl_ms, T0)
    unsure = replace(OFFERED, state=State.OFFERED_UNSURE)
    step = coordinator_step(unsure, Event(Ev.POLL_REPLY, T0 + 7, status="done", epoch=2), CFG)
    assert (step.lease.deadline_ms, step.lease.started_ms) == (T0 + 7 + CFG.ttl_ms, T0 + 7)
    restarted = coordinator_step(COLL, Event(Ev.RESTART, T0 + 9), CFG).lease
    assert restarted.deadline_ms == T0 + 9 + CFG.ttl_ms


def test_unknown_result_reply_status_raises():
    with pytest.raises(LeaseError):
        coordinator_step(COLL, Event(Ev.RESULT_REPLY, T0, status="maybe", epoch=2), CFG)


# -- gc: an accepted job result keeps its manifest and every file listed in it ----------------------
def test_gc_apply_keeps_a_job_result_manifest_and_its_members(c, tmp_path):
    assert ("job_results", "output_manifest_hash") in index.REFERENCING_TABLES
    objs = LocalArtifactStore(tmp_path / "objects")
    out = tmp_path / "out"
    (out / "logs").mkdir(parents=True)
    (out / "result.json").write_bytes(b'{"invented": true}')
    (out / "logs" / "run.txt").write_bytes(b"invented log line")
    tree = manifest.put_tree(objs, out)
    members = [e["sha256"] for e in manifest.load_tree(objs, tree)]
    for h in members:
        index.record(c, objs, h, kind="worker-output", label="proprietary", origin="worker:pc-1")
    index.record(c, objs, tree, kind="manifest", label="proprietary", origin="worker:pc-1")
    spare = objs.put(b"invented unreferenced output")
    index.record(c, objs, spare, kind="worker-output", label="public", origin="worker:pc-1")
    to_collecting(c)
    assert S.accept_result(c, job_id=JOB, epoch=1, output_manifest_hash=tree, at=5.0) is True
    plan = gc.plan(c, objs, now=time.time() + 10 * gc.GRACE_SECONDS)      # past the grace period
    assert {cand.ident for cand in plan.candidates} & {tree, *members} == set()
    removed, skipped = gc.apply(c, plan)
    assert spare in {r.ident for r in removed} and not skipped
    for h in (tree, *members):
        assert index.get(c, h) is not None and objs.get(h)
    assert manifest.verify_tree(objs, tree) is True
