"""T29: the end-to-end training simulation (no store, gateway, sandbox, worker or clock). Every number is SIMULATED."""
import dataclasses
import functools

import pytest

from hera.dacp import sim


@functools.lru_cache(maxsize=None)
def run(name, **kw):
    return sim.simulate(sim.scenarios()[name], **kw)


def rounds_of(result, worker=None, reason=None):
    return [r for r, w, why in result.rejected if (worker is None or w == worker) and (reason is None or why == reason)]


def converged(result):
    return result.losses_e6[-1] * 1000 <= result.losses_e6_initial


def lines(result, kind):
    return [ln for ln in result.trace if f" {kind} " in ln + " "]


def fault_rounds(name, fault):
    out = []
    for w in sim.scenarios()[name].workers:
        if w.fault == fault:
            out.extend(w.fault_rounds)
    return sorted(out)


def test_the_scenarios_are_the_six_named_ones():
    sc = sim.scenarios()
    assert list(sc) == ["dacp-honest", "dacp-corrupt", "dacp-mixed", "dacp-lazy", "dacp-churn", "dacp-calibration"]
    for s in sc.values():
        assert s.rounds == 30 and s.manifest.slots == 3 and s.manifest.round_deadline_ms == 1000
        assert s.manifest.n_tensors == 2 and s.manifest.n_params == 64
        assert [tuple(x) for _, x in s.layout] == [(8, 4), (8, 4)]
    assert set(sim.FAULTS) == {"none", "nan", "flip10", "scale10", "label_flip", "zero", "replay"}
    assert sc["dacp-calibration"].manifest.enforce is False and sc["dacp-corrupt"].manifest.enforce is True
    assert sc["dacp-lazy"].enforce_spot_all is True


def test_honest_converges():
    r = run("dacp-honest")
    assert r.losses_e6_initial == 321_816 and len(r.losses_e6) == 30
    assert converged(r)
    assert r.rejected == () and r.rolled_back <= 3 and r.abandoned == 0
    assert r.committed + r.rolled_back + r.abandoned == 30
    assert r.final_decision.action == "promote"


def test_corrupted_worker_is_rejected_and_run_still_converges():
    r = run("dacp-corrupt")
    assert r.rejected and {w for _, w, _ in r.rejected} == {"w3"}
    assert {1, 2, 3} <= set(rounds_of(r, "w3"))
    assert {why for _, _, why in r.rejected} <= {"probe", "norm_cap"}
    assert converged(r)
    assert r.final_decision.action == "promote"


def test_the_keyed_spot_draw_is_wired_but_off_by_default():
    """With the draw on, a poisoned delta that passed the probe is replaced (reason `spot`): the T29 assertion list
    of the corrupt scenario would not hold, which is why it is off (ledger question)."""
    r = run("dacp-corrupt", spot_draw=True)
    assert r.spots and "spot" in {why for _, _, why in r.rejected}
    assert not run("dacp-corrupt").spots and not run("dacp-honest").spots
    assert {why for _, _, why in run("dacp-honest", spot_draw=True).rejected} == set()


def test_mixed_faults_are_caught_by_the_expected_layer():
    r = run("dacp-mixed")
    by_round = {rd: why for rd, _, why in r.rejected}
    assert all(w == "w3" for _, w, _ in r.rejected)                      # no honest worker is ever rejected
    nan_rounds = fault_rounds("dacp-mixed", "nan")
    assert nan_rounds and all(by_round.get(rd) == "finite" for rd in nan_rounds)
    replay_rounds = [rd for rd in fault_rounds("dacp-mixed", "replay")]
    assert replay_rounds and all(by_round.get(rd) == "receipt" for rd in replay_rounds)
    flip_rounds = fault_rounds("dacp-mixed", "label_flip")
    assert flip_rounds and all(by_round.get(rd) in ("probe", "canary") for rd in flip_rounds)
    for rd in fault_rounds("dacp-mixed", "scale10"):
        if rd in by_round:
            assert by_round[rd] in ("norm_cap", "probe", "canary")
    assert converged(r)


def test_lazy_worker_is_caught_by_spot_checks():
    r = run("dacp-lazy")
    zero = {rd for rd, w, why in r.rejected if w == "w3" and why == "spot"}
    assert {1, 2, 3, 4, 5} <= zero
    assert all(w == "w3" for _, w, _ in r.rejected)
    checked = {(rd, w): norm for rd, w, norm, _rel, _ok in r.spots}
    for rd in range(6, 31):
        if checked.get((rd, "w3"), 0) > 1:                                # evaluator's norm above 1e-6
            assert rd in zero


def test_churn_reassigns_and_commits():
    r = run("dacp-churn")
    assert lines(r, "slot_reopened") or lines(r, "slot_dropped")
    assert any("slot_reopened" in ln and ("r12 " in ln or "r20 " in ln) for ln in r.trace)
    assert any("slot_dropped" in ln and "r05 " in ln for ln in r.trace)    # the asleep worker's round has no taker
    assert r.abandoned == 0 and r.rolled_back <= 3
    assert converged(r)


def test_calibration_mode_applies_nothing_but_records():
    r = run("dacp-calibration")
    would = [ln for ln in lines(r, "slot_rejected_would")]
    assert len(would) >= 3
    assert not [ln for ln in lines(r, "slot_rejected") if any(f"reason={x}" in ln for x in ("probe", "canary", "spot"))]
    assert r.losses_e6[-1] * 10 > r.losses_e6_initial


def test_restart_rule_is_needed():
    r = run("dacp-honest", restart_rule=False)
    assert r.rolled_back > 20


def test_determinism():
    sc = sim.scenarios()["dacp-mixed"]
    a, b = sim.simulate(sc), sim.simulate(sc)
    assert a.trace == b.trace and a.state_sha256 == b.state_sha256 and a.losses_e6 == b.losses_e6
    assert run("dacp-honest").state_sha256 == "64d53b7c99f641dc45ce26317326a9d51c6586b27d82b479d013b271a0c70ecc"


def test_without_verification_the_corrupt_run_does_not_converge():
    r = run("dacp-corrupt", no_verification=True)
    assert r.losses_e6[-1] * 10 > r.losses_e6_initial


def test_dhca_sim_delegates(capsys):
    from hera.dhca import sim as dhca_sim
    assert dhca_sim.main(["--scenario", "dacp-honest"]) == 0
    assert "dacp-honest" in capsys.readouterr().out


def test_main_lists_scenarios_and_refuses_an_unknown_one(capsys):
    assert sim.main([]) == 0
    assert "dacp-calibration" in capsys.readouterr().out
    assert sim.main(["--scenario", "dacp-nope"]) == 2


def test_a_worker_asleep_at_round_start_takes_no_slot():
    sc = sim.scenarios()["dacp-churn"]
    r = sim.simulate(dataclasses.replace(sc, rounds=6))
    assert not any("slot_leased" in ln and "worker=w2" in ln and ("r05 " in ln) for ln in r.trace)
    assert any("slot_leased" in ln and "worker=w2" in ln and "r04 " in ln for ln in r.trace)
