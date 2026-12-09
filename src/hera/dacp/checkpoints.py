"""Checkpoint chains (design 6.1, 6.4): genesis, commit, walk, recompute and verify.

Numbers inside a foreign checkpoint record are never trusted: `recompute` reruns the arithmetic from the stored
bytes, and `verify_chain` only ever asks an injected evaluator about the result. Nothing here deletes a checkpoint.
"""
from __future__ import annotations

import hashlib
import re
from typing import Callable, Mapping, Sequence

from hera.artifacts import index
from hera.artifacts.store import ArtifactCorrupt, ArtifactNotFound
from hera.dacp import aggregate, labels, records, seeds, tensorfile
from hera.dacp import store as dstore

MAX_CHAIN = 100_000
KIND = "checkpoint"
_BUNDLE_NAME = re.compile(r"s(0|[1-9][0-9]*)/(.+)", re.ASCII)
_MAX_SLOT = 7


class ChainError(ValueError):
    """A checkpoint chain that cannot be trusted."""


# ---------------------------------------------------------------- bundles

def bundle_encode(deltas_by_slot: Mapping[int, tensorfile.Tensors]) -> tensorfile.Tensors:
    out: tensorfile.Tensors = {}
    for slot in sorted(deltas_by_slot):
        if type(slot) is not int or not 0 <= slot <= _MAX_SLOT:
            raise ValueError("slot out of range")
        for name, (shape, arr) in deltas_by_slot[slot].items():
            out[f"s{slot}/{name}"] = (tuple(shape), arr)
    return out


def bundle_layout(layout_: tensorfile.Layout, slots: int) -> tensorfile.Layout:
    """The layout of the bundle `bundle_encode` writes when every slot 0 to `slots - 1` delivers a delta of
    `layout_`: the largest bundle a round of a job with that many slots can commit."""
    if type(slots) is not int or not 1 <= slots <= _MAX_SLOT + 1:
        raise ValueError("slot count out of range")
    return tuple(sorted((f"s{slot}/{name}", tuple(shape)) for slot in range(slots) for name, shape in layout_))


def bundle_decode(tensors: Mapping) -> dict[int, tensorfile.Tensors]:
    out: dict[int, tensorfile.Tensors] = {}
    for full in tensors:
        m = _BUNDLE_NAME.fullmatch(full)
        if m is None or int(m.group(1)) > _MAX_SLOT:
            raise ValueError("bundle tensor name has no valid slot prefix")
        shape, arr = tensors[full]
        out.setdefault(int(m.group(1)), {})[m.group(2)] = (tuple(shape), arr)
    return dict(sorted(out.items()))


# ---------------------------------------------------------------- writing

def _clock(gateway, at):
    return float(gateway.clock()) if at is None else float(at)


def genesis(conn, store, gateway, manifest_hash: str, manifest, layout_, *, at: float | None = None) -> str:
    """Store the zero momentum and the round-0 checkpoint. The manifest's `genesis_state` must be the stored zero
    state of `layout_`, at whatever salt it has (the caller writes it first, at a salt no other object has, then
    builds the manifest). It is not written again: it only gains the manifest as a parent. The zero momentum takes
    such a salt too (T37), so no two jobs share a genesis object."""
    zeros = tensorfile.zeros_like(layout_)
    parent = index.label_id(manifest_hash)
    with dstore._atomic(conn):
        state = manifest.genesis_state
        try:
            raw = store.get(state)
            is_zero = raw == tensorfile.encode(zeros, salt=tensorfile.decode(raw)[1])
        except (ArtifactNotFound, ArtifactCorrupt, OSError, ValueError):
            is_zero = False
        if not is_zero:
            raise ValueError("the manifest's genesis_state is not the hash of the zero state")
        labels.record_public(conn, store, raw, kind=KIND, parents=[parent])
        labels.scan(conn, store, gateway, state)
        momentum = labels.put_tensors(conn, store, gateway, tensorfile.zeros_like(layout_), kind=KIND,
                                      parents=[parent], fresh=True, reuse=False)
        rec = records.CheckpointManifest(
            job=manifest_hash, state=state, momentum=momentum, round=0, lineage=0, steps_total=0,
            wire_bytes_total=0, probe_loss_e6=0, momentum_reset=False, accepted_slots=(), rejected_slots=(),
            coordinator_id=manifest.coordinator_id, salt=0)
        h, _ = labels.put_record(conn, store, gateway, rec, kind=KIND,
                                 parents=[parent, index.label_id(state), index.label_id(momentum)])
        dstore.insert_checkpoint(conn, checkpoint_hash=h, job_id=manifest.job_id, lineage=0, round=0,
                                 predecessor=None, state_hash=state, momentum_hash=momentum, bundle_hash=None,
                                 origin="own", at=_clock(gateway, at), verified=True)
    return h


def _unchanged(store, tensors, previous: str) -> bool:
    """True when `tensors` encode, at the salt stored in the file `previous`, to exactly that file."""
    try:
        salt = _salt(store, previous)
    except (ArtifactNotFound, ArtifactCorrupt, OSError, ValueError):
        return False
    return hashlib.sha256(tensorfile.encode(tensors, salt=salt)).hexdigest() == previous


def load(store, checkpoint_hash: str) -> records.CheckpointManifest:
    try:
        return records.decode(store.get(checkpoint_hash), kind="dacp/checkpoint")
    except (records.RecordError, ArtifactNotFound, ArtifactCorrupt, OSError) as e:
        raise ChainError(f"checkpoint {checkpoint_hash} cannot be read: {e}") from None


def commit(conn, store, gateway, *, job, predecessor_hash: str, theta, velocity, deltas_by_slot, rejected_slots,
           eval_report_hash: str, probe_loss_e6: int, heldout, steps_total: int, wire_bytes_total: int,
           lineage: int, coordinator_id: str, momentum_reset: bool, at: float,
           delta_hashes: Mapping[int, str] | None = None) -> str:
    """Write the state, momentum, bundle and checkpoint record of the next round and insert the verified `own`
    row. `job` is the `JobManifest` (stored already); `heldout` is `(correct, n)` or None; `delta_hashes` maps a
    slot to its delta artifact so that the bundle's label derives from them."""
    manifest_hash = records.record_hash(job)
    pred = load(store, predecessor_hash)
    if pred.job != manifest_hash:
        raise ChainError("the predecessor belongs to another job")
    parent = index.label_id(manifest_hash)
    delta_parents = [index.label_id(delta_hashes[s]) for s in sorted(delta_hashes or {})]
    with dstore._atomic(conn):
        # T37: an unchanged state or momentum names the predecessor's file and writes no label; everything else
        # takes a fresh salt, so it never becomes a byte-identical worker output or another job's object.
        state = pred.state if _unchanged(store, theta, pred.state) else labels.put_tensors(
            conn, store, gateway, theta, kind=KIND, parents=[parent, index.label_id(predecessor_hash)], fresh=True)
        momentum = pred.momentum if _unchanged(store, velocity, pred.momentum) else labels.put_tensors(
            conn, store, gateway, velocity, kind=KIND, parents=[parent, index.label_id(predecessor_hash)],
            fresh=True)
        bundle = labels.put_tensors(conn, store, gateway, bundle_encode(deltas_by_slot), kind=KIND,
                                    parents=[parent, *delta_parents], fresh=True)
        rec = records.CheckpointManifest(
            job=manifest_hash, state=state, momentum=momentum, predecessor=predecessor_hash, bundle=bundle,
            eval_report=eval_report_hash, round=pred.round + 1, lineage=lineage, steps_total=steps_total,
            wire_bytes_total=wire_bytes_total, probe_loss_e6=probe_loss_e6, momentum_reset=momentum_reset,
            accepted_slots=tuple(sorted(deltas_by_slot)), rejected_slots=tuple(sorted(rejected_slots)),
            heldout_correct=None if heldout is None else heldout[0],
            heldout_n=None if heldout is None else heldout[1], coordinator_id=coordinator_id, salt=0)
        h, _ = labels.put_record(conn, store, gateway, rec, kind=KIND,
                                 parents=[parent, index.label_id(state), index.label_id(momentum),
                                          index.label_id(bundle), index.label_id(eval_report_hash)])
        dstore.insert_checkpoint(conn, checkpoint_hash=h, job_id=job.job_id, lineage=lineage, round=pred.round + 1,
                                 predecessor=predecessor_hash, state_hash=state, momentum_hash=momentum,
                                 bundle_hash=bundle, origin="own", at=float(at), verified=True)
    return h


def move_head_pin(conn, job_id: str, new_hash: str, *, at: float) -> None:
    name = f"dacp:{job_id}:head"
    with dstore._atomic(conn):
        for (old,) in conn.execute("SELECT hash FROM artifact_pins WHERE name = ?", (name,)).fetchall():
            if old != new_hash:
                index.unpin(conn, old, name)
        if not any(p[0] == name for p in index.pins(conn, new_hash)):
            index.pin(conn, new_hash, name, actor="rule:dacp-head")


# ---------------------------------------------------------------- reading

def walk(store, head_hash: str) -> list[tuple[str, records.CheckpointManifest]]:
    """From the head back to genesis. Refuses a missing or unreadable object, a round that is not the
    predecessor's plus 1, a change of job, and a chain longer than `MAX_CHAIN`."""
    out: list[tuple[str, records.CheckpointManifest]] = []
    h = head_hash
    while True:
        if len(out) >= MAX_CHAIN:
            raise ChainError("the chain is too long")
        cur = load(store, h)
        if out:
            prev = out[-1][1]
            if prev.round != cur.round + 1:
                raise ChainError("round is not the predecessor's plus 1")
            if prev.job != cur.job:
                raise ChainError("the chain changes job")
        out.append((h, cur))
        if cur.predecessor is None:
            return out
        h = cur.predecessor


def _decode(store, h: str) -> tensorfile.Tensors:
    try:
        return tensorfile.decode(store.get(h))[0]
    except (tensorfile.TensorFileError, ArtifactNotFound, ArtifactCorrupt, OSError) as e:
        raise ChainError(str(e)) from None


def _salt(store, h: str) -> int:
    return tensorfile.decode(store.get(h))[1]


def recompute(store, manifest, prev: records.CheckpointManifest, cur: records.CheckpointManifest) -> bool:
    """Redo the round's arithmetic from stored bytes; True iff the result hashes to `cur.state` and
    `cur.momentum` (with the salts stored in those files)."""
    try:
        if cur.bundle is None or cur.predecessor is None or cur.round != prev.round + 1:
            return False
        theta = _decode(store, prev.state)
        if cur.momentum_reset:
            velocity = tensorfile.zeros_like(tensorfile.layout(store.get(prev.momentum)))
        else:
            velocity = _decode(store, prev.momentum)
        deltas = bundle_decode(_decode(store, cur.bundle))
        if sorted(deltas) != list(cur.accepted_slots):
            return False
        new_theta, new_velocity, _info = aggregate.aggregate_round(theta, velocity, deltas, manifest)
        ok_state = hashlib.sha256(tensorfile.encode(new_theta, salt=_salt(store, cur.state))).hexdigest()
        ok_momentum = hashlib.sha256(tensorfile.encode(new_velocity, salt=_salt(store, cur.momentum))).hexdigest()
    except (ChainError, ValueError, OverflowError, ArtifactNotFound, ArtifactCorrupt, OSError):
        # OverflowError: a stored bundle can drive the float32 arithmetic past its maximum (DACP-7).
        return False
    return ok_state == cur.state and ok_momentum == cur.momentum


def _genesis_ok(store, manifest, gen: records.CheckpointManifest) -> bool:
    try:
        if gen.state != manifest.genesis_state or gen.round != 0:
            return False
        raw = store.get(gen.state)
        lay, salt = tensorfile.layout(raw), _salt(store, gen.state)
        if raw != tensorfile.encode(tensorfile.zeros_like(lay), salt=salt):
            return False
        m_raw = store.get(gen.momentum)
        m_lay = tensorfile.layout(m_raw)
        if m_lay != lay or m_raw != tensorfile.encode(tensorfile.zeros_like(m_lay), salt=_salt(store, gen.momentum)):
            return False
        if len(lay) != manifest.n_tensors or sum(_count(s) for _, s in lay) != manifest.n_params:
            return False
        a_raw = store.get(manifest.a_file)
        a_layout = [(n, tuple(s)) for n, s in tensorfile.layout(a_raw)]
        if any(len(s) != 2 for _, s in a_layout):
            return False
        salt = _salt(store, manifest.a_file)
        return tensorfile.encode(seeds.make_a(bytes.fromhex(manifest.seed), a_layout), salt=salt) == a_raw
    except (ChainError, ValueError, tensorfile.TensorFileError, ArtifactNotFound, ArtifactCorrupt, OSError):
        return False


def _count(shape) -> int:
    n = 1
    for d in shape:
        n *= d
    return n


def verify_chain(store, head_hash: str, manifest, *, evaluate: Callable[[str], object] | None) -> tuple[str | None, int]:
    """Design 6.4, steps 1 to 5. Returns the newest checkpoint that passes and the number of rounds whose
    recompute matched. `evaluate(state_hash)` returns an object with `.ok` (None skips step 5)."""
    try:
        chain = list(reversed(walk(store, head_hash)))          # genesis first
        manifest_hash = records.record_hash(manifest)
        for h, rec in chain:                                     # step 1: every named object exists and verifies
            for ref in records.artifact_refs(rec):
                store.get(ref)
            if rec.job != manifest_hash:                         # step 2: one manifest for the whole chain
                return None, 0
    except (ChainError, ArtifactNotFound, ArtifactCorrupt, OSError):
        return None, 0
    if not _genesis_ok(store, manifest, chain[0][1]):           # step 3
        return None, 0
    good = [chain[0][0]]
    matched = 0
    for (_, prev), (h, cur) in zip(chain, chain[1:]):           # step 4: stop at the first round that fails
        if not recompute(store, manifest, prev, cur):
            break
        matched += 1
        good.append(h)
    by_hash = dict(chain)
    for h in reversed(good):                                    # step 5: newest first
        if evaluate is None or evaluate(by_hash[h].state).ok:
            return h, matched
    return None, matched
