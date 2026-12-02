"""Deterministic seeds (design 4.4): A values, shard order, slot windows, spot-check draw.

No `random`, no `secrets`; everything is a function of its arguments.
"""
from __future__ import annotations

import array
import hashlib
import hmac
import math
import struct
from typing import Sequence


def stream(key: bytes, label: bytes, i: int) -> bytes:
    return hashlib.sha256(key + b"\x00" + label + b"\x00" + struct.pack("<Q", i)).digest()


def a_values(seed: bytes, name: str, count: int, fan_in: int) -> array.array:
    scale = math.sqrt(fan_in)
    label = b"a:" + name.encode("ascii")
    out = array.array("f")
    block = b""
    for j in range(count):
        if j % 8 == 0:
            block = stream(seed, label, j // 8)
        (u,) = struct.unpack_from("<I", block, 4 * (j % 8))
        out.append(((u / 2 ** 32) * 2 - 1) / scale)
    return out


def make_a(seed: bytes, layout_: Sequence[tuple[str, tuple[int, int]]]) -> dict:
    out = {}
    for name, (r, fan_in) in layout_:
        out[name] = ((r, fan_in), a_values(seed, name, r * fan_in, fan_in))
    return out


def order(seed: bytes, epoch: int, n: int) -> list[int]:
    prefix = seed + b"\x00" + b"perm" + b"\x00" + struct.pack("<Q", epoch)
    keyed = [(hashlib.sha256(prefix + struct.pack("<Q", i)).digest(), i) for i in range(n)]
    keyed.sort()
    return [i for _, i in keyed]


def slot_window(seed: bytes, n: int, *, round: int, slot: int, slots: int, steps_h: int, batch: int) -> list[int]:
    per_slot = steps_h * batch
    if per_slot <= 0 or n < per_slot:
        raise ValueError("not enough examples for one slot")
    usable = (n // per_slot) * per_slot
    start = (round * slots + slot) * per_slot
    epoch = start // usable
    off = start % usable
    return order(seed, epoch, n)[off:off + per_slot]


def spot_draw(spot_key: bytes, job_id: str, round: int, delivered: Sequence[int], num: int, den: int) -> int | None:
    if not delivered:
        return None
    msg = b"spot\x00" + job_id.encode("ascii") + struct.pack("<I", round)
    d = hmac.new(spot_key, msg, hashlib.sha256).digest()
    if int.from_bytes(d[0:8], "little") % den >= num:
        return None
    ordered = sorted(delivered)
    return ordered[int.from_bytes(d[8:16], "little") % len(ordered)]
