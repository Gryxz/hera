"""The toy objective of the simulation (ticket T12): standard library only, byte-identical on every platform."""
from __future__ import annotations

import hashlib
import math
import struct
from array import array

from hera.dacp import records, seeds, tensorfile
from hera.dacp.aggregate import fl32

RATE = 0.125
HELDOUT_TOL = 0.25


def _target(job, name: str, count: int) -> list[float]:
    key = bytes.fromhex(job.seed)
    out = []
    block = b""
    for j in range(count):
        if j % 8 == 0:
            block = seeds.stream(key, b"toy:" + name.encode("ascii"), j // 8)
        (u,) = struct.unpack_from("<I", block, 4 * (j % 8))
        out.append(fl32((u / 2 ** 32) * 2 - 1))
    return out


def _names(tensors) -> list[str]:
    return sorted(tensors, key=lambda n: n.encode("ascii"))


def _flat_target(job, tensors) -> list[float]:
    out: list[float] = []
    for name in _names(tensors):
        out.extend(_target(job, name, len(tensors[name][1])))
    return out


def _flat(tensors) -> list[float]:
    return list(tensorfile.flat(tensors))


def loss_e6(job, tensors) -> int:
    t, b = _flat_target(job, tensors), _flat(tensors)
    return round(1e6 * math.fsum((x - y) ** 2 for x, y in zip(b, t)) / len(b))


def canary_e6(job, tensors) -> int:
    t, b = _flat_target(job, tensors), _flat(tensors)
    return round(1e6 * math.fsum((x + y) ** 2 for x, y in zip(b, t)) / len(b))


def regress_e6(job, tensors) -> int:
    b = _flat(tensors)
    return round(1e6 * math.fsum(x * x for x in b) / len(b))


def _close(b: list[float], t: list[float], k: int) -> bool:
    n = len(b)
    return abs(b[k % n] - t[k % n]) < HELDOUT_TOL


class Backend:
    name = "fake"

    def layout(self, model_dir, layer_from, layer_to, targets) -> list:
        return [[name, 4, 2] for name in records.layout_names(layer_from, layer_to, targets)]

    def preflight(self, model_dir, job) -> dict:
        return dict(device_ok=True, mem_total_mb=1024, mem_free_mb=1024, model_load_ms=0, steps_per_ks=1_000_000,
                    tok_per_s=1_000_000, peak_mem_mb=1, compute_dtype="fp32",
                    vocab_probe=hashlib.sha256(b"fake").hexdigest())

    def train(self, model_dir, job, a, b, examples, control) -> dict:
        if not examples:
            raise ValueError("no examples")
        names = _names(b)
        targets = {n: _target(job, n, len(b[n][1])) for n in names}
        cur = {n: (tuple(b[n][0]), array("f", b[n][1])) for n in names}
        before = loss_e6(job, cur)
        steps = 0
        yielded = False
        for s in range(job.steps_h):
            if control() == "yield" and s >= job.min_steps:
                yielded = True
                break
            for n in names:
                arr = cur[n][1]
                t = targets[n]
                for j in range(len(arr)):
                    arr[j] = fl32(arr[j] + RATE * (t[j] - arr[j]))
            steps += 1
        count = steps * job.batch
        tok_count = sum(len(examples[i % len(examples)].tokens) for i in range(count))
        return {"b": cur, "steps_done": steps, "examples": count, "tok_count": tok_count, "loss_first_e6": before,
                "loss_last_e6": loss_e6(job, cur), "peak_mem_mb": 1, "yielded": yielded, "compute_dtype": "fp32"}

    def evaluate(self, model_dir, job, a, candidates, sets) -> list[dict]:
        out = []
        probe_n = len(sets.get("probe", ()))
        held_n = len(sets.get("heldout", ())) if "heldout" in sets else 0
        for i, cand in enumerate(candidates):
            b, t = _flat(cand), _flat_target(job, cand)
            held = [_close(b, t, k) for k in range(held_n)]
            out.append(dict(index=i, probe_loss_e6=loss_e6(job, cand), probe_correct=sum(_close(b, t, j)
                            for j in range(probe_n)), probe_n=probe_n, canary_loss_e6=canary_e6(job, cand),
                            regress_loss_e6=regress_e6(job, cand), heldout_correct=sum(held), heldout_n=held_n,
                            heldout_pass=tuple(held)))
        return out

    def tokenize(self, model_dir, texts) -> list[list[int]]:
        return [[b + 1 for b in text.encode("utf-8")] for text in texts]
