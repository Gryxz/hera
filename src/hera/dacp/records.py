"""DACP record artifacts: strict canonical-JSON records built from the DHCA codec's building blocks.

No free string and no float in any record (reals are scaled integers). Pure: no clock, no randomness, no I/O.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, fields, replace
from typing import Callable, ClassVar

from hera.dhca import protocol as P

RECORD_VERSION = 1


class RecordError(ValueError):
    """A record that the strict codec refuses."""


RECORDS: dict[str, type] = {}
CAPS: dict[str, int] = {}          # kind -> byte cap

SALT = P.int_kind(0, 4095)
E6 = P.int_kind(-(2 ** 62), 2 ** 62)
COUNT = P.int_kind(0, 2 ** 40)
CREATED_MS = P.int_kind(0, 2 ** 53 - 1)
SMALL = P.int_kind(0, 65535)


# The key words of the gateway's secret scanner (`privacy/scanners/secrets.py`, the `generic_assignment` rule): a
# JSON key containing one of them, followed by a value of 8 or more characters (a hash, a list of ids, a long
# number), is read as an assigned secret, and no salt can change a key name. So no record field may contain one
# (design DR6, architect answer 2026-12-02). tests/test_dacp_labels.py keeps this list equal to the scanner's.
CREDENTIAL_WORDS = re.compile(r"password|passwd|secret|token|api[_-]?key", re.IGNORECASE)


def check_field_names(cls) -> None:
    """Refuse a record class (or a class nested in one of its lists) with a field name the scanner would flag."""
    for f in fields(cls):
        if CREDENTIAL_WORDS.search(f.name):
            raise RecordError(f"{cls.__name__}.{f.name}: a field name must not contain a secret-scanner key word")
        item = getattr(f.metadata.get("kind"), "item", None)
        if isinstance(item, type):
            check_field_names(item)


def register(cls):
    """Class decorator: add `cls` to `RECORDS` under `cls.KIND`; a duplicate or empty kind, or a field name
    the secret scanner would flag, is refused."""
    kind = getattr(cls, "KIND", "")
    if not kind:
        raise RecordError("record class has no KIND")
    if kind in RECORDS:
        raise RecordError(f"duplicate record kind {kind}")
    check_field_names(cls)
    RECORDS[kind] = cls
    return cls


def encode(rec) -> bytes:
    kind = getattr(type(rec), "KIND", "")
    if RECORDS.get(kind) is not type(rec):
        raise RecordError("not a registered record")
    cap = CAPS.get(kind)
    if cap is None:
        raise RecordError("record kind has no byte cap")
    try:
        data = P.canonical({"kind": kind, "v": RECORD_VERSION, **P.to_plain(rec)})
    except (ValueError, TypeError, RecursionError):
        raise RecordError("record cannot be encoded") from None
    if len(data) > cap:
        raise RecordError("oversize record")
    return data


def decode(data: bytes, *, kind: str | None = None):
    """Strictly decode one canonical record; anything else raises `RecordError`."""
    if type(data) is not bytes:
        raise RecordError("expected bytes")
    if kind is not None and (kind not in RECORDS or kind not in CAPS):
        raise RecordError("unknown record kind")
    if len(data) > max(CAPS.values(), default=0):
        raise RecordError("oversize record")
    try:
        text = data.decode("ascii")
        obj = json.loads(text, object_pairs_hook=P.no_dupes, parse_float=P.refuse_number,
                         parse_constant=P.refuse_number)
    except P.ProtocolError:
        raise RecordError("not canonical JSON") from None
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise RecordError("not canonical JSON") from None
    if type(obj) is not dict:
        raise RecordError("expected object")
    got, version = obj.pop("kind", None), obj.pop("v", None)
    if type(got) is not str or got not in RECORDS:
        raise RecordError("unknown record kind")
    if kind is not None and got != kind:
        raise RecordError("record kind mismatch")
    if type(version) is not int or version != RECORD_VERSION:
        raise RecordError("unsupported record version")
    if len(data) > CAPS.get(got, 0):
        raise RecordError("oversize record")
    try:
        rec = P.from_plain(RECORDS[got], obj, got)
    except P.ProtocolError as e:
        raise RecordError(str(e)) from None
    if encode(rec) != data:
        raise RecordError("not canonical JSON")
    return rec


def record_hash(rec) -> str:
    return hashlib.sha256(encode(rec)).hexdigest()


def encode_clean(rec, is_blocked: Callable[[bytes], bool], *, start_salt: int = 0) -> tuple[bytes, object]:
    """Find the first encoding whose bytes and quoted SHA-256 hex digest pass `is_blocked`.

    Try each salt from `start_salt` through 4095.
    """
    if "salt" not in {f.name for f in fields(rec)}:
        raise RecordError("record has no salt field")
    for salt in range(start_salt, 4096):
        cand = replace(rec, salt=salt)
        data = encode(cand)
        quoted = json.dumps(hashlib.sha256(data).hexdigest()).encode("ascii")
        if not is_blocked(data) and not is_blocked(quoted):
            return data, cand
    raise RecordError("no clean salt")


# ---------------------------------------------------------------- the nine record types (design section 4.2)

_F = P.field_of
_HASH = P.ARTIFACT_HASH
_BACKEND = P.enum_kind("mlx", "torch-cuda", "torch-cpu", "fake")
_DTYPE = P.enum_kind("fp16", "fp32", "bf16")
_TARGET = P.enum_kind("q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj")
_EVAL_SET = P.enum_kind("probe", "canary", "regress", "heldout")
_MILLI = P.int_kind(0, 1_000_000)
_RANK = P.int_kind(1, 64)
_SLOTS = P.int_kind(1, 8)


LAYOUT_MAX_BYTES = 65_536


def layout_names(layer_from: int, layer_to: int, targets: list[str] | tuple[str, ...]) -> list[str]:
    """Validate a layout request and return its exact ASCII-ordered names."""
    SMALL.check(layer_from, "layer_from")
    SMALL.check(layer_to, "layer_to")
    if layer_from > layer_to or type(targets) not in (list, tuple) or not 1 <= len(targets) <= 7:
        raise RecordError("invalid layout request")
    for target in targets:
        _TARGET.check(target, "target")
    if list(targets) != sorted(set(targets)):
        raise RecordError("layout targets must be distinct and sorted")
    return sorted(f"l{layer}.{module}" for layer in range(layer_from, layer_to + 1) for module in targets)


def validate_layout(obj, layer_from: int, layer_to: int, targets: list[str] | tuple[str, ...]) -> list:
    """Check all names, order, and matrix dimensions against the layout request."""
    names = layout_names(layer_from, layer_to, targets)
    if type(obj) is not list or len(obj) != len(names):
        raise RecordError("incorrect layout entry count")
    for name, row in zip(names, obj):
        if type(row) is not list or len(row) != 3 or type(row[0]) is not str or row[0] != name:
            raise RecordError("incorrect layout name or entry")
        for dim in row[1:]:
            if type(dim) is not int or not 1 <= dim <= 2**31 - 1:
                raise RecordError("invalid layout dimension")
    return obj


def _fail(msg: str):
    raise P.ProtocolError(msg)


@register
@dataclass(frozen=True, kw_only=True)
class JobManifest(P.Message):
    KIND: ClassVar[str] = "dacp/job"
    job_id: str = _F(P.UUID)
    coordinator_id: str = _F(P.WORKER_ID)
    created_ms: int = _F(CREATED_MS)
    seed: str = _F(P.NONCE)
    base_model: str = _F(_HASH)
    train_set: str = _F(_HASH)
    eval_sets: str = _F(_HASH)
    heldout_list: str = _F(_HASH)
    a_file: str = _F(_HASH)
    genesis_state: str = _F(_HASH)
    rank: int = _F(_RANK)
    scale_milli: int = _F(_MILLI)
    targets: tuple = _F(P.list_kind(_TARGET, 7))
    layer_from: int = _F(SMALL)
    layer_to: int = _F(SMALL)
    n_tensors: int = _F(SMALL)
    n_params: int = _F(COUNT)
    compute_dtype: str = _F(_DTYPE)
    label_ids: tuple = _F(P.list_kind(COUNT, 64))
    inner_opt: str = _F(P.enum_kind("adamw"))
    lr_e9: int = _F(E6)
    wd_e9: int = _F(E6)
    beta1_e6: int = _F(E6)
    beta2_e6: int = _F(E6)
    eps_e12: int = _F(E6)
    warmup_steps: int = _F(SMALL)
    batch: int = _F(SMALL)
    seq_cap: int = _F(SMALL)
    steps_h: int = _F(SMALL)
    min_steps: int = _F(SMALL)
    outer_opt: str = _F(P.enum_kind("nesterov", "sgd"))
    outer_lr_milli: int = _F(_MILLI)
    outer_mu_milli: int = _F(_MILLI)
    slots: int = _F(_SLOTS)
    rounds_max: int = _F(SMALL)
    round_deadline_ms: int = _F(COUNT)
    min_accept: int = _F(SMALL)
    aggregator: str = _F(P.enum_kind("mean", "median"))
    clip_milli: int = _F(_MILLI)
    value_cap_e6: int = _F(E6)
    norm_cap_e6: int = _F(E6)
    probe_tol_e6: int = _F(E6)
    canary_tol_e6: int = _F(E6)
    regress_tol_e6: int = _F(E6)
    round_tol_e6: int = _F(E6)
    drift_cap_e6: int = _F(E6)
    spot_num: int = _F(SMALL)
    spot_den: int = _F(SMALL)
    spot_rel_l2_e6: int = _F(E6)
    enforce: bool = _F(P.BOOL)
    eval_every: int = _F(SMALL)
    salt: int = _F(SALT)

    def _extra_checks(self) -> None:
        if self.layer_from > self.layer_to:
            _fail("JobManifest: layer_from after layer_to")
        if self.min_steps > self.steps_h:
            _fail("JobManifest: min_steps above steps_h")
        if not 1 <= self.min_accept <= self.slots:
            _fail("JobManifest: min_accept outside 1..slots")
        if self.spot_den < 1 or self.spot_num > self.spot_den:
            _fail("JobManifest: bad spot-check ratio")
        if len(self.label_ids) < 2 or len(set(self.label_ids)) != len(self.label_ids):
            _fail("JobManifest: label_ids need 2 or more distinct ids")
        if not self.targets or list(self.targets) != sorted(set(self.targets)):
            _fail("JobManifest: targets must be non-empty, distinct and sorted")
        if self.steps_h < 1 or self.batch < 1 or self.rounds_max < 1:
            _fail("JobManifest: steps_h, batch and rounds_max must be at least 1")
        if not 1000 <= self.round_deadline_ms <= 86_400_000:
            _fail("JobManifest: round_deadline_ms outside 1000..86400000")


@register
@dataclass(frozen=True, kw_only=True)
class RoundSpec(P.Message):
    KIND: ClassVar[str] = "dacp/round"
    job: str = _F(_HASH)
    base_checkpoint: str = _F(_HASH)
    state: str = _F(_HASH)
    shard: str = _F(_HASH)
    round: int = _F(SMALL)
    slot: int = _F(SMALL)
    attempt: int = _F(SMALL)
    steps_h: int = _F(SMALL)
    shard_examples: int = _F(COUNT)
    salt: int = _F(SALT)


@register
@dataclass(frozen=True, kw_only=True)
class TrainReceipt(P.Message):
    KIND: ClassVar[str] = "dacp/receipt"
    job: str = _F(_HASH)
    round_spec: str = _F(_HASH)
    state: str = _F(_HASH)
    delta: str = _F(_HASH)
    round: int = _F(SMALL)
    slot: int = _F(SMALL)
    steps_done: int = _F(COUNT)
    examples: int = _F(COUNT)
    tok_count: int = _F(COUNT)
    loss_first_e6: int = _F(E6)
    loss_last_e6: int = _F(E6)
    wall_ms: int = _F(COUNT)
    peak_mem_mb: int = _F(COUNT)
    backend: str = _F(_BACKEND)
    compute_dtype: str = _F(_DTYPE)
    trainer_version: str = _F(P.VERSION)
    yielded: bool = _F(P.BOOL)


@register
@dataclass(frozen=True, kw_only=True)
class PreflightReport(P.Message):
    KIND: ClassVar[str] = "dacp/preflight"
    base_model: str = _F(_HASH)
    backend: str = _F(_BACKEND)
    compute_dtype: str = _F(_DTYPE)
    device_ok: bool = _F(P.BOOL)
    mem_total_mb: int = _F(COUNT)
    mem_free_mb: int = _F(COUNT)
    model_load_ms: int = _F(COUNT)
    steps_per_ks: int = _F(COUNT)
    tok_per_s: int = _F(COUNT)
    peak_mem_mb: int = _F(COUNT)
    vocab_probe: str = _F(P.SHA256)


@register
@dataclass(frozen=True, kw_only=True)
class EvalRequest(P.Message):
    KIND: ClassVar[str] = "dacp/eval"
    job: str = _F(_HASH)
    n_candidates: int = _F(P.int_kind(1, 9))        # design 4.2: the head plus at most eight slots
    sets: tuple = _F(P.list_kind(_EVAL_SET, 4))
    salt: int = _F(SALT)


HELDOUT_MAX = 4096          # design 4.2: `heldout_pass` is a list of at most 4096 flags, one per held-out item


@dataclass(frozen=True, kw_only=True)
class CandidateScore(P.Message):
    """Nested in `EvalReport`; not a record of its own."""
    index: int = _F(SMALL)
    probe_loss_e6: int = _F(E6)
    probe_correct: int = _F(COUNT)
    probe_n: int = _F(COUNT)
    canary_loss_e6: int = _F(E6)
    regress_loss_e6: int = _F(E6)
    heldout_correct: int = _F(COUNT)
    heldout_n: int = _F(COUNT)
    heldout_pass: tuple = _F(P.list_kind(P.BOOL, HELDOUT_MAX))


@register
@dataclass(frozen=True, kw_only=True)
class EvalReport(P.Message):
    KIND: ClassVar[str] = "dacp/eval-report"
    job: str = _F(_HASH)
    request: str = _F(_HASH)
    backend: str = _F(_BACKEND)
    scores: tuple = _F(P.list_kind(CandidateScore, 9))

    def _extra_checks(self) -> None:
        for i, s in enumerate(self.scores):
            if s.index != i:
                _fail("EvalReport: score index out of order")
            if len(s.heldout_pass) != s.heldout_n:
                _fail("EvalReport: heldout_pass length differs from heldout_n")


@register
@dataclass(frozen=True, kw_only=True)
class CheckpointManifest(P.Message):
    KIND: ClassVar[str] = "dacp/checkpoint"
    job: str = _F(_HASH)
    state: str = _F(_HASH)
    momentum: str = _F(_HASH)
    predecessor: str = _F(_HASH, optional=True)
    bundle: str = _F(_HASH, optional=True)
    eval_report: str = _F(_HASH, optional=True)
    round: int = _F(SMALL)
    lineage: int = _F(SMALL)
    steps_total: int = _F(COUNT)
    wire_bytes_total: int = _F(COUNT)
    probe_loss_e6: int = _F(E6)
    momentum_reset: bool = _F(P.BOOL)
    accepted_slots: tuple = _F(P.list_kind(SMALL, 8))
    rejected_slots: tuple = _F(P.list_kind(SMALL, 8))
    heldout_correct: int = _F(COUNT, optional=True)
    heldout_n: int = _F(COUNT, optional=True)
    coordinator_id: str = _F(P.WORKER_ID)
    salt: int = _F(SALT)

    def _extra_checks(self) -> None:
        if (self.round == 0) != (self.predecessor is None):
            _fail("CheckpointManifest: round 0 and no predecessor go together")
        if self.round == 0:
            if self.bundle is not None or self.accepted_slots or self.rejected_slots or self.momentum_reset:
                _fail("CheckpointManifest: genesis has no bundle, slots or momentum reset")
        else:
            if self.bundle is None or self.eval_report is None:
                _fail("CheckpointManifest: a later round needs bundle and eval_report")
            acc = list(self.accepted_slots)
            if not acc or acc != sorted(set(acc)) or set(acc) & set(self.rejected_slots):
                _fail("CheckpointManifest: accepted_slots must be non-empty, sorted, distinct, not rejected")
        if (self.heldout_correct is None) != (self.heldout_n is None):
            _fail("CheckpointManifest: heldout_correct and heldout_n go together")
        if self.heldout_n is not None and self.heldout_correct > self.heldout_n:
            _fail("CheckpointManifest: heldout_correct above heldout_n")


@register
@dataclass(frozen=True, kw_only=True)
class HeadAnnouncement(P.Message):
    KIND: ClassVar[str] = "dacp/head"
    job: str = _F(_HASH)
    checkpoint: str = _F(_HASH)
    round: int = _F(SMALL)
    seq: int = _F(SMALL)
    coordinator_id: str = _F(P.WORKER_ID)
    salt: int = _F(SALT)


@register
@dataclass(frozen=True, kw_only=True)
class Handover(P.Message):
    KIND: ClassVar[str] = "dacp/handover"
    job: str = _F(_HASH)
    from_checkpoint: str = _F(_HASH)
    adopted_checkpoint: str = _F(_HASH)
    own_eval_report: str = _F(_HASH)
    verified_rounds: int = _F(SMALL)
    lineage: int = _F(SMALL)
    recomputed_ok: bool = _F(P.BOOL)
    from_coordinator: str = _F(P.WORKER_ID)
    to_coordinator: str = _F(P.WORKER_ID)
    salt: int = _F(SALT)


CAPS.update({"dacp/job": 16384, "dacp/round": 4096, "dacp/receipt": 4096, "dacp/preflight": 4096,
             "dacp/eval": 4096, "dacp/eval-report": 65536, "dacp/checkpoint": 16384, "dacp/head": 4096,
             "dacp/handover": 4096})


def artifact_refs(rec) -> tuple[str, ...]:
    """Every artifact hash a record names, in field order."""
    return P.artifact_hashes(rec)


def _h(name: str) -> str:
    return hashlib.sha256(name.encode("ascii")).hexdigest()


def example_job(**overrides) -> JobManifest:
    """A valid manifest for tests; each hash is the SHA-256 hex of its field name."""
    base = dict(
        job_id="123e4567-e89b-42d3-a456-426614174000", coordinator_id="coord-a", created_ms=0,
        seed="0" * 62 + "01", base_model=_h("base_model"), train_set=_h("train_set"),
        eval_sets=_h("eval_sets"), heldout_list=_h("heldout_list"), a_file=_h("a_file"),
        genesis_state=_h("genesis_state"), rank=8, scale_milli=2000, targets=("q_proj", "v_proj"),
        layer_from=0, layer_to=1, n_tensors=4, n_params=64, compute_dtype="fp32", label_ids=(1, 2),
        inner_opt="adamw", lr_e9=200_000, wd_e9=0, beta1_e6=900_000, beta2_e6=999_000, eps_e12=10_000,
        warmup_steps=0, batch=4, seq_cap=64, steps_h=10, min_steps=5, outer_opt="nesterov",
        outer_lr_milli=700, outer_mu_milli=900, slots=4, rounds_max=30, round_deadline_ms=600_000,
        min_accept=1, aggregator="mean", clip_milli=2000, value_cap_e6=10_000_000, norm_cap_e6=100_000_000,
        probe_tol_e6=1000, canary_tol_e6=50_000, regress_tol_e6=2_000_000, round_tol_e6=1000,
        drift_cap_e6=1_000_000_000, spot_num=1, spot_den=4, spot_rel_l2_e6=100_000, enforce=True,
        eval_every=5, salt=0)
    base.update(overrides)
    return JobManifest(**base)
