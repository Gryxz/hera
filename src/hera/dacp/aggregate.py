"""Aggregation maths (design 5.3): float32 rounding after every step, fixed order of operations.

Standard library only. No `statistics.mean`, no `sum()` of floats for norms.
"""
from __future__ import annotations

import array
import math
import statistics
import struct
from typing import Iterable, Mapping, Sequence

from hera.dacp import tensorfile

Tensors = tensorfile.Tensors

_PACK = struct.Struct("<f")


def fl32(x: float) -> float:
    return struct.unpack("<f", struct.pack("<f", x))[0]


def to_e6(x: float) -> int:
    return round(x * 1_000_000)


def l2(values: Iterable[float]) -> float:
    return math.sqrt(math.fsum(x * x for x in values))


def _layout(t: Mapping) -> tuple:
    return tuple((n, tuple(t[n][0])) for n in sorted(t, key=lambda n: n.encode("ascii")))


def _names(t: Mapping) -> list[str]:
    return sorted(t, key=lambda n: n.encode("ascii"))


def _same(*ts: Mapping) -> None:
    first = _layout(ts[0])
    for t in ts[1:]:
        if _layout(t) != first:
            raise ValueError("tensor layouts differ")


def _f32(values: Iterable[float]) -> array.array:
    return array.array("f", (fl32(v) for v in values))


def sub(after: Tensors, before: Tensors) -> Tensors:
    _same(after, before)
    return {n: (tuple(after[n][0]), _f32(a - b for a, b in zip(after[n][1], before[n][1]))) for n in _names(after)}


def norm(tensors: Tensors) -> float:
    return l2(tensorfile.flat(tensors))


def cosine(a: Tensors, b: Tensors) -> float:
    _same(a, b)
    na, nb = norm(a), norm(b)
    if na == 0 or nb == 0:
        return 0.0
    dot = math.fsum(x * y for x, y in zip(tensorfile.flat(a), tensorfile.flat(b)))
    return dot / (na * nb)


def clip_factors(norms: Sequence[float], clip_milli: int) -> list[float]:
    if clip_milli == 0 or not norms:
        return [1.0] * len(norms)
    m = statistics.median(norms)
    return [1.0 if n == 0 else min(1.0, (clip_milli / 1000) * m / n) for n in norms]


def scale(tensors: Tensors, f: float) -> Tensors:
    if f == 1.0:
        return tensors
    return {n: (tuple(tensors[n][0]), _f32(f * x for x in tensors[n][1])) for n in _names(tensors)}


def mean(deltas: Sequence[Tensors]) -> Tensors:
    if not deltas:
        raise ValueError("no deltas")
    _same(*deltas)
    k = len(deltas)
    out: Tensors = {}
    for n in _names(deltas[0]):
        vals = []
        for column in zip(*(d[n][1] for d in deltas)):
            total = 0.0
            for x in column:                      # left to right, in slot order
                total += x
            vals.append(total / k)
        out[n] = (tuple(deltas[0][n][0]), _f32(vals))
    return out


def median(deltas: Sequence[Tensors]) -> Tensors:
    if not deltas:
        raise ValueError("no deltas")
    _same(*deltas)
    k = len(deltas)
    out: Tensors = {}
    for n in _names(deltas[0]):
        vals = []
        for column in zip(*(d[n][1] for d in deltas)):
            s = sorted(column)
            vals.append(s[k // 2] if k % 2 else (s[k // 2 - 1] + s[k // 2]) / 2)
        out[n] = (tuple(deltas[0][n][0]), _f32(vals))
    return out


def outer_step(theta: Tensors, velocity: Tensors, delta_bar: Tensors, *, outer_opt: str, lr_milli: int,
               mu_milli: int) -> tuple[Tensors, Tensors]:
    _same(theta, velocity, delta_bar)
    eta, mu = lr_milli / 1000, mu_milli / 1000
    if outer_opt == "sgd":
        new = {n: (tuple(theta[n][0]), _f32(t + eta * d for t, d in zip(theta[n][1], delta_bar[n][1])))
               for n in _names(theta)}
        return new, velocity
    if outer_opt != "nesterov":
        raise ValueError("unknown outer optimiser")
    theta_new: Tensors = {}
    vel_new: Tensors = {}
    for n in _names(theta):
        v2 = _f32(mu * v + d for v, d in zip(velocity[n][1], delta_bar[n][1]))
        vel_new[n] = (tuple(theta[n][0]), v2)
        theta_new[n] = (tuple(theta[n][0]),
                        _f32(t + eta * (d + mu * v) for t, d, v in zip(theta[n][1], delta_bar[n][1], v2)))
    return theta_new, vel_new


def aggregate_round(theta: Tensors, velocity: Tensors, deltas_by_slot: Mapping[int, Tensors], manifest):
    slots = sorted(deltas_by_slot)
    if not slots:
        raise ValueError("no deltas")
    deltas = [deltas_by_slot[s] for s in slots]
    norms = [norm(d) for d in deltas]
    factors = clip_factors(norms, manifest.clip_milli)
    clipped = [scale(d, f) for d, f in zip(deltas, factors)]
    bar = mean(clipped) if manifest.aggregator == "mean" else median(clipped)
    theta_new, vel_new = outer_step(theta, velocity, bar, outer_opt=manifest.outer_opt,
                                    lr_milli=manifest.outer_lr_milli, mu_milli=manifest.outer_mu_milli)
    info = {"norms_e6": [to_e6(x) for x in norms],
            "factors_e6": [to_e6(f) for f in factors],
            "cos_e6": [to_e6(cosine(c, bar)) for c in clipped]}
    return theta_new, vel_new, info
