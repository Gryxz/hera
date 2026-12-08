"""Shared training bookkeeping for the device backends."""
from __future__ import annotations

import hashlib
import struct


def probe_hash(tokens) -> str:
    return hashlib.sha256(b"".join(struct.pack("<I", token) for token in tokens)).hexdigest()


def warmup(job, step: int) -> float:
    scale = min(1.0, (step + 1) / job.warmup_steps) if job.warmup_steps else 1.0
    return job.lr_e9 / 1e9 * scale


def batches(examples, job):
    count = job.steps_h * job.batch
    if len(examples) < count:
        raise ValueError("train shard is shorter than the scheduled training")
    for start in range(0, count, job.batch):
        yield examples[start:start + job.batch]


def scores(index, sets, measure):
    summary = {}
    for name in ("probe", "canary", "regress", "heldout"):
        losses, correct = [], []
        for example in sets.get(name, ()):
            loss, passed = measure(example)
            losses.append(loss)
            correct.append(passed)
        summary[name] = (round(1e6 * sum(losses) / len(losses)) if losses else 0, correct)
    probe_loss, probe = summary["probe"]
    _, heldout = summary["heldout"]
    return dict(index=index, probe_loss_e6=probe_loss, probe_correct=sum(probe), probe_n=len(probe),
                canary_loss_e6=summary["canary"][0], regress_loss_e6=summary["regress"][0],
                heldout_correct=sum(heldout), heldout_n=len(heldout), heldout_pass=tuple(heldout))
