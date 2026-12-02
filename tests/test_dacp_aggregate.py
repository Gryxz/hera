"""T07: aggregation maths."""
import array
import hashlib
from types import SimpleNamespace

import pytest

from hera.dacp import aggregate as ag
from hera.dacp import seeds, tensorfile


def T(*vals, name="t"):
    return {name: ((len(vals),), array.array("f", vals))}


def vals(t, name="t"):
    return list(t[name][1])


def test_outer_step_vector():
    th, v = T(0, 1), T(0, 0)
    d = T(1, -0.5)
    th, v = ag.outer_step(th, v, d, outer_opt="nesterov", lr_milli=700, mu_milli=900)
    assert vals(th) == [1.3300000429153442, 0.33500000834465027]
    assert vals(v) == [1.0, -0.5]
    th, v = ag.outer_step(th, v, d, outer_opt="nesterov", lr_milli=700, mu_milli=900)
    assert vals(th) == [3.2269999980926514, -0.6134999990463257]
    assert vals(v) == [1.899999976158142, -0.949999988079071]


def test_outer_sgd():
    v0 = T(0, 0)
    th, v = ag.outer_step(T(0, 1), v0, T(1, -0.5), outer_opt="sgd", lr_milli=700, mu_milli=900)
    assert vals(th) == [ag.fl32(0.7), ag.fl32(1 - 0.35)]
    assert v is v0 and vals(v) == [0.0, 0.0]


def test_mean_and_median_small():
    ds = [T(1, 2), T(3, 4), T(100, 0)]
    assert vals(ag.mean(ds)) == [ag.fl32(104 / 3), 2.0]
    assert vals(ag.median(ds)) == [3.0, 2.0]
    two = [T(1, 2), T(3, 4)]
    assert vals(ag.median(two)) == vals(ag.mean(two))


def test_clip_factors():
    assert ag.clip_factors([1, 1, 10], 2000) == [1.0, 1.0, 0.2]
    assert ag.clip_factors([1, 1, 10], 0) == [1.0, 1.0, 1.0]
    assert ag.clip_factors([0, 1, 1], 2000) == [1.0, 1.0, 1.0]


def test_scale_identity_and_norm_cosine_sub():
    t = T(3, 4)
    assert ag.scale(t, 1.0) is t
    assert vals(ag.scale(t, 0.5)) == [1.5, 2.0]
    assert ag.norm(t) == 5.0
    assert ag.cosine(t, t) == pytest.approx(1.0)
    assert ag.cosine(t, T(0, 0)) == 0.0
    assert vals(ag.sub(T(3, 4), T(1, 1))) == [2.0, 3.0]
    assert ag.to_e6(0.1234565) in (123456, 123457)


def test_layout_mismatch_raises():
    with pytest.raises(ValueError):
        ag.sub(T(1, 2), T(1, 2, 3))
    with pytest.raises(ValueError):
        ag.sub(T(1, 2), T(1, 2, name="u"))
    with pytest.raises(ValueError):
        ag.mean([T(1, 2), T(1)])


def _case():
    seed = bytes(31) + b"\x01"
    theta = {"l0.q_proj.b": ((8, 8), seeds.a_values(seed, "theta", 64, 8))}
    vel = {"l0.q_proj.b": ((8, 8), seeds.a_values(seed, "vel", 64, 8))}
    deltas = {s: {"l0.q_proj.b": ((8, 8), seeds.a_values(seed, f"d{s}", 64, 8))} for s in (2, 0, 1)}
    return theta, vel, deltas


MANIFEST = SimpleNamespace(clip_milli=2000, aggregator="mean", outer_opt="nesterov", outer_lr_milli=700,
                           outer_mu_milli=900)


def test_aggregate_round_is_order_independent():
    theta, vel, deltas = _case()
    a = ag.aggregate_round(theta, vel, deltas, MANIFEST)
    b = ag.aggregate_round(theta, vel, {k: deltas[k] for k in sorted(deltas)}, MANIFEST)
    assert tensorfile.encode(a[0]) == tensorfile.encode(b[0])
    assert tensorfile.encode(a[1]) == tensorfile.encode(b[1])
    assert a[2] == b[2]
    assert set(a[2]) == {"norms_e6", "factors_e6", "cos_e6"} and len(a[2]["norms_e6"]) == 3


def test_bytes_are_stable():
    theta, vel, deltas = _case()
    th, v, _ = ag.aggregate_round(theta, vel, deltas, MANIFEST)
    got = hashlib.sha256(tensorfile.encode(th) + tensorfile.encode(v)).hexdigest()
    assert got == "c7bc6789c1eff7d0cff511e0f5ba6c5317d62d21ef2cc9895ad6e2213cb9989b"
