"""W4.8: the tier 2 routing policy (R9 decision section 3), a pure function in dhca/policies.py.

eligible = paired, ready, model present, not cooling down; the lowest in-flight per slot wins,
tie broken by worker_id; a transport error or 503 cools a worker down 5 s, doubling on repeats;
all busy is an explicit "busy" (no queue); a local fallback only when configured, with a reason."""
import ast
import inspect
from pathlib import Path

import pytest

from hera.dhca import policies as POL
from hera.dhca.policies import ServeView, Tier2Route, tier2_cooldown, tier2_route, tier2_should_cool

M = "invented-7b.gguf"


def w(wid, **kw):
    base = dict(worker_id=wid, paired=True, ready=True, models=(M,), in_flight=0, slots=1, cooldown_until_ms=0)
    base.update(kw)
    return ServeView(**base)


# ---------------------------------------------------------------- eligibility

@pytest.mark.parametrize("bad", [dict(paired=False), dict(ready=False), dict(models=("other.gguf",)),
                                 dict(models=()), dict(cooldown_until_ms=1001), dict(slots=0)])
def test_each_eligibility_rule_excludes_a_worker(bad):
    assert POL.tier2_eligible(w("a"), M, 1000)
    assert not POL.tier2_eligible(w("a", **bad), M, 1000)
    assert tier2_route([w("a", **bad), w("b")], M, 1000) == Tier2Route("worker", "b")


def test_a_cooldown_ends_exactly_at_its_time():
    assert tier2_route([w("a", cooldown_until_ms=1000)], M, 999).kind == "unavailable"
    assert tier2_route([w("a", cooldown_until_ms=1000)], M, 1000) == Tier2Route("worker", "a")


# ---------------------------------------------------------------- the pick

def test_lowest_in_flight_per_slot_wins():
    ws = [w("a", in_flight=1, slots=2), w("b", in_flight=1, slots=4), w("c", in_flight=0, slots=1)]
    assert tier2_route(ws, M, 0).worker_id == "c"                     # 0/1 < 1/4 < 1/2
    ws = [w("a", in_flight=1, slots=2), w("b", in_flight=1, slots=4)]
    assert tier2_route(ws, M, 0).worker_id == "b"                     # 1/4 < 1/2


def test_ties_are_broken_by_worker_id_whatever_the_input_order():
    for ws in ([w("pc-2"), w("pc-1"), w("pc-3")], [w("pc-3"), w("pc-1"), w("pc-2")]):
        assert tier2_route(ws, M, 0) == Tier2Route("worker", "pc-1")
    ws = [w("b", in_flight=1, slots=2), w("a", in_flight=2, slots=4)]  # 1/2 == 2/4
    assert tier2_route(ws, M, 0).worker_id == "a"


def test_a_full_worker_is_never_picked():
    assert tier2_route([w("a", in_flight=1), w("b", in_flight=0)], M, 0).worker_id == "b"


# ---------------------------------------------------------------- busy, unavailable, fallback

def test_all_busy_is_an_explicit_busy_error_not_a_queue():
    ws = [w("a", in_flight=1), w("b", in_flight=2, slots=2)]
    assert tier2_route(ws, M, 0) == Tier2Route("busy", None, "all_busy")


def test_no_eligible_worker_is_unavailable():
    assert tier2_route([], M, 0) == Tier2Route("unavailable", None, "no_eligible_worker")
    assert tier2_route([w("a", ready=False)], M, 0) == Tier2Route("unavailable", None, "no_eligible_worker")


def test_local_fallback_only_when_configured_and_it_carries_the_reason():
    full = [w("a", in_flight=1)]
    assert tier2_route(full, M, 0).kind == "busy"
    assert tier2_route(full, M, 0, local_fallback=True) == Tier2Route("local", None, "all_busy")
    assert tier2_route([], M, 0, local_fallback=True) == Tier2Route("local", None, "no_eligible_worker")
    # a free worker is always used first: the fallback is never a silent preference
    assert tier2_route([w("a")], M, 0, local_fallback=True) == Tier2Route("worker", "a")


# ---------------------------------------------------------------- cooldown

def test_cooldown_is_five_seconds_doubling_on_repeats_and_bounded():
    assert tier2_cooldown(0, 1000) == (6000, 1)
    assert tier2_cooldown(1, 1000) == (11000, 2)
    assert tier2_cooldown(2, 1000) == (21000, 3)
    assert tier2_cooldown(10, 0) == (POL.TIER2_COOLDOWN_MAX_MS, 11)
    assert tier2_cooldown(10 ** 6, 0)[0] == POL.TIER2_COOLDOWN_MAX_MS
    for bad in (-1, True, 1.0):
        with pytest.raises(ValueError):
            tier2_cooldown(bad, 0)


def test_only_a_transport_error_or_503_cools_a_worker():
    assert tier2_should_cool(transport_error=True, status=None)
    assert tier2_should_cool(transport_error=False, status=503)
    for status in (None, 200, 400, 403, 429, 500, 502, 504):
        assert not tier2_should_cool(transport_error=False, status=status)


def test_a_failed_worker_is_skipped_and_the_next_tried():
    ws = [w("a"), w("b")]
    first = tier2_route(ws, M, 1000)
    until, strikes = tier2_cooldown(0, 1000)
    ws = [w("a", cooldown_until_ms=until), w("b")]
    assert (first.worker_id, tier2_route(ws, M, 1000).worker_id) == ("a", "b")
    assert tier2_route(ws, M, until).worker_id == "a"


# ---------------------------------------------------------------- purity

def test_inputs_are_not_mutated_and_the_answer_is_deterministic():
    ws = [w("b", in_flight=0), w("a", in_flight=0)]
    before = list(ws)
    assert {tier2_route(ws, M, 5) for _ in range(20)} == {Tier2Route("worker", "a")}
    assert ws == before


def test_the_router_reads_no_clock_and_does_no_io():
    src = "\n".join(inspect.getsource(f) for f in (POL.tier2_eligible, POL.tier2_route, POL.tier2_should_cool,
                                                  POL.tier2_cooldown))
    names = {n.id for n in ast.walk(ast.parse(src)) if isinstance(n, ast.Name)}
    assert not names & {"time", "random", "open", "os", "datetime", "print"}
    tree = ast.parse(Path(POL.__file__).read_text(encoding="utf-8"))
    imported = {a.name for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom)) for a in n.names}
    modules = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert modules <= {"__future__", "dataclasses", "fractions"} and "time" not in imported
