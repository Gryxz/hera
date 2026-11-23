"""W4.2c: `E[C]` ranking behind a flag (architecture sections 5.1 and 5.3). Invented workers, jobs,
estimates and hashes only. Every time and speed below is invented, not measured."""
from __future__ import annotations

import ast
import copy
import json
import time
import tomllib
from dataclasses import replace
from fractions import Fraction
from pathlib import Path

import pytest

from hera.dhca import policies, reliability as R, scheduler as S
from hera.store import db

GIB = 1024 ** 3
JOB = "0f8e2a1c-3b4d-4e5f-8a9b-0c1d2e3f4a5b"
VERSIONS = S.Versions(worker_program_versions=("0.3.0",))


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


LOCAL_CFG = S.WorkerConfig(S.LOCAL_WORKER_ID, "", "", S.LABELS, True)
MAC = record("mac-1", os="darwin", arch="arm64", backends=["metal", "cpu"], free_ram_bytes_at_probe=20 * GIB,
             gpus=[{"vendor": "apple", "vram_bytes": 0, "unified_memory": True}])
PC = record("pc-1")
SMALL = record("pc-2", gpus=[{"vendor": "nvidia", "vram_bytes": 8 * GIB, "unified_memory": False}])
THREE = {"mac-1": MAC, "pc-1": PC, "pc-2": SMALL}


def job(**over):
    base = dict(job_id=JOB, labels=("proprietary",), min_mem_bytes=6 * GIB)
    base.update(over)
    return S.JobRequirements(**base)


def case(name):
    """(job, configs, records, in_flight, benchmarks) for one named case of the flag-off table."""
    j, recs, cfgs, inf, bench = job(), THREE, None, {}, None
    if name == "twins_tie":
        recs = {"pc-b": record("pc-b"), "pc-a": record("pc-a")}
    elif name == "twins_slow_a":
        recs, bench = {"pc-b": record("pc-b"), "pc-a": record("pc-a")}, {"pc-a": 500}
    elif name == "big_model":
        j = job(min_mem_bytes=30 * GIB)
    elif name == "pc1_busy":
        inf = {"pc-1": 1}
    elif name == "metal_only":
        j = job(backends=("metal",))
    elif name == "pc2_disabled":
        cfgs = [config("mac-1"), config("pc-1"), config("pc-2", enabled=False)]
    elif name == "speed_gap":
        bench = {"pc-1": 3000, "mac-1": 1000, "pc-2": 300}
    elif name == "sensitive_local":
        j, recs = job(labels=("sensitive",)), {"pc-1": PC, "local": record("local")}
        cfgs = [config("pc-1", labels=("sensitive",)), LOCAL_CFG]
    elif name == "public_with_local":
        j = job(labels=("public",))
        recs = {**THREE, "local": record("local", free_ram_bytes_at_probe=16 * GIB, backends=["cpu"], gpus=[])}
        cfgs, bench = [config(w) for w in THREE] + [LOCAL_CFG], {"local": 800, "pc-1": 2000}
    elif name == "none_eligible":
        j = job(min_mem_bytes=60 * GIB)
    cfgs = [config(w) for w in recs] if cfgs is None else cfgs
    return j, cfgs, recs, inf, bench


def snap(name, **kw):
    j, cfgs, recs, inf, bench = case(name)
    return S.build_snapshot(j, cfgs, recs, inf, VERSIONS, bench, **kw)


def full_inputs(name, **over):
    """EcInputs with an estimate, latency and bandwidth for every configured worker of a case."""
    ids = [c.worker_id for c in case(name)[1]]
    base = dict(work_ms=90_000, lease_detect_ms=30_000, bytes_moved=20_000_000, verify_ms=2_000,
                reliability={w: 950 for w in ids}, latency_ms={w: 50 for w in ids},
                bandwidth_bps={w: 100_000_000 for w in ids})
    base.update(over)
    return S.EcInputs(**base)


# -- DONE 1: flag off -> assignments identical to W4.2 ----------------------------------------------
# (case, ranked, rejected, snapshot hash). Captured from W4.2's scheduler at d986a1d before this unit
# changed a line: the flag-off snapshot is byte-identical, so the hash is identical too.
W42_TABLE = [
    ("three_workers", ("pc-1", "mac-1", "pc-2"), (),
     "9b2896e82d80dcdce4dd6b3c81bb5017afac28c442085472a8e9a4df70a2b29c"),
    ("twins_tie", ("pc-a", "pc-b"), (),
     "60ef97d4e8a43db2a912d26b47f133b150062609c82bd423cacafdd27eda8bf7"),
    ("twins_slow_a", ("pc-b", "pc-a"), (),
     "7e72ee45cf91cf3c33609e7e8cfdd682b5c531804e201160589c00f4b9ae3f5d"),
    ("big_model", ("pc-1", "pc-2"), (("mac-1", "memory"),),
     "7e914e77eab3892383ca2b394e4713ddb65c7dbbf8d11ab7b5ff7e4639667d98"),
    ("pc1_busy", ("mac-1", "pc-2"), (("pc-1", "at_max_concurrent"),),
     "204f3166f29a2ed269c70065ef99c3c09c6b132736a3c976fb8cb6a4f0161c4c"),
    ("metal_only", ("mac-1",), (("pc-1", "backend"), ("pc-2", "backend")),
     "6ecb975fae94b19a31c083941ae8aa1c82336593d7eacfafc9816ffa69f00551"),
    ("pc2_disabled", ("pc-1", "mac-1"), (("pc-2", "disabled"),),
     "493f1242fe5781e95ef25fcc49c95f9d1e8a29efa3b04d5e976f1405dec52949"),
    ("speed_gap", ("pc-1", "mac-1", "pc-2"), (),
     "a37ec2192d4885b02f0ee36cf1585bccb14aed4d468ca1d07888e7d59889dc12"),
    ("sensitive_local", ("local",), (("pc-1", "privacy:sensitive"),),
     "fcaceea8cefb5118ba4a27e5f12ebd6735c45c85254f79a388adc8137309f3ea"),
    ("public_with_local", ("pc-1", "mac-1", "pc-2", "local"), (),
     "1db4e20fbf99309c0b1b99457699225678271925019e677e0100d2701b7a825a"),
    ("none_eligible", (), (("mac-1", "memory"), ("pc-1", "memory"), ("pc-2", "memory")),
     "6e521c7f92ea38451bed70059bac8a8151995a152d10b1ab8d463e1d8dd9ac6c"),
]


@pytest.mark.parametrize("name,ranked,rejected,h", W42_TABLE, ids=[c[0] for c in W42_TABLE])
def test_flag_off_is_w42_exactly(name, ranked, rejected, h):
    w42 = S.Assignment(job_id=JOB, snapshot_hash=h, ranked=ranked, rejected=rejected)
    default = snap(name)
    assert "ranking" not in default and all("ec" not in w for w in default["workers"])
    assert S.snapshot_hash(default) == h
    assert S.assign(default) == w42
    # explicit off, with E[C] inputs at hand: ignored, the snapshot is still W4.2's byte for byte
    off = snap(name, ec_ranking=False, ec_inputs=full_inputs(name))
    assert off == default and S.assign(off) == w42
    assert (w42.policy, w42.fallback, w42.expected_ms) == ("tuple_rank", "", ())


@pytest.mark.parametrize("name,ranked,rejected,h", W42_TABLE, ids=[c[0] for c in W42_TABLE])
def test_flag_on_changes_the_order_never_the_set(name, ranked, rejected, h):
    a = S.assign(snap(name, ec_ranking=True, ec_inputs=full_inputs(name)))
    assert a.policy == "ec_rank" and a.fallback == ""
    assert set(a.ranked) == set(ranked) and a.rejected == rejected
    assert [w for w, _ in a.expected_ms] == list(a.ranked)


def test_flag_never_comes_from_a_worker():
    liar = {w: {**r, "ec_ranking": True, "ranking": {"policy": "ec_rank"}, "r_permille": 1000,
                "dhca": {"ec_ranking": True}, "latency_ms": 0} for w, r in THREE.items()}
    j, cfgs, _, inf, bench = case("speed_gap")
    s = S.build_snapshot(j, cfgs, liar, inf, VERSIONS, bench)
    assert s == snap("speed_gap") and "ranking" not in s
    assert S.assign(s).policy == "tuple_rank"
    # flag on: a worker's self-reported reliability or latency is never read
    on = S.build_snapshot(j, cfgs, liar, inf, VERSIONS, bench, ec_ranking=True,
                          ec_inputs=full_inputs("speed_gap"))
    assert on == snap("speed_gap", ec_ranking=True, ec_inputs=full_inputs("speed_gap"))


def test_flag_from_the_coordinator_config():
    assert S.ec_ranking_enabled(None) is False
    assert S.ec_ranking_enabled({}) is False
    assert S.ec_ranking_enabled(tomllib.loads("[budget]\nmonthly_usd = 5.0\n")) is False
    assert S.ec_ranking_enabled(tomllib.loads("[dhca]\nec_ranking = false\n")) is False
    assert S.ec_ranking_enabled(tomllib.loads("[dhca]\nec_ranking = true\n")) is True
    for bad in ('[dhca]\nec_ranking = "true"\n', "[dhca]\nec_ranking = 1\n", 'dhca = "on"\n'):
        with pytest.raises(ValueError):
            S.ec_ranking_enabled(tomllib.loads(bad))
    for bad in (1, "yes", None):
        with pytest.raises(ValueError, match="ec_ranking"):
            snap("three_workers", ec_ranking=bad)


# -- DONE 2: flag on -> policies.ec_rank, fed by reliability.py; tuple fallback --------------------
def test_hand_computed_ec_ranking():
    """speed_gap workers (pc-1 3x, mac-1 1x, pc-2 0.3x), 90 s of reference work, 20 MB at 100 MB/s
    (200 ms), L = 50 ms, v = 2 s, D = 30 s; r: pc-1 900, mac-1 and pc-2 1000; pc-1 has 60 s queued.
      pc-1:  T = 60000 + 50 + 200 + 30000 + 2000 = 92250;  E = ceil((92250e3 + 100 * 30000) / 900) = 105834
      mac-1: T = 50 + 200 + 90000 + 2000 = 92250;          E = 92250
      pc-2:  T = 50 + 200 + 300000 + 2000 = 302250;        E = 302250
    tuple_rank puts pc-1 first (most headroom); E[C] sends the job to mac-1."""
    inputs = full_inputs("speed_gap", reliability={"pc-1": 900, "mac-1": 1000, "pc-2": 1000},
                         backlog_ms={"pc-1": 60_000})
    a = S.assign(snap("speed_gap", ec_ranking=True, ec_inputs=inputs))
    assert a.expected_ms == (("mac-1", 92_250), ("pc-1", 105_834), ("pc-2", 302_250))
    assert a.ranked == ("mac-1", "pc-1", "pc-2") and a.worker_id == "mac-1" and a.policy == "ec_rank"
    # no backlog: pc-1 T = 32250, E = ceil(35250e3 / 900) = 39167
    a = S.assign(snap("speed_gap", ec_ranking=True, ec_inputs=replace(inputs, backlog_ms={})))
    assert a.expected_ms == (("pc-1", 39_167), ("mac-1", 92_250), ("pc-2", 302_250))
    assert S.assign(snap("speed_gap")).ranked == ("pc-1", "mac-1", "pc-2")


def test_ranking_is_policies_ec_rank(monkeypatch):
    calls = []
    real = policies.ec_rank

    def spy(spec, views, backlog, d, v=0):
        calls.append((spec, tuple(views), dict(backlog), d, v))
        return real(spec, views, backlog, d, v)

    monkeypatch.setattr(policies, "ec_rank", spy)
    a = S.assign(snap("public_with_local", ec_ranking=True, ec_inputs=full_inputs("public_with_local")))
    (rspec, remote, _, d, v), (lspec, local, _, d2, v2) = calls
    assert {w.worker_id for w in remote} == {"mac-1", "pc-1", "pc-2"} and [w.worker_id for w in local] == ["local"]
    assert (rspec.work_ms, rspec.bytes_moved, d, v) == (90_000, 20_000_000, 30_000, 2_000)
    assert (lspec.bytes_moved, d2, v2) == (0, 30_000, 0)          # local: nothing to move, no extra verify
    assert all(policies.reliability_permille(w.alpha, w.beta) == 950 for w in remote)
    assert policies.reliability_permille(local[0].alpha, local[0].beta) == 1000
    assert (local[0].latency_ms, local[0].bandwidth_bps) == (0, 0)
    merged = sorted(real(rspec, remote, {}, d, v) + real(lspec, local, {}, d2, v2))
    assert dict(a.expected_ms) == dict((w, e) for e, w in merged)


def _outcome(n, wid, outcome, job_id=None):
    return R.Outcome(n=n, task_id="t", seq=n, job_id=job_id or f"j{n}", epoch=1, worker_id=wid, outcome=outcome)


def test_fed_by_reliability_estimates():
    outs = [_outcome(i, "pc-1", R.ACCEPTED) for i in range(1, 9)] + [_outcome(9, "pc-1", R.FAULT)]
    outs += [_outcome(10 + i, "mac-1", R.ACCEPTED) for i in range(20)]
    est = R.estimate_all(outs, ["pc-2"])                      # pc-2 has no outcome: the priors
    assert set(est) == {"mac-1", "pc-1", "pc-2"}
    assert est["pc-2"] == R.prior_estimate("pc-2")
    inputs = full_inputs("speed_gap", reliability=est)
    a = S.assign(snap("speed_gap", ec_ranking=True, ec_inputs=inputs))
    s = snap("speed_gap", ec_ranking=True, ec_inputs=inputs)
    assert {w["worker_id"]: w["ec"]["r_permille"] for w in s["workers"]} == {
        w: e.r_permille for w, e in est.items()}
    # the same per-mille values passed as ints give the same snapshot and assignment
    ints = replace(inputs, reliability={w: e.r_permille for w, e in est.items()})
    assert snap("speed_gap", ec_ranking=True, ec_inputs=ints) == s
    bench = {"pc-1": 3000, "mac-1": 1000, "pc-2": 300}
    spec = policies.JobSpec(JOB, 90_000, 20_000_000, 6 * GIB)
    for wid, e_ms in a.expected_ms:
        t = policies.attempt_time_ms(spec, policies.WorkerView(wid, "cuda", 0, bench[wid], 50, 100_000_000), 0, 2_000)
        assert e_ms == policies.expected_completion_ms(t, est[wid].r_permille, 30_000)
    assert est["pc-1"].r_permille < est["mac-1"].r_permille       # the fault costs pc-1 its lead
    assert a.ranked[0] == "mac-1"


def test_load_reliability_reads_the_store(tmp_path):
    c = db.connect(tmp_path / "s.sqlite")
    r = S.load_reliability(c, ["pc-1", "local"])
    assert r == {"pc-1": R.prior_estimate("pc-1").r_permille}      # the coordinator is not estimated
    c.close()


@pytest.mark.parametrize("over,reason", [
    ({"reliability": {"mac-1": 950, "pc-1": 950}}, "missing_estimate:pc-2"),
    ({"reliability": {}}, "missing_estimate:mac-1"),
    ({"bandwidth_bps": {"mac-1": 100_000_000, "pc-1": 100_000_000}}, "missing_bandwidth:pc-2"),
])
def test_missing_estimates_fall_back_to_tuple_rank(over, reason):
    a = S.assign(snap("speed_gap", ec_ranking=True, ec_inputs=full_inputs("speed_gap", **over)))
    w42 = S.assign(snap("speed_gap"))
    assert (a.ranked, a.rejected, a.policy, a.fallback, a.expected_ms) == (
        w42.ranked, w42.rejected, "tuple_rank", reason, ())


def test_no_inputs_falls_back_and_ineligible_workers_need_no_estimate():
    for name, ranked, rejected, _ in W42_TABLE:
        a = S.assign(snap(name, ec_ranking=True))
        assert (a.ranked, a.rejected, a.policy, a.fallback) == (ranked, rejected, "tuple_rank", "no_ec_inputs")
    # pc-2 is filtered out (no metal), so its missing estimate does not matter
    inputs = full_inputs("metal_only", reliability={"mac-1": 900})
    assert S.assign(snap("metal_only", ec_ranking=True, ec_inputs=inputs)).policy == "ec_rank"
    # no bytes to move (cache hit): bandwidth is not needed
    inputs = full_inputs("speed_gap", bytes_moved=0, bandwidth_bps={})
    assert S.assign(snap("speed_gap", ec_ranking=True, ec_inputs=inputs)).policy == "ec_rank"


def test_local_needs_no_estimate_and_zero_estimate_ranks_last():
    inputs = full_inputs("sensitive_local", reliability={})
    a = S.assign(snap("sensitive_local", ec_ranking=True, ec_inputs=inputs))
    assert (a.ranked, a.policy) == (("local",), "ec_rank")
    a = S.assign(snap("speed_gap", ec_ranking=True,
                      ec_inputs=full_inputs("speed_gap", reliability={"pc-1": 0, "mac-1": 950, "pc-2": 950})))
    assert a.ranked == ("mac-1", "pc-2", "pc-1") and a.policy == "ec_rank"   # r = 0 counts as 1 per-mille


def test_remote_ties_go_to_worker_id():
    j, cfgs, recs, inf, _ = case("twins_tie")
    a = S.assign(S.build_snapshot(j, cfgs, recs, inf, VERSIONS, ec_ranking=True, ec_inputs=full_inputs("twins_tie")))
    assert a.ranked == ("pc-a", "pc-b") and a.expected_ms[0][1] == a.expected_ms[1][1]


@pytest.mark.parametrize("over", [{"work_ms": -1}, {"lease_detect_ms": True}, {"verify_ms": 1.5},
                                  {"reliability": {"pc-1": 1001}}, {"reliability": {"pc-1": -1}},
                                  {"reliability": {"pc-1": True}}, {"reliability": {"pc-1": 0.9}},
                                  {"backlog_ms": {"pc-1": -5}}, {"latency_ms": {"pc-1": "50"}}])
def test_bad_ec_inputs_refused(over):
    with pytest.raises(ValueError):
        snap("three_workers", ec_ranking=True, ec_inputs=full_inputs("three_workers", **over))


# -- DONE 3: offload w* per architecture section 5.3 ------------------------------------------------
@pytest.mark.parametrize("s0,sj,lat,b,bw,v,w_star", [
    # w* = (L + b/B + v) * s0 * sj / (1000 * (sj - s0)), speeds per-mille, w in reference ms
    (1000, 2000, 100, 0, 0, 0, Fraction(200)),                 # 100 * 1000 * 2000 / (1000 * 1000)
    (1000, 3000, 50, 20_000_000, 100_000_000, 2_000, Fraction(3375)),   # (50 + 200 + 2000) * 3 / 2
    (1000, 3000, 50, 0, 100_000_000, 2_000, Fraction(3075)),   # cache hit: b = 0 lowers w*
    (500, 1000, 10, 0, 0, 0, Fraction(10)),                    # 10 * 500 * 1000 / (1000 * 500)
    (1000, 3000, 1, 0, 0, 0, Fraction(3, 2)),                  # not an integer: kept exact
    (1000, 1250, 0, 1_000_000, 10_000_000, 0, Fraction(500)),  # 100 ms transfer * 1000 * 1250 / 250000
])
def test_offload_break_even_hand_computed(s0, sj, lat, b, bw, v, w_star):
    got = S.offload_break_even(s0, sj, latency_ms=lat, bytes_moved=b, bandwidth_bps=bw, verify_ms=v)
    assert got == w_star
    # at w = w* both sides are equal: C_local = w * 1000 / s0 = L + b/B + v + w * 1000 / sj
    assert w_star * 1000 / s0 == lat + v + Fraction(b * 1000, bw or 1) + w_star * 1000 / sj
    assert not S.offloads(w_star, got)                          # equal -> stays local
    assert S.offloads(w_star + Fraction(1, 1000), got)
    assert not S.offloads(w_star - Fraction(1, 1000), got)


def test_offload_never_pays_for_a_machine_that_is_not_faster():
    assert S.offload_break_even(1000, 1000, latency_ms=0) is None
    assert S.offload_break_even(2000, 1000, latency_ms=0) is None
    assert S.offloads(10 ** 9, None) is False
    for kw in ({"latency_ms": -1}, {"latency_ms": 0, "bytes_moved": 5}, {"latency_ms": 0, "verify_ms": True}):
        with pytest.raises(ValueError):
            S.offload_break_even(1000, 2000, **kw)
    with pytest.raises(ValueError):
        S.offload_break_even(0, 2000, latency_ms=0)


def _local_vs_pc(work_ms, *, latency=100, bench=2000, b=0, v=0, local_backlog=0):
    recs = {"pc-1": PC, "local": record("local")}
    cfgs = [config("pc-1"), LOCAL_CFG]
    inputs = S.EcInputs(work_ms=work_ms, lease_detect_ms=30_000, bytes_moved=b, verify_ms=v,
                        reliability={"pc-1": 1000}, latency_ms={"pc-1": latency},
                        bandwidth_bps={"pc-1": 100_000_000}, backlog_ms={"local": local_backlog})
    s = S.build_snapshot(job(), cfgs, recs, {}, VERSIONS, {"local": 1000, "pc-1": bench},
                         ec_ranking=True, ec_inputs=inputs)
    return S.assign(s)


def test_assign_offloads_exactly_when_w_exceeds_w_star():
    """Local s0 = 1x, pc-1 2x with L = 100 ms, r = 1, Q = 0: w* = 200 ms. Even w keeps w / 2 an integer,
    so the integer-ms E[C] and the exact w* must agree on every case (odd w would round up by 0.5 ms)."""
    w_star = S.offload_break_even(1000, 2000, latency_ms=100)
    for w in range(150, 252, 2):
        a = _local_vs_pc(w)
        assert (a.worker_id == "pc-1") == S.offloads(w, w_star), w
    assert _local_vs_pc(200).worker_id == "local"               # C_remote == C_local: stays local
    assert _local_vs_pc(200).expected_ms == (("local", 200), ("pc-1", 200))
    assert _local_vs_pc(202).worker_id == "pc-1"
    assert _local_vs_pc(198).worker_id == "local"
    assert _local_vs_pc(150, local_backlog=1_000).worker_id == "pc-1"   # a busy coordinator offloads sooner


def test_assign_offload_with_transfer_verify_and_cache_hit():
    """s0 = 1x, sj = 3x, L = 50, 20 MB at 100 MB/s (200 ms), v = 2 s: w* = 3375; a cache hit: w* = 3075.
    w = 3300: remote 2250 + 1100 = 3350 > 3300 stays local; with the cache hit 2050 + 1100 = 3150 offloads.
    w = 3450: remote 2250 + 1150 = 3400 < 3450 offloads."""
    kw = dict(latency=50, bench=3000, v=2_000)
    assert S.offload_break_even(1000, 3000, latency_ms=50, bytes_moved=20_000_000, bandwidth_bps=100_000_000,
                                verify_ms=2_000) == 3375
    assert _local_vs_pc(3300, b=20_000_000, **kw).expected_ms == (("local", 3300), ("pc-1", 3350))
    assert _local_vs_pc(3450, b=20_000_000, **kw).worker_id == "pc-1"
    assert _local_vs_pc(3300, b=0, **kw).expected_ms == (("pc-1", 3150), ("local", 3300))


# -- DONE 4: same snapshot -> same assignment; no clock read ----------------------------------------
def test_same_snapshot_same_assignment():
    inputs = full_inputs("public_with_local", reliability={"pc-1": 700, "mac-1": 990, "pc-2": 999},
                         backlog_ms={"mac-1": 5_000})
    a = S.assign(snap("public_with_local", ec_ranking=True, ec_inputs=inputs))
    j, cfgs, recs, inf, bench = case("public_with_local")
    shuffled = S.build_snapshot(j, list(reversed(cfgs)), dict(reversed(list(recs.items()))), inf, VERSIONS,
                                dict(reversed(list(bench.items()))), ec_ranking=True,
                                ec_inputs=replace(inputs, reliability=dict(reversed(list(inputs.reliability.items())))))
    b = S.assign(shuffled)
    c = S.assign(json.loads(S.canonical_json(shuffled)))           # read back from the store form
    assert a == b == c and a.snapshot_hash == S.snapshot_hash(shuffled)
    assert a.policy == "ec_rank" and a.snapshot_hash != S.snapshot_hash(snap("public_with_local"))
    assert [S.assign(shuffled) for _ in range(3)] == [a, a, a]


def test_stored_snapshot_gives_the_same_assignment(tmp_path):
    conn = db.connect(tmp_path / "s.sqlite")
    s = snap("speed_gap", ec_ranking=True, ec_inputs=full_inputs("speed_gap"))
    h = S.record_snapshot(conn, s, 1.0)
    stored = json.loads(conn.execute("SELECT snapshot_json FROM capability_snapshots WHERE hash=?",
                                     (h,)).fetchone()[0])
    assert S.assign(stored) == S.assign(s) and S.assign(stored).policy == "ec_rank"
    conn.close()


def test_no_clock_read_and_nothing_mutated(monkeypatch):
    def boom(*_a, **_k):
        raise AssertionError("clock read")

    for name in ("time", "time_ns", "monotonic", "monotonic_ns", "perf_counter", "perf_counter_ns",
                 "process_time", "localtime", "gmtime"):
        monkeypatch.setattr(time, name, boom)
    j, cfgs, recs, inf, bench = case("public_with_local")
    inputs = full_inputs("public_with_local", backlog_ms={"local": 1_000})
    before = copy.deepcopy((cfgs, recs, inf, bench, inputs))
    s = S.build_snapshot(j, cfgs, recs, inf, VERSIONS, bench, ec_ranking=True, ec_inputs=inputs)
    frozen = copy.deepcopy(s)
    a = S.assign(s)
    S.offloads(500, S.offload_break_even(1000, 2000, latency_ms=100))
    S.ec_ranking_enabled({"dhca": {"ec_ranking": True}})
    assert a.policy == "ec_rank"
    assert s == frozen and (cfgs, recs, inf, bench, inputs) == before
    monkeypatch.undo()
    tree = ast.parse(Path(S.__file__).read_text(encoding="utf-8"))
    imported = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    imported |= {(n.module or "").split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert not imported & {"time", "datetime", "random", "secrets", "socket", "urllib", "http", "os"}
    assert "dependencies = []" in (Path(S.__file__).parents[3] / "pyproject.toml").read_text(encoding="utf-8")
