"""SIM unit: pure policies (DHCA section 3, architecture section 5.1/5.2/5.6) and the simulator.

All data is invented; every simulator number is simulated, never measured."""
from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

from hera.dhca import policies as P
from hera.dhca import sim as S
from hera.dhca.policies import GIB, JobSpec, WorkerView

SRC = Path(P.__file__).resolve().parent
DOCS = Path(__file__).resolve().parents[1] / "docs" / "SIM.md"


def _w(wid, bench, backend="cuda", ram=16, alpha=9, beta=1):
    return WorkerView(wid, backend, ram * GIB, bench, alpha=alpha, beta=beta)


# ---------------------------------------------------------------- policies are pure

def test_tuple_rank_order_and_worker_id_tie_break():
    job = JobSpec("j", 10_000, min_mem_bytes=8 * GIB)
    ws = (_w("b", 1000), _w("a", 1000), _w("c", 1000, ram=32), _w("d", 3000, backend="cpu"))
    # backend first (cpu last), then headroom bucket (c has more), then band, then worker_id
    assert P.tuple_rank(job, ws) == ["c", "a", "b", "d"]
    assert P.tuple_rank(job, ws) == P.tuple_rank(job, tuple(reversed(ws)))


def test_tuple_rank_filters_memory_headroom_and_backend():
    job = JobSpec("j", 1, min_mem_bytes=14 * GIB, backends=("cuda",))
    # 14 GiB * 1.15 = 16.1 GiB > 16 GiB: filtered; metal is not in the backend set
    assert P.tuple_rank(job, (_w("a", 1000, ram=16), _w("b", 1000, ram=17),
                              _w("c", 1000, backend="metal", ram=64))) == ["b"]
    assert P.tuple_rank(job, ()) == []


def test_ec_rank_formula_and_tie_break():
    job = JobSpec("j", 30_000)
    # T_A = 10000, r = 900: E = ceil((1000*10000 + 100*10000)/900) = 12223
    assert P.expected_completion_ms(10_000, 900, 10_000) == 12_223
    assert P.expected_completion_ms(10_000, 1000, 10_000) == 10_000
    assert P.ec_rank(job, (_w("A", 3000), _w("B", 1000)), {}, 10_000) == [(12_223, "A"), (34_445, "B")]
    assert P.ec_rank(job, (_w("y", 1000), _w("x", 1000)), {}, 10_000) == [(34_445, "x"), (34_445, "y")]
    # recorded backlog enters T_ij; verify time v too
    assert P.attempt_time_ms(job, _w("A", 3000), 5_000, 2_000) == 17_000
    with pytest.raises(ValueError):
        P.expected_completion_ms(1, 0, 1)


def test_reliability_posterior_is_integer_per_mille():
    assert P.reliability_permille(8, 1) == 888
    assert P.reliability_permille(10, 1) == 909
    assert P.reliability_permille(8, 3) == 727


def test_late_backup_rule_and_tie_break():
    idle = [(30_000, "y"), (30_000, "x")]
    kw = dict(margin_ms=1_000, min_elapsed_ms=2_000)
    # TTE = (100-10)*20000/10 = 180000 > 31000 -> back up on the tied worker with the lower id
    assert P.late_backup(100, 10, 20_000, idle, **kw) == "x"
    # TTE = (100-50)*20000/50 = 20000 < 31000 -> no backup
    assert P.late_backup(100, 50, 20_000, idle, **kw) is None
    # boundary: TTE == E + margin is not "greater than"
    assert P.late_backup(2, 1, 31_000, idle, **kw) is None
    assert P.late_backup(100, 0, 2_000, idle, **kw) == "x"          # no progress: unbounded TTE
    assert P.late_backup(100, 0, 1_999, idle, **kw) is None         # too early
    assert P.late_backup(100, 0, 9_000, idle, has_backup=True, **kw) is None
    assert P.late_backup(100, 0, 9_000, idle, backups_running=1, backup_cap=1, **kw) is None
    assert P.late_backup(100, 0, 9_000, [], **kw) is None
    assert P.max_backups(2) == 1 and P.max_backups(8) == 2 and P.max_backups(0) == 0
    assert P.late_order([("b", 10, 5, 10), ("a", 10, 5, 10), ("c", 10, 0, 1), ("d", 10, 9, 10)]) \
        == ["c", "a", "b", "d"]


def test_policies_do_not_mutate_inputs():
    job = JobSpec("j", 30_000)
    ws = [_w("A", 3000), _w("B", 1000)]
    backlog = {"A": 5}
    before = (list(ws), dict(backlog))
    P.ec_rank(job, ws, backlog, 10_000)
    P.plan_batch([job, JobSpec("k", 1)], ws, backlog, 10_000)
    P.tuple_rank(job, ws)
    assert (ws, backlog) == before


# ---------------------------------------------------------------- hand-computed 3-job / 2-worker case
#
# A benchmarks 3x but runs 3x only until t = 4 s, then 0.3x; B is 1x. Jobs j1, j2 = 30 s and
# j3 = 15 s of reference work. L = b = v = 0, D = 10 s, prior Beta(9,1) -> r = 900.
#
# tuple_rank: rank [A, B]. t=0 j1->A, j2->B (A busy). A on j1: 4000 ms * 3000 = 12e6 units, the
#   other 18e6 at 300/ms = 60000 ms -> 64000. B: j2 done 30000, then j3 -> 45000. Makespan 64000.
# ec_rank: j1: E_A = ceil(1.1e7/900) = 12223 < E_B = 34445 -> A (Q_A = 10000);
#   j2: E_A(T=20000) = 23334 < E_B = 34445 -> A (Q_A = 20000);
#   j3: E_A(T=25000) = 28889 > E_B(T=15000) = 17778 -> B.
#   A: j1 to 64000, then j2 at 0.3x: 30e6/300 = 100000 -> 164000. B: j3 to 15000. Makespan 164000.
# late_backup: same plan, ticks every 1 s, margin 1 s, min elapsed 2 s. While j1 runs, B is idle
#   from 15000 but TTE of j1 stays below 16 s < E_B + margin = 34005 + 1000 (B is Beta(10,1) ->
#   909 after j3). j2 starts on A at 64000; at 66000 done = 600000 units, TTE = 98000 > 35005 ->
#   backup on B, done at 96000, A's copy cancelled. Makespan 96000.

def _hand() -> S.Scenario:
    a = S.SimWorker(_w("A", 3000), ((0, 3000), (4_000, 300)))
    b = S.SimWorker(_w("B", 1000))
    jobs = (JobSpec("j1", 30_000), JobSpec("j2", 30_000), JobSpec("j3", 15_000))
    return S.Scenario("hand", "hand case", (a, b), jobs, lease_detect_ms=10_000, verify_ms=0,
                      tick_ms=1_000, margin_ms=1_000, min_elapsed_ms=2_000)


def test_hand_case_tuple_rank():
    r = S.simulate(_hand(), "tuple_rank")
    assert r.completions == {"j1": 64_000, "j2": 30_000, "j3": 45_000}
    assert r.makespan_ms == 64_000 and r.lost_attempts == 0 and r.backups == 0
    assert "        0 busy-move job=j2 to-rank=2" in r.trace


def test_hand_case_ec_rank():
    r = S.simulate(_hand(), "ec_rank")
    assert r.trace[:3] == ["        0 plan job=j1 worker=A E=12223",
                           "        0 plan job=j2 worker=A E=23334",
                           "        0 plan job=j3 worker=B E=17778"]
    assert r.completions == {"j1": 64_000, "j2": 164_000, "j3": 15_000}
    assert r.makespan_ms == 164_000 and r.backups == 0


def test_hand_case_late_backup():
    r = S.simulate(_hand(), "late_backup")
    assert "    66000 backup job=j2 worker=B attempt=1" in r.trace
    assert "    96000 cancel job=j2 worker=A" in r.trace
    assert r.completions == {"j1": 64_000, "j2": 96_000, "j3": 15_000}
    assert r.makespan_ms == 96_000 and r.backups == 1


# ---------------------------------------------------------------- simulator mechanics

def test_short_nap_stalls_and_long_sleep_loses_the_lease():
    prof = ((0, 1000), (5_000, 0), (8_000, 1000))
    # 3 s nap < D = 10 s: the attempt stalls 3 s and completes
    assert S.attempt_outcome(prof, 0, 0, 10_000_000, None, 10_000) == ("done", 13_000)
    prof = ((0, 1000), (5_000, 0), (50_000, 1000))
    assert S.attempt_outcome(prof, 0, 0, 10_000_000, None, 10_000) == ("lost", 15_000)
    assert S.progress_at(prof, 0, 0, 10_000_000, 40_000) == 5_000_000
    # a crash halfway is detected D later
    assert S.attempt_outcome(((0, 1000),), 0, 100, 10_000_000, 5_000_000, 10_000) == ("lost", 15_100)


def test_unreachable_worker_gets_no_new_work():
    sc = S.SCENARIOS["sleeping_laptop"]
    for pol in S.POLICIES:
        r = S.simulate(sc, pol)
        starts = [ln for ln in r.trace if " worker=lap" in ln and ("start" in ln or "backup" in ln)]
        assert all(not 75_000 <= int(ln.split()[0]) < 400_000 for ln in starts), pol
        assert r.makespan_ms is not None


def test_one_backup_per_task_and_cap():
    for sc in S.SCENARIOS.values():
        r = S.simulate(sc, "late_backup")
        jobs = [ln.split()[2] for ln in r.trace if " backup " in ln]
        assert len(jobs) == len(set(jobs)), sc.name


@pytest.mark.parametrize("name", sorted(S.SCENARIOS))
def test_same_seed_same_scenario_byte_identical_trace(name):
    sc = S.SCENARIOS[name]
    for pol in S.POLICIES:
        assert S.simulate(sc, pol).trace_text().encode() == S.simulate(sc, pol).trace_text().encode()


def test_trace_identical_across_processes_and_hash_seeds():
    outs = []
    for hs in ("0", "12345"):
        p = subprocess.run([sys.executable, "-m", "hera.dhca.sim", "--scenario", "flaky_worker",
                            "--trace", "late_backup"], capture_output=True,
                           env={"PYTHONHASHSEED": hs, "PATH": ""}, check=True)
        outs.append(p.stdout)
    assert outs[0] == outs[1]
    assert outs[0].decode() == S.simulate(S.SCENARIOS["flaky_worker"], "late_backup").trace_text()


def test_seed_changes_flaky_outcomes_only_through_the_seed():
    sc = S.SCENARIOS["flaky_worker"]
    traces = {S.simulate(sc, "tuple_rank", s).trace_text() for s in range(1, 6)}
    assert len(traces) > 1
    assert S.draw_permille(1, "crash", "j01", "desk", "1") == S.draw_permille(1, "crash", "j01", "desk", "1")


# ---------------------------------------------------------------- no clock, no socket, no unseeded random

def _imports(path: Path) -> list[str]:
    tree = ast.parse(path.read_text())
    names = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names += [a.name.split(".")[0] for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names.append(node.module.split(".")[0])
    return names


def _unseeded_random_calls(path: Path) -> list[str]:
    bad = []
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "random":
            if node.func.attr != "Random" or not (node.args or node.keywords):
                bad.append(f"{path.name}:{node.lineno}")
    return bad


@pytest.mark.parametrize("name", ["__init__.py", "policies.py", "sim.py"])
def test_module_imports_no_clock_socket_or_unseeded_random(name):
    path = SRC / name
    imported = _imports(path)
    assert not {"time", "datetime", "socket"} & set(imported), imported
    assert not _unseeded_random_calls(path)
    if "random" in imported:
        assert "from random import" not in path.read_text()


def test_unseeded_random_detector_works(tmp_path):
    f = tmp_path / "m.py"
    f.write_text("import random\nrandom.random()\nrandom.Random()\nrandom.Random(7).random()\n")
    assert _unseeded_random_calls(f) == ["m.py:2", "m.py:3"]
    assert "random" in _imports(f)


# ---------------------------------------------------------------- CLI and docs

def test_cli_prints_completion_time_per_policy(capsys):
    assert S.main(["--scenario", "speed_gap"]) == 0
    out = capsys.readouterr().out
    assert "SIMULATED" in out
    for pol in S.POLICIES:
        line = next(ln for ln in out.splitlines() if ln.startswith(pol))
        assert line.split()[1].isdigit()
    assert S.main(["--scenario", "nope"]) == 2


def test_python_dash_m_entry_point():
    p = subprocess.run([sys.executable, "-m", "hera.dhca.sim", "--scenario", "straggler"],
                       capture_output=True, text=True, check=True)
    assert "late_backup" in p.stdout and "SIMULATED" in p.stdout


def test_docs_report_matches_the_simulator():
    text = DOCS.read_text()
    required = {"speed_gap", "flaky_worker", "straggler", "sleeping_laptop"}
    assert required <= set(S.SCENARIOS)
    for name in S.SCENARIOS:
        assert S.report(S.SCENARIOS[name]) in text, name
    assert S.report_seeds(S.SCENARIOS["flaky_worker"], 20) in text
    assert text.count("SIMULATED") >= 6
