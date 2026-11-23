"""DEC.2: calibration metrics and temperature scaling, against hand-computed values."""
import math
import random
from fractions import Fraction as F

import pytest

from hera.decide import calibrate as C


def _set(conf_ppm, n, n_right):
    rest = 1_000_000 - conf_ppm
    return [([conf_ppm, rest], 0 if i < n_right else 1) for i in range(n)]


def test_perfectly_calibrated_ece_zero():
    data = _set(800_000, 10, 8) + _set(600_000, 10, 6)
    assert C.ece(data) == 0
    assert C.ece(data, n_bins=5) == 0


def test_ece_hand_value_and_table():
    data = _set(900_000, 10, 6)            # confidence .9, accuracy .6 -> ECE .3
    assert C.ece(data) == F(3, 10)
    t = C.reliability_table(data)
    assert len(t) == 10 and t[9].count == 10
    assert (t[9].mean_confidence, t[9].accuracy) == (F(9, 10), F(3, 5))
    assert t[0].count == 0 and t[0].accuracy is None
    assert sum(b.count for b in t) == 10


def test_bin_edges_confidence_one_goes_in_last_bin():
    t = C.reliability_table([([1_000_000, 0], 0), ([F(1, 2), F(1, 2)], 0)], n_bins=4)
    assert [b.count for b in t] == [0, 0, 1, 1]


def test_brier_binary_hand():
    # (.9-1)^2 + (.2-0)^2 + (.6-1)^2 + (.5-0)^2 = .01+.04+.16+.25 = .46 ; /4 = .115
    got = C.brier_binary([(F(9, 10), 1), (F(1, 5), 0), (F(3, 5), 1), (F(1, 2), 0)])
    assert got == F(115, 1000)
    # multiclass over two classes is exactly double
    multi = C.brier([([900_000, 100_000], 0), ([200_000, 800_000], 1), ([600_000, 400_000], 0),
                     ([500_000, 500_000], 1)])
    assert multi == 2 * got


def test_temperature_overconfident_above_one_and_calibrated_near_one():
    over = _set(950_000, 200, 120)                  # says .95, right 60%
    t = C.fit_temperature(over)
    assert t > 1.0
    assert C.nll_at(over, t) < C.nll_at(over, 1.0)
    # NLL-optimal T for this set: sigmoid(logit(.95)/T) = .6
    want = math.log(.95 / .05) / math.log(.6 / .4)
    assert t == pytest.approx(want, rel=1e-6)
    ok = _set(800_000, 100, 80)
    assert C.fit_temperature(ok) == pytest.approx(1.0, abs=1e-6)
    under = _set(600_000, 100, 95)
    assert C.fit_temperature(under) < 1.0
    assert C.fit_temperature(over) == t             # deterministic


def test_apply_temperature_flattens():
    p = C.apply_temperature([900_000, 100_000], 2.0)
    assert 0.5 < p[0] < 0.9 and sum(p) == pytest.approx(1.0)


def test_bootstrap_seeded_and_isolated_from_global_random():
    data = _set(900_000, 20, 12) + _set(700_000, 20, 15)
    random.seed(1)
    a = C.ece_bootstrap_ci(data, n_boot=200, seed=7)
    random.seed(2)
    b = C.ece_bootstrap_ci(data, n_boot=200, seed=7)
    assert a == b
    assert a[0] <= C.ece(data) + F(1, 2) and a[0] <= a[1]
    state = random.getstate()
    C.ece_bootstrap_ci(data, n_boot=20, seed=3)
    assert random.getstate() == state


def test_bootstrap_degenerate_calibrated_interval_is_zero():
    data = _set(1_000_000, 10, 10)
    assert C.ece_bootstrap_ci(data, n_boot=50, seed=1) == (0, 0)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -float("inf")])
def test_refuses_nan_inf(bad):
    with pytest.raises(ValueError):
        C.ece([([bad, 1 - bad if bad == bad else 0.0], 0)])
    with pytest.raises(ValueError):
        C.brier_binary([(bad, 1)])
    with pytest.raises(ValueError):
        C.apply_temperature([F(1, 2), F(1, 2)], bad)


def test_refuses_bad_inputs():
    for bad in ([([600_000, 300_000], 0)], [([F(1, 2), F(1, 2)], 2)], [([True, 0], 0)], [], [([1_000_000], 0)]):
        with pytest.raises(ValueError):
            C.ece(bad)
    with pytest.raises(ValueError):
        C.ece(_set(900_000, 3, 2), n_bins=0)
    with pytest.raises(ValueError):
        C.ece_bootstrap_ci(_set(900_000, 3, 2), seed=True)
