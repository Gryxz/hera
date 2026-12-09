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


CORRUPT_KEYED_SPOT_SHA256 = "f9b79370b3adf049efd84da7229ce7d5efd8134f7e282239e8f364d8bf472ca0"


def test_keyed_spot_draw_keeps_every_safety_property():
    """The protocol-faithful configuration (architect answers 2026-12-02, section 12): `spot_draw=True` runs the
    keyed draw (`SPOT_KEY`, the manifest's `spot_num`/`spot_den`) as the production coordinator always does. The
    named scenarios keep the draw off by default (the pinned baseline); this pins that turning it on breaks no
    safety property in any of them."""
    for name in ("dacp-honest", "dacp-churn"):
        r = run(name, spot_draw=True)
        assert r.spots and all(ok for *_, ok in r.spots)                  # the draw ran; no honest delivery failed
        assert r.rejected == ()
        assert converged(r)
        assert r.final_decision.action == "promote"

    r = run("dacp-corrupt", spot_draw=True)
    assert r.spots
    assert r.rejected and {w for _, w, _ in r.rejected} == {"w3"}
    assert {why for _, _, why in r.rejected} <= {"probe", "canary", "norm_cap", "spot"}
    assert converged(r)
    assert r.final_decision.action == "promote"
    assert r.state_sha256 == CORRUPT_KEYED_SPOT_SHA256

    r = run("dacp-mixed", spot_draw=True)                                 # the per-layer assertions, unchanged
    assert r.spots
    by_round = {rd: why for rd, _, why in r.rejected}
    assert all(w == "w3" for _, w, _ in r.rejected)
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
    assert r.trace == run("dacp-mixed").trace and r.state_sha256 == run("dacp-mixed").state_sha256

    assert run("dacp-lazy", spot_draw=True).trace == run("dacp-lazy").trace   # it already checks every delivery

    r = run("dacp-calibration", spot_draw=True)
    assert not [ln for ln in lines(r, "slot_rejected") + lines(r, "slot_replaced") if "reason=spot" in ln]
    assert lines(r, "slot_replaced_would")
    assert any(not ok for *_, ok in r.spots) and "spot" not in {why for _, _, why in r.rejected}
    assert r.state_sha256 == run("dacp-calibration").state_sha256        # the failed spot is recorded, not applied
    assert r.losses_e6[-1] * 10 > r.losses_e6_initial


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


def takeover_scenario():
    sc = sim.scenarios()["dacp-honest"]
    return dataclasses.replace(sc, manifest=dataclasses.replace(sc.manifest, outer_lr_milli=500, outer_mu_milli=0))


def test_takeover_recomputes_every_round_and_continues():
    sc = takeover_scenario()
    result = sim.simulate_takeover(sc, takeover_round=10)
    assert result.verified_rounds == 10
    assert result.adopted_round == 10
    assert result.adopted_head is not None
    assert result.final_loss_e6 * 1000 <= result.initial_loss_e6
    assert result.continued_rounds == sc.rounds - 10
    assert result.lineage == 1


def test_tampered_state_is_detected():
    result = sim.simulate_takeover(takeover_scenario(), takeover_round=10, tamper="state")
    assert result.adopted_head is None
    assert result.adopted_round is None
    assert result.final_loss_e6 is None
    assert result.continued_rounds == 0


def test_poisoned_tail_is_walked_back_two_rounds():
    result = sim.simulate_takeover(takeover_scenario(), takeover_round=10, tamper="poison")
    assert result.verified_rounds == 10
    assert result.adopted_round == 8
    assert result.adopted_head is not None
    assert result.continued_rounds == 20
    assert result.lineage == 1


def test_poisoned_tail_requires_a_prior_honest_round():
    with pytest.raises(ValueError, match="honest round"):
        sim.simulate_takeover(sim.scenarios()["dacp-honest"], takeover_round=2, tamper="poison")


def test_takeover_counts_only_committed_rounds_and_runs_remaining_elapsed_rounds():
    result = sim.simulate_takeover(sim.scenarios()["dacp-honest"], takeover_round=10)
    assert result.verified_rounds == 9
    assert result.adopted_round == 9
    assert result.continued_rounds == 20
    assert result.final_loss_e6 * 1000 <= result.initial_loss_e6


def with_w3(*entries, rounds=30):
    honest = (sim.SimTrainWorker("w1"), sim.SimTrainWorker("w2"))
    return dataclasses.replace(sim.scenarios()["dacp-corrupt"], rounds=rounds, workers=(*honest, *entries))


def test_duplicate_worker_entries_must_be_disjoint():
    """A worker named in several entries (architect answers 2026-12-02, section 13) needs a non-empty `fault_rounds`
    in every entry, pairwise disjoint sets and one `profile`. Before, the first matching entry won: an entry with an
    empty `fault_rounds` silently shadowed every later one, and only the first entry's profile counted."""
    w = sim.SimTrainWorker
    refused = [
        ("overlap", (w("w3", "nan", (1, 2)), w("w3", "zero", (2, 3)))),
        ("non-empty fault_rounds", (w("w3", "nan", (1,)), w("w3", "zero"))),       # an override before a default
        ("non-empty fault_rounds", (w("w3", "zero"), w("w3", "nan", (1,)))),       # a default shadowing an override
        ("different profiles", (w("w3", "nan", (1,)), w("w3", "zero", (2,), profile=((0, 1000), (5000, 0))))),
    ]
    for why, entries in refused:
        with pytest.raises(ValueError, match=why):
            sim.simulate(with_w3(*entries))
        with pytest.raises(ValueError, match=why):
            sim.simulate_takeover(with_w3(*entries), takeover_round=2)
    r = sim.simulate(with_w3(w("w3", "nan", (1,)), w("w3", "nan", (3,)), rounds=3))
    assert r.rejected == ((1, "w3", "finite"), (3, "w3", "finite"))           # round 2 names no entry: honest


def test_unknown_fault_is_refused():
    """A fault not in `FAULTS` used to run silently as an honest worker (architect answers section 13)."""
    w = sim.SimTrainWorker
    for entries in ((w("w3", "flip_10"),), (w("w3", "nan", (1,)), w("w3", "flip_10", (2,)))):
        with pytest.raises(ValueError, match="unknown fault 'flip_10'"):
            sim.simulate(with_w3(*entries))
        with pytest.raises(ValueError, match="unknown fault 'flip_10'"):
            sim.simulate_takeover(with_w3(*entries), takeover_round=2)
    assert sim.simulate(with_w3(w("w3", "none"), rounds=1)).rejected == ()
