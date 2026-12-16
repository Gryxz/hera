"""Sample training eligibility outside the listener and publish it through control files."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import tempfile
import time
from collections.abc import Callable

from hera import capability
from hera.dacp import eligibility

_TICK_NS = 10_000_000_000


def _scaled(value: object, factor: int) -> int | None:
    if type(value) not in (int, float) or value < 0:
        return None
    try:
        return int(value * factor)
    except (OverflowError, ValueError):
        return None


def step(sample_fn: Callable[[], object], state: eligibility.State, now_ms: int) -> tuple[eligibility.State, str]:
    try:
        raw = sample_fn()
    except Exception:
        raw = None
    sample = raw if type(raw) is dict else {}
    battery = sample.get("on_battery")
    thermal = sample.get("thermal_state")
    cores = sample.get("cores_logical")
    valid_cores = type(cores) is int and cores >= 1
    normalized = eligibility.Sample(
        on_battery=battery if type(battery) is bool else None,
        thermal_state=thermal if type(thermal) is str else None,
        cpu_load_1m_milli=_scaled(sample.get("cpu_load_1m"), 1000) if valid_cores else None,
        cores=cores if valid_cores else 1,
        mem_free_mb=_scaled(sample.get("ram_available_gb"), 1024),
    )
    updated = eligibility.decide(normalized, state, now_ms)
    return updated, eligibility.control_for(updated.mode)


def write_control(control_dir: str | Path, control: str) -> None:
    if control not in ("", "yield", "throttle"):
        raise ValueError("unknown control state")
    root = Path(control_dir)
    heartbeat = root / "monitor"
    # Stage before withdrawing the heartbeat so its inode differs from the current one.
    fd, temporary = tempfile.mkstemp(prefix=".monitor-", dir=root)
    try:
        os.close(fd)
        heartbeat.unlink(missing_ok=True)
        if control:
            try:
                flag = os.open(root / control, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                pass
            else:
                os.close(flag)
        for name in ("yield", "throttle"):
            if name != control:
                (root / name).unlink(missing_ok=True)
        os.replace(temporary, heartbeat)
    finally:
        Path(temporary).unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--control-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    if not args.control_dir.is_dir():
        parser.error("--control-dir must be an existing directory")
    sampler = capability.LocalCapabilityProvider().sample_load
    state = eligibility.State()
    try:
        while True:
            now = time.monotonic_ns()
            state, control = step(sampler, state, now // 1_000_000)
            try:
                write_control(args.control_dir, control)
            except OSError:
                pass  # Retry on the next tick.
            time.sleep(max(0, now + _TICK_NS - time.monotonic_ns()) / 1_000_000_000)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
