"""`hera bench`: measure before deciding about faster code (RS-T01; docs/dev-notes/HERA-UX-RUST-DECISIONS.md).

Standard library only, no network. Everything is written inside one temporary directory that is removed on exit.
A benchmark returns integers only: bytes, items and micros (or {"skipped": 1} when what it needs is absent).
A number printed here is a measurement, not a decision."""
from __future__ import annotations

import hashlib
import importlib
import os
import tempfile
import time
from collections.abc import Callable, Sequence

_UNIT_DIVISOR = 1              # tests shrink every size by this factor
MIB = 1 << 20
NAMES = ("sha256", "manifest", "store_put", "aggregate", "scan")
RATE_UNIT = {"sha256": "MB/s", "manifest": "items/s", "store_put": "MB/s", "aggregate": "items/s", "scan": "MB/s"}
SKIPPED = {"skipped": 1}


def _micros(t0: float, t1: float) -> int:
    return max(1, int((t1 - t0) * 1_000_000))


def _sha256(scale: int, clock: Callable[[], float], tmp: str) -> dict[str, int]:
    n = (64 * MIB * scale) // _UNIT_DIVISOR
    block = bytes(min(MIB, n)) if n else b""
    h = hashlib.sha256()
    t0 = clock()
    left = n
    while left > 0:
        h.update(block[:left] if left < len(block) else block)
        left -= len(block)
    t1 = clock()
    return {"bytes": n, "micros": _micros(t0, t1)}


def _manifest(scale: int, clock: Callable[[], float], tmp: str) -> dict[str, int]:
    from .artifacts.manifest import encode_manifest, parse_manifest
    n = (20000 * scale) // _UNIT_DIVISOR
    entries = [{"path": f"dir{i // 100}/file{i}.bin", "sha256": hashlib.sha256(str(i).encode()).hexdigest(),
                "size": i} for i in range(n)]
    t0 = clock()
    parse_manifest(encode_manifest(entries))
    t1 = clock()
    return {"items": n, "micros": _micros(t0, t1)}


def _store_put(scale: int, clock: Callable[[], float], tmp: str) -> dict[str, int]:
    from .artifacts.store import LocalArtifactStore
    n = (64 * MIB * scale) // _UNIT_DIVISOR
    src = os.path.join(tmp, "put-source.bin")
    block = bytes(min(MIB, n)) if n else b""
    with open(src, "wb") as f:
        left = n
        while left > 0:
            f.write(block[:left] if left < len(block) else block)
            left -= len(block)
    store = LocalArtifactStore(os.path.join(tmp, "store"))
    t0 = clock()
    h = store.put_file(src)
    ok = store.verify(h)
    t1 = clock()
    if not ok:
        raise RuntimeError("the benchmark store failed its own verify")
    return {"bytes": n, "micros": _micros(t0, t1)}


def _optional(module: str):
    try:
        return importlib.import_module(module)
    except ImportError:
        return None


def _aggregate(scale: int, clock: Callable[[], float], tmp: str) -> dict[str, int]:
    agg, seeds = _optional("hera.dacp.aggregate"), _optional("hera.dacp.seeds")
    if agg is None or seeds is None:
        return dict(SKIPPED)
    from types import SimpleNamespace
    n = (700_000 * scale) // _UNIT_DIVISOR
    seed = bytes(32)

    def tensors(label: str) -> dict:
        return {"w": ((n,), seeds.a_values(seed, label, n, 64))}

    deltas = {slot: tensors(f"bench.delta{slot}") for slot in range(3)}
    theta, velocity = tensors("bench.theta"), {"w": ((n,), seeds.a_values(seed, "bench.velocity", n, 64))}
    manifest = SimpleNamespace(aggregator="mean", clip_milli=2000, outer_opt="nesterov",
                               outer_lr_milli=700, outer_mu_milli=900)
    t0 = clock()
    agg.aggregate_round(theta, velocity, deltas, manifest)
    t1 = clock()
    return {"items": 3 * n, "micros": _micros(t0, t1)}


def _scan(scale: int, clock: Callable[[], float], tmp: str) -> dict[str, int]:
    seeds = _optional("hera.dacp.seeds")
    if seeds is None:
        return dict(SKIPPED)
    from .dhca import transfer
    from .privacy.scanners import default_scanners
    total = (16 * MIB * scale) // _UNIT_DIVISOR
    size = min(MIB, total)
    key = bytes(32)
    # seeds.stream gives 32 bytes per call: build one block outside the timed part and reuse it for every slice.
    block = b"".join(seeds.stream(key, b"bench:scan", i) for i in range((size + 31) // 32))[:size]
    keep, scanners = transfer.SCAN_OVERLAP, default_scanners()
    t0 = clock()
    tail, left = b"", total
    while left > 0:
        piece = block[:left] if left < len(block) else block
        window = tail + piece
        for sc in scanners:
            sc(window)
        tail = window[-keep:]
        left -= len(piece)
    t1 = clock()
    return {"bytes": total, "micros": _micros(t0, t1)}


_RUNNERS = {"sha256": _sha256, "manifest": _manifest, "store_put": _store_put, "aggregate": _aggregate,
            "scan": _scan}


def run(names: Sequence[str], *, size_scale: int = 1, clock: Callable[[], float] = time.perf_counter
        ) -> dict[str, dict[str, int]]:
    unknown = [n for n in names if n not in _RUNNERS]
    if unknown:
        raise ValueError(f"unknown benchmark: {', '.join(unknown)}")
    out: dict[str, dict[str, int]] = {}
    with tempfile.TemporaryDirectory(prefix="hera-bench-") as tmp:
        for name in names:
            out[name] = _RUNNERS[name](size_scale, clock, tmp)
    return out


def line(name: str, fields: dict[str, int]) -> str:
    """One text line: an integer rate (MB is 10**6 bytes) or `skipped`."""
    if fields.get("skipped"):
        return f"{name}: skipped (what it needs is not in this version yet)"
    if "bytes" in fields:
        rate = fields["bytes"] // fields["micros"]                # bytes per microsecond = MB per second
    else:
        rate = fields["items"] * 1_000_000 // fields["micros"]
    return f"{name}: {rate} {RATE_UNIT[name]}"


def add_parser(sub) -> None:
    p = sub.add_parser("bench", help="measure hashing, manifest, artifact store, aggregation and scanner speed "
                                     "on this computer (no network; temporary files only)")
    p.add_argument("--only", action="append", metavar="NAME", help=f"one of {', '.join(NAMES)}; repeat for several")
    p.add_argument("--scale", type=int, default=1, help="multiply every size, 1 to 64 (default 1)")
    p.add_argument("--json", action="store_true", help="print the integers as JSON")


def main(a) -> int:
    import json
    import sys
    names = list(a.only) if a.only else list(NAMES)
    bad = [n for n in names if n not in _RUNNERS]
    if bad:
        print(f"error: unknown benchmark {', '.join(bad)}; choose from {', '.join(NAMES)}", file=sys.stderr)
        return 2
    if not 1 <= a.scale <= 64:
        print("error: --scale must be between 1 and 64", file=sys.stderr)
        return 2
    res = run(names, size_scale=a.scale)
    if a.json:
        print(json.dumps(res, indent=2, sort_keys=True))
    else:
        for n in names:
            print(line(n, res[n]))
    return 0
