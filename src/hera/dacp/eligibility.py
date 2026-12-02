"""Yield and device-settings policy (design 7.2, 7.3). Pure: no clock, no machine access."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Sample:
    on_battery: bool | None
    thermal_state: str | None
    cpu_load_1m_milli: int | None
    cores: int
    mem_free_mb: int | None


@dataclass(frozen=True)
class Policy:
    load_pause_milli_per_core: int = 900
    mem_floor_mb: int = 1024
    resume_after_ms: int = 180_000


@dataclass(frozen=True)
class State:
    mode: str = "RUN"
    eligible_since_ms: int | None = None


def _must_pause(s: Sample, p: Policy) -> bool:
    # A None field never pauses.
    if s.on_battery is True:
        return True
    if s.thermal_state in ("serious", "critical"):
        return True
    if s.cpu_load_1m_milli is not None and s.cpu_load_1m_milli > s.cores * p.load_pause_milli_per_core:
        return True
    return s.mem_free_mb is not None and s.mem_free_mb < p.mem_floor_mb


def decide(sample: Sample, state: State, now_ms: int, policy: Policy = Policy()) -> State:
    if _must_pause(sample, policy):
        return State("PAUSE", None)
    since = state.eligible_since_ms
    if state.mode == "PAUSE":
        if since is None:
            since = now_ms
        if now_ms - since < policy.resume_after_ms:
            return State("PAUSE", since)
    return State("THROTTLE" if sample.thermal_state == "fair" else "RUN", None)


def control_for(mode: str) -> str:
    return {"RUN": "", "THROTTLE": "throttle", "PAUSE": "yield"}[mode]


def settings(batch: int, mem_free_mb: int, peak_mb_at_1: int, mb_per_extra_example: int) -> dict:
    budget = mem_free_mb * 80 // 100
    mb = 1
    for cand in (8, 4, 2, 1):
        if batch % cand == 0 and peak_mb_at_1 + (cand - 1) * mb_per_extra_example <= budget:
            mb = cand
            break
    return {"micro_batch": mb, "accumulate": batch // mb, "grad_checkpoint": mb < 2}
