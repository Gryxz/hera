"""Calibration metrics and temperature scaling (DEC.2).

Pure, stdlib-only functions over the decision-log representation: every probability is an ``int``
(parts per million) or a ``Fraction``; a finite ``float`` is accepted and converted exactly. NaN,
infinity and ``bool`` are refused (``ValueError``). A sample is ``(probs, label)``: ``probs`` is a
sequence of per-class probabilities summing to exactly 1 (ppm ints sum to 1_000_000) and ``label``
is the index of the true class. For the binary Brier score ``brier_binary`` takes the probability of
the positive class and a 0/1 outcome.

Conventions, stated once:

- ECE uses the top-label confidence (largest probability; ties go to the lowest index) and
  ``n_bins`` equal-width bins on [0, 1]: bin ``i`` is ``[i/n, (i+1)/n)``, the last bin also holds
  confidence exactly 1. ECE = sum over bins of ``(count/N) * |accuracy - mean confidence|``.
  Metrics return exact ``Fraction`` values.
- The bootstrap CI resamples the N samples with replacement, ``n_boot`` times, with a
  ``random.Random(seed)`` made inside the call (never the global ``random``), and returns the
  percentile interval ``(sorted[floor(a/2*B)], sorted[min(B-1, ceil((1-a/2)*B)-1)])`` with
  ``a = 1 - level``.
- Temperature scaling treats ``log p`` as the logits ``z`` and fits ``T`` in [T_MIN, T_MAX] by
  minimising NLL of ``softmax(z / T)`` with a fixed-iteration golden-section search over
  ``beta = 1/T`` (NLL is convex in beta). Probabilities below ``P_FLOOR`` are floored before the
  log. Deterministic; no clock, no I/O, no global state.
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass
from fractions import Fraction
from typing import Iterable, Sequence

PPM = 1_000_000
T_MIN = 0.05
T_MAX = 20.0
P_FLOOR = 1e-9
_GOLDEN_ITERS = 120
_INV_PHI = (math.sqrt(5) - 1) / 2

Sample = tuple  # (probs: Sequence[int | Fraction | float], label: int)


def _frac(x) -> Fraction:
    if isinstance(x, bool):
        raise ValueError("bool is not a probability")
    if isinstance(x, int):
        return Fraction(x, PPM)
    if isinstance(x, Fraction):
        return x
    if isinstance(x, float):
        if not math.isfinite(x):
            raise ValueError("NaN/inf probability refused")
        return Fraction(x)
    raise ValueError(f"unsupported probability type {type(x).__name__}")


def _vec(probs) -> tuple:
    if isinstance(probs, (str, bytes)) or not hasattr(probs, "__iter__"):
        raise ValueError("probs must be a sequence")
    v = tuple(_frac(p) for p in probs)
    if len(v) < 2:
        raise ValueError("need at least two classes")
    if any(p < 0 or p > 1 for p in v):
        raise ValueError("probability outside [0, 1]")
    if sum(v) != 1:
        raise ValueError("probabilities must sum to exactly 1")
    return v


def _samples(samples: Iterable) -> list:
    out = []
    for item in samples:
        probs, label = item
        v = _vec(probs)
        if isinstance(label, bool) or not isinstance(label, int) or not 0 <= label < len(v):
            raise ValueError("label must be a class index")
        out.append((v, label))
    if not out:
        raise ValueError("no samples")
    if len({len(v) for v, _ in out}) != 1:
        raise ValueError("samples differ in class count")
    return out


def _top(v: tuple) -> tuple:
    k = max(range(len(v)), key=lambda i: (v[i], -i))
    return k, v[k]


@dataclass(frozen=True)
class Bin:
    index: int
    lower: Fraction
    upper: Fraction
    count: int
    mean_confidence: Fraction | None    # None when count == 0
    accuracy: Fraction | None


def reliability_table(samples: Iterable, n_bins: int = 10) -> tuple:
    """Per equal-width bin: count, mean confidence, accuracy (top-label)."""
    if isinstance(n_bins, bool) or not isinstance(n_bins, int) or n_bins < 1:
        raise ValueError("n_bins must be a positive int")
    data = _samples(samples)
    cnt = [0] * n_bins
    conf = [Fraction(0)] * n_bins
    hit = [0] * n_bins
    for v, y in data:
        k, c = _top(v)
        b = min(int(c * n_bins), n_bins - 1)
        cnt[b] += 1
        conf[b] += c
        hit[b] += 1 if k == y else 0
    return tuple(
        Bin(i, Fraction(i, n_bins), Fraction(i + 1, n_bins), cnt[i],
            conf[i] / cnt[i] if cnt[i] else None, Fraction(hit[i], cnt[i]) if cnt[i] else None)
        for i in range(n_bins))


def ece(samples: Iterable, n_bins: int = 10) -> Fraction:
    data = _samples(samples)
    n = len(data)
    return sum((Fraction(b.count, n) * abs(b.accuracy - b.mean_confidence)
                for b in reliability_table(data, n_bins) if b.count), Fraction(0))


def ece_bootstrap_ci(samples: Iterable, n_bins: int = 10, n_boot: int = 1000, level: Fraction = Fraction(95, 100),
                     *, seed: int) -> tuple:
    """Percentile bootstrap CI for ECE; same seed, same result."""
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise ValueError("seed must be an int")
    if isinstance(n_boot, bool) or not isinstance(n_boot, int) or n_boot < 1:
        raise ValueError("n_boot must be a positive int")
    level = _frac(level) if not isinstance(level, int) else Fraction(level)
    if not 0 < level < 1:
        raise ValueError("level must be in (0, 1)")
    data = _samples(samples)
    n = len(data)
    rng = random.Random(seed)
    vals = sorted(ece([data[rng.randrange(n)] for _ in range(n)], n_bins) for _ in range(n_boot))
    a = 1 - level
    lo = vals[int(a / 2 * n_boot)]
    hi = vals[min(n_boot - 1, math.ceil((1 - a / 2) * n_boot) - 1)]
    return lo, hi


def brier(samples: Iterable) -> Fraction:
    """Multiclass Brier: mean over samples of sum_k (p_k - y_k)^2."""
    data = _samples(samples)
    tot = sum((sum(((p - (1 if k == y else 0)) ** 2 for k, p in enumerate(v)), Fraction(0)) for v, y in data),
              Fraction(0))
    return tot / len(data)


def brier_binary(pairs: Iterable) -> Fraction:
    """Classical binary Brier: mean of (p - o)^2, p = P(positive), o in {0, 1}."""
    tot, n = Fraction(0), 0
    for p, o in pairs:
        p = _frac(p)
        if not 0 <= p <= 1:
            raise ValueError("probability outside [0, 1]")
        if isinstance(o, bool) or o not in (0, 1):
            raise ValueError("outcome must be 0 or 1")
        tot += (p - o) ** 2
        n += 1
    if not n:
        raise ValueError("no samples")
    return tot / n


def _logits(data: list) -> list:
    return [([math.log(max(float(p), P_FLOOR)) for p in v], y) for v, y in data]


def nll_at(samples: Iterable, temperature: float) -> float:
    """Mean negative log-likelihood of softmax(log p / T)."""
    if not isinstance(temperature, (int, float)) or isinstance(temperature, bool) \
            or not math.isfinite(temperature) or temperature <= 0:
        raise ValueError("temperature must be a finite positive number")
    return _nll(_logits(_samples(samples)), 1.0 / temperature)


def _nll(zs: list, beta: float) -> float:
    tot = 0.0
    for z, y in zs:
        s = [beta * x for x in z]
        m = max(s)
        tot += m + math.log(sum(math.exp(x - m) for x in s)) - s[y]
    return tot / len(zs)


def fit_temperature(samples: Iterable) -> float:
    """Temperature T minimising NLL (golden-section on beta = 1/T over [1/T_MAX, 1/T_MIN])."""
    zs = _logits(_samples(samples))
    a, b = 1.0 / T_MAX, 1.0 / T_MIN
    c, d = b - _INV_PHI * (b - a), a + _INV_PHI * (b - a)
    fc, fd = _nll(zs, c), _nll(zs, d)
    for _ in range(_GOLDEN_ITERS):
        if fc < fd:
            b, d, fd = d, c, fc
            c = b - _INV_PHI * (b - a)
            fc = _nll(zs, c)
        else:
            a, c, fc = c, d, fd
            d = a + _INV_PHI * (b - a)
            fd = _nll(zs, d)
    return 1.0 / ((a + b) / 2)


def apply_temperature(probs: Sequence, temperature: float) -> tuple:
    """softmax(log p / T) as floats (a derived view, not a decision-log value)."""
    if not isinstance(temperature, (int, float)) or isinstance(temperature, bool) \
            or not math.isfinite(temperature) or temperature <= 0:
        raise ValueError("temperature must be a finite positive number")
    z = [math.log(max(float(p), P_FLOOR)) / temperature for p in _vec(probs)]
    m = max(z)
    e = [math.exp(x - m) for x in z]
    s = sum(e)
    return tuple(x / s for x in e)
