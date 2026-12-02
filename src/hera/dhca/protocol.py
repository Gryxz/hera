"""DHCA wire messages, strict codec, slice framing and control-message labels (DHCA v2 sections 4 and 5).

Every message is a frozen dataclass whose fields hold only integers, booleans, closed enums, SHA-256
hex, UUIDs, coordinator-config worker ids, `secrets.token_hex(32)` nonces and dotted version numbers
(probe replies only). No field can carry a string from a repository, a model or a worker. A job's
command, environment and check list travel as a job spec *artifact* (by `blob/put`); the `offer`
names only its hash.

Wire form of a message: canonical JSON (sorted keys, no spaces, ASCII), with two reserved keys,
`kind` (closed enum) and `v` (protocol version). `decode` accepts only that exact form: unknown or
missing fields, wrong types, floats, NaN, duplicate keys, a non-canonical spelling of a valid message
and anything over the size cap are refused with `ProtocolError`.

Frame (one HTTP body): header bytes, one LF, then the body bytes. The header is the canonical
JSON above, which never contains a raw LF; the body is empty except for `blob/put` requests and
`blob/get` replies, whose header declares its `length`. `frame`/`unframe` and `envelope` are pure.

`scan_copy` is what the gateway scans in place of a control header sent to a worker: the same
header with every field typed as a hash, UUID or nonce replaced by a fixed placeholder (unit W4.G;
random hex can hold a digit run the card scanner would refuse). The real header is sent.

`label_control` labels segment 1 (the header) of an outbound request as public under its own id,
`dhca-control:<sha256>`. It takes no caller id, so it can never write an `artifact:*` row. (The spec
places it in `privacy/labels.py`; this unit may not touch that file, so it lives here, beside the
codec it depends on.)

Pure module: no clock, no randomness, no network; callers pass nonces and times in."""
from __future__ import annotations

import json
import re
from collections.abc import Set
from dataclasses import dataclass, field, fields
from typing import Any, ClassVar

from ..privacy import control_scan as _cs
from ..privacy.labels import LabelStore, content_hash
from ..types import Label, RepoClass

PROTOCOL_VERSION = 1
SLICE_BYTES = 1_048_576                 # section 5: 1 MiB slices; last may be shorter
REPLY_CAP_BYTES = 64 * 1024             # section 5: the codec caps every header / non-blob reply
MAX_OUTPUTS = 256                       # result descriptor entries
MAX_LIST = 32                           # probe lists (backends, gpus, runtimes)
CONTROL_ID_PREFIX = _cs.CONTROL_ID_PREFIX    # owned by privacy/control_scan.py (the gateway's side)
CONTROL_ORIGIN = _cs.CONTROL_ORIGIN
_I64 = 2 ** 63 - 1


class ProtocolError(ValueError):
    """A message, frame or label request that the strict codec refuses."""


class HashNotAllowed(ProtocolError):
    """An artifact-hash field names a hash outside `allowed_hashes` (section 5 rule 2)."""


# ---------------------------------------------------------------- field kinds

@dataclass(frozen=True)
class _Kind:
    name: str
    pattern: re.Pattern | None = None   # strings only
    lo: int | None = None               # integers only
    hi: int | None = None
    values: frozenset[str] = frozenset()  # enums only
    item: Any = None                    # tuples: a _Kind or a message dataclass
    max_len: int = 0

    def check(self, v: Any, where: str) -> None:
        n = self.name
        if n == "int":
            if type(v) is not int:
                raise ProtocolError(f"{where}: expected integer")
            if not (self.lo <= v <= self.hi):
                raise ProtocolError(f"{where}: integer out of range")
        elif n == "bool":
            if type(v) is not bool:
                raise ProtocolError(f"{where}: expected boolean")
        elif n == "enum":
            if type(v) is not str or v not in self.values:
                raise ProtocolError(f"{where}: not one of the allowed values")
        elif n == "tuple":
            if type(v) is not tuple:
                raise ProtocolError(f"{where}: expected list")
            if len(v) > self.max_len:
                raise ProtocolError(f"{where}: list too long")
            for i, x in enumerate(v):
                if isinstance(self.item, _Kind):
                    self.item.check(x, f"{where}[{i}]")
                elif type(x) is not self.item:
                    raise ProtocolError(f"{where}[{i}]: expected {self.item.__name__}")
        else:                           # pattern-checked string kinds
            if type(v) is not str or self.pattern.fullmatch(v) is None:
                raise ProtocolError(f"{where}: malformed {n}")


def _int(lo: int = 0, hi: int = _I64) -> _Kind:
    return _Kind("int", lo=lo, hi=hi)


def _enum(*values: str) -> _Kind:
    return _Kind("enum", values=frozenset(values))


def _list(item: Any, max_len: int = MAX_LIST) -> _Kind:
    return _Kind("tuple", item=item, max_len=max_len)


_HEX64 = re.compile(r"[0-9a-f]{64}", re.ASCII)
ARTIFACT_HASH = _Kind("artifact_hash", _HEX64)   # checked against allowed_hashes by label_control
SHA256 = _Kind("sha256", _HEX64)                 # a hash that names no artifact (probe, slice bytes)
NONCE = _Kind("nonce", _HEX64)                   # secrets.token_hex(32)
UUID = _Kind("uuid", re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.ASCII))
# An offer's task id: UUID-shaped, but it may be the user's own task id carried verbatim
# (`dispatch.wire_task_id`), so it is deliberately NOT in SCAN_PLACEHOLDERS and is always scanned.
TASK_ID = _Kind("task_id", UUID.pattern)
WORKER_ID = _Kind("worker_id", re.compile(r"[a-z0-9-]{1,32}", re.ASCII))
VERSION = _Kind("version", re.compile(r"b?[0-9]{1,9}(?:\.[0-9]{1,9}){0,3}", re.ASCII))
INT = _int()
BOOL = _Kind("bool")

# W4.G: the field types whose values are random or content-derived identifiers (a SHA-256 content
# hash, a `token_hex(32)` nonce, a UUID) and so can never be personal data, each with the fixed
# placeholder that stands for it in the copy of a control header the gateway scans (`scan_copy`,
# owned by privacy/control_scan.py; `_check_scan_table` below keeps its field table equal to this
# codec's declarations). Keyed on the declared type of a field, never on what its bytes look like.
SCAN_PLACEHOLDERS: tuple[tuple[_Kind, str], ...] = tuple(
    (k, _cs.PLACEHOLDERS[k.name][0]) for k in (ARTIFACT_HASH, SHA256, NONCE, UUID))


def _f(kind: _Kind, default: Any = None, *, optional: bool = False):
    meta = {"kind": kind, "optional": optional}
    if optional:
        return field(default=None, metadata=meta)
    if default is not None:
        return field(default=default, metadata=meta)
    return field(metadata=meta)


class _Message:
    """Base of every wire dataclass: fields are validated on construction, so `encode` never
    produces a message `decode` would refuse."""
    KIND: ClassVar[str] = ""
    REQUEST: ClassVar[bool] = False
    HAS_BODY: ClassVar[bool] = False

    def __post_init__(self) -> None:
        for f in fields(self):
            v = getattr(self, f.name)
            if v is None and f.metadata["optional"]:
                continue
            f.metadata["kind"].check(v, f"{type(self).__name__}.{f.name}")
        self._extra_checks()

    def _extra_checks(self) -> None:
        pass


# ---------------------------------------------------------------- nested records (probe reply, result)

@dataclass(frozen=True)
class GpuInfo(_Message):
    vendor: str = _f(_enum("nvidia", "amd", "apple", "intel", "other"))
    vram_bytes: int = _f(INT)
    unified_memory: bool = _f(BOOL)


@dataclass(frozen=True)
class RuntimeInfo(_Message):
    name: str = _f(_enum("mlx", "llama.cpp", "vllm", "ollama"))
    version: str = _f(VERSION)


@dataclass(frozen=True)
class OutputEntry(_Message):
    hash: str = _f(ARTIFACT_HASH)
    size: int = _f(INT)


# ---------------------------------------------------------------- messages

@dataclass(frozen=True)
class ProbeRequest(_Message):
    KIND: ClassVar[str] = "probe"
    REQUEST: ClassVar[bool] = True
    worker_id: str = _f(WORKER_ID)


@dataclass(frozen=True)
class ProbeReply(_Message):
    """Capability record (section 3). A claim: it affects scheduling only. Trust fields
    (`endpoint_url`, `cert_fingerprint`, `allowed_labels`, `enabled`) are never on the wire."""
    KIND: ClassVar[str] = "probe/reply"
    worker_id: str = _f(WORKER_ID)
    schema_version: int = _f(INT)
    protocol_version: int = _f(INT)
    worker_program_version: str = _f(VERSION)
    probe_time_ms: int = _f(INT)             # worker wall clock, audit only
    probe_hash: str = _f(SHA256)
    os: str = _f(_enum("linux", "darwin"))
    arch: str = _f(_enum("x86_64", "arm64"))
    sandbox_mechanism: str = _f(_enum("bwrap", "sandbox-exec", "none"))
    sandbox_ok: bool = _f(BOOL)
    cpu_cores: int = _f(_int(1, 4096))
    total_ram_bytes: int = _f(INT)
    free_ram_bytes_at_probe: int = _f(INT)
    backends: tuple = _f(_list(_enum("metal", "cuda", "rocm", "vulkan", "cpu"), 5))
    gpus: tuple = _f(_list(GpuInfo))
    runtimes: tuple = _f(_list(RuntimeInfo))
    mode: str = _f(_enum("jobs", "serve", "mirror"))
    max_concurrent: int = _f(_int(1, 64), optional=True)
    disk_free_bytes: int = _f(INT, optional=True)
    power_class: str = _f(_enum("laptop", "desktop"), optional=True)


@dataclass(frozen=True)
class OfferRequest(_Message):
    KIND: ClassVar[str] = "offer"
    REQUEST: ClassVar[bool] = True
    job_id: str = _f(UUID)
    task_id: str = _f(TASK_ID)          # not placeholdered: may be user text (see TASK_ID)
    worker_id: str = _f(WORKER_ID)
    epoch: int = _f(_int(1))
    lease_nonce: str = _f(NONCE)
    attempt_no: int = _f(_int(1, 1000))
    ttl_ms: int = _f(_int(1, 24 * 3600 * 1000))
    job_spec_hash: str = _f(ARTIFACT_HASH)


@dataclass(frozen=True)
class OfferReply(_Message):
    KIND: ClassVar[str] = "offer/reply"
    job_id: str = _f(UUID)
    epoch: int = _f(_int(1))
    status: str = _f(_enum("accepted", "busy", "refused"))
    reason: str = _f(_enum("none", "stale_epoch", "wrong_mode", "sandbox_unavailable",
                           "unsupported", "shutting_down"))

    def _extra_checks(self) -> None:
        if (self.status == "refused") != (self.reason != "none"):
            raise ProtocolError("OfferReply: a reason goes with status refused, and only with it")


@dataclass(frozen=True)
class PollRequest(_Message):
    KIND: ClassVar[str] = "poll"
    REQUEST: ClassVar[bool] = True
    job_id: str = _f(UUID)
    epoch: int = _f(_int(1))
    lease_nonce: str = _f(NONCE)


@dataclass(frozen=True)
class PollReply(_Message):
    KIND: ClassVar[str] = "poll/reply"
    job_id: str = _f(UUID)
    epoch: int = _f(_int(0))            # 0 when the worker knows no epoch for the job
    status: str = _f(_enum("running", "done", "failed", "fenced", "unknown_job"))
    reason: str = _f(_enum("none", "exit_nonzero", "timeout", "resource_limit", "sandbox_error",
                           "input_missing", "hash_mismatch", "internal"))

    def _extra_checks(self) -> None:
        if (self.status == "failed") != (self.reason != "none"):
            raise ProtocolError("PollReply: a reason goes with status failed, and only with it")


@dataclass(frozen=True)
class ResultRequest(_Message):
    KIND: ClassVar[str] = "result"
    REQUEST: ClassVar[bool] = True
    job_id: str = _f(UUID)
    epoch: int = _f(_int(1))
    lease_nonce: str = _f(NONCE)


@dataclass(frozen=True)
class ResultReply(_Message):
    """Result descriptor: hashes and sizes only; the coordinator pulls each output by `blob/get`."""
    KIND: ClassVar[str] = "result/reply"
    job_id: str = _f(UUID)
    epoch: int = _f(_int(0))
    status: str = _f(_enum("ok", "not_done", "fenced", "unknown_job"))
    exit_code: int = _f(_int(-(2 ** 31), 2 ** 31 - 1))
    output_manifest_hash: str = _f(ARTIFACT_HASH, optional=True)
    outputs: tuple = _f(_list(OutputEntry, MAX_OUTPUTS), ())

    def _extra_checks(self) -> None:
        if self.status != "ok" and (self.outputs or self.output_manifest_hash is not None):
            raise ProtocolError("ResultReply: outputs only with status ok")
        if self.status == "ok" and self.output_manifest_hash is None:
            raise ProtocolError("ResultReply: status ok needs output_manifest_hash")


@dataclass(frozen=True)
class ReleaseRequest(_Message):
    KIND: ClassVar[str] = "release"
    REQUEST: ClassVar[bool] = True
    job_id: str = _f(UUID)
    epoch: int = _f(_int(1))
    lease_nonce: str = _f(NONCE)
    reason: str = _f(_enum("accepted", "expired", "failed", "budget", "superseded"))


@dataclass(frozen=True)
class ReleaseReply(_Message):
    KIND: ClassVar[str] = "release/reply"
    job_id: str = _f(UUID)
    epoch: int = _f(_int(0))
    released: bool = _f(BOOL)


@dataclass(frozen=True)
class BlobHasRequest(_Message):
    KIND: ClassVar[str] = "blob/has"
    REQUEST: ClassVar[bool] = True
    hash: str = _f(ARTIFACT_HASH)


@dataclass(frozen=True)
class BlobHasReply(_Message):
    KIND: ClassVar[str] = "blob/has/reply"
    hash: str = _f(ARTIFACT_HASH)
    present: bool = _f(BOOL)
    size: int = _f(INT)                 # object size when present, else 0
    committed: int = _f(INT)            # committed `.part` size when absent (resume point), else 0

    def _extra_checks(self) -> None:
        if self.present and self.committed:
            raise ProtocolError("BlobHasReply: a present object has no partial upload")
        if not self.present and self.size:
            raise ProtocolError("BlobHasReply: an absent object has no size")
        if self.committed % SLICE_BYTES:
            raise ProtocolError("BlobHasReply: committed size is whole slices")


def _slice_bounds(self) -> None:
    if self.offset % SLICE_BYTES:
        raise ProtocolError(f"{type(self).__name__}: offset is not a multiple of {SLICE_BYTES}")


@dataclass(frozen=True)
class BlobPutRequest(_Message):
    """Header of one upload slice; the slice bytes are the frame body (segment 2)."""
    KIND: ClassVar[str] = "blob/put"
    REQUEST: ClassVar[bool] = True
    HAS_BODY: ClassVar[bool] = True
    hash: str = _f(ARTIFACT_HASH)
    offset: int = _f(INT)
    length: int = _f(_int(1, SLICE_BYTES))
    slice_sha256: str = _f(SHA256)

    _extra_checks = _slice_bounds


@dataclass(frozen=True)
class BlobPutReply(_Message):
    KIND: ClassVar[str] = "blob/put/reply"
    hash: str = _f(ARTIFACT_HASH)
    status: str = _f(_enum("ok", "bad_offset", "bad_slice", "refused"))
    committed: int = _f(INT)            # committed `.part` size after this request


@dataclass(frozen=True)
class BlobGetRequest(_Message):
    KIND: ClassVar[str] = "blob/get"
    REQUEST: ClassVar[bool] = True
    hash: str = _f(ARTIFACT_HASH)
    offset: int = _f(INT)
    length: int = _f(_int(1, SLICE_BYTES))

    _extra_checks = _slice_bounds


@dataclass(frozen=True)
class BlobGetReply(_Message):
    """Header of one download slice; the bytes are the frame body. `length` 0 with status
    other than ok."""
    KIND: ClassVar[str] = "blob/get/reply"
    HAS_BODY: ClassVar[bool] = True
    hash: str = _f(ARTIFACT_HASH)
    offset: int = _f(INT)
    length: int = _f(_int(0, SLICE_BYTES))
    status: str = _f(_enum("ok", "absent", "bad_offset"))
    slice_sha256: str = _f(SHA256, optional=True)

    def _extra_checks(self) -> None:
        _slice_bounds(self)
        if (self.status == "ok") != (self.length > 0) or (self.status == "ok") != (self.slice_sha256 is not None):
            raise ProtocolError("BlobGetReply: length and slice_sha256 only with status ok")


MESSAGES: dict[str, type[_Message]] = {c.KIND: c for c in (
    ProbeRequest, ProbeReply, OfferRequest, OfferReply, PollRequest, PollReply, ResultRequest,
    ResultReply, ReleaseRequest, ReleaseReply, BlobHasRequest, BlobHasReply, BlobPutRequest,
    BlobPutReply, BlobGetRequest, BlobGetReply)}
REQUEST_KINDS = frozenset(k for k, c in MESSAGES.items() if c.REQUEST)


# ---------------------------------------------------------------- codec

def _to_plain(msg: _Message) -> dict:
    out: dict = {}
    for f in fields(msg):
        v = getattr(msg, f.name)
        if v is None and f.metadata["optional"]:
            continue
        if isinstance(v, tuple):
            v = [_to_plain(x) if isinstance(x, _Message) else x for x in v]
        out[f.name] = v
    return out


def _canonical(obj: dict) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                      allow_nan=False).encode("ascii")


def encode(msg: _Message) -> bytes:
    """Canonical JSON of a top-level message (sorted keys, no spaces, ASCII)."""
    if not isinstance(msg, _Message) or type(msg).KIND not in MESSAGES:
        raise ProtocolError("not a DHCA message")
    data = _canonical({"kind": msg.KIND, "v": PROTOCOL_VERSION, **_to_plain(msg)})
    if len(data) > REPLY_CAP_BYTES:
        raise ProtocolError("oversize message")
    return data


def _from_plain(cls: type[_Message], obj: Any, where: str) -> _Message:
    if type(obj) is not dict:
        raise ProtocolError(f"{where}: expected object")
    names = {f.name: f for f in fields(cls)}
    unknown = set(obj) - set(names)
    if unknown:
        raise ProtocolError(f"{where}: unknown field")
    kw = {}
    for name, f in names.items():
        if name not in obj:
            if f.metadata["optional"]:
                continue
            raise ProtocolError(f"{where}: missing field {name}")
        v = obj[name]
        if v is None:
            raise ProtocolError(f"{where}.{name}: null")
        kind: _Kind = f.metadata["kind"]
        if kind.name == "tuple":
            if type(v) is not list:
                raise ProtocolError(f"{where}.{name}: expected list")
            if len(v) > kind.max_len:
                raise ProtocolError(f"{where}.{name}: list too long")
            if isinstance(kind.item, type):
                v = tuple(_from_plain(kind.item, x, f"{where}.{name}") for x in v)
            else:
                v = tuple(v)
        kw[name] = v
    try:
        return cls(**kw)
    except ProtocolError:
        raise
    except Exception:
        raise ProtocolError(f"{where}: invalid") from None


def _no_dupes(pairs: list) -> dict:
    out: dict = {}
    for k, v in pairs:
        if k in out:
            raise ProtocolError("duplicate key")
        out[k] = v
    return out


def _refuse(_value: str):
    raise ProtocolError("non-integer number")


def decode(data: bytes, *, max_bytes: int = REPLY_CAP_BYTES) -> _Message:
    """Strictly decode one canonical message; anything else raises `ProtocolError`."""
    if type(data) is not bytes:
        raise ProtocolError("expected bytes")
    if len(data) > min(max_bytes, REPLY_CAP_BYTES):
        raise ProtocolError("oversize message")
    try:
        text = data.decode("ascii")
        obj = json.loads(text, object_pairs_hook=_no_dupes, parse_float=_refuse, parse_constant=_refuse)
    except ProtocolError:
        raise
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise ProtocolError("not canonical JSON") from None
    if type(obj) is not dict:
        raise ProtocolError("expected object")
    kind, version = obj.pop("kind", None), obj.pop("v", None)
    if type(kind) is not str or kind not in MESSAGES:
        raise ProtocolError("unknown message kind")
    if type(version) is not int or version != PROTOCOL_VERSION:
        raise ProtocolError("unsupported protocol version")
    msg = _from_plain(MESSAGES[kind], obj, kind)
    if encode(msg) != data:
        raise ProtocolError("not canonical JSON")
    return msg


def artifact_hashes(msg: _Message) -> tuple[str, ...]:
    """Every value of a field typed ARTIFACT_HASH, nested records included, in field order."""
    out: list[str] = []
    for f in fields(msg):
        v = getattr(msg, f.name)
        kind: _Kind = f.metadata["kind"]
        if v is None:
            continue
        if kind is ARTIFACT_HASH:
            out.append(v)
        elif kind.name == "tuple":
            for x in v:
                if isinstance(x, _Message):
                    out.extend(artifact_hashes(x))
                elif kind.item is ARTIFACT_HASH:
                    out.append(x)
    return tuple(out)


# ---------------------------------------------------------------- scanning copy (W4.G)

scan_copy = _cs.scan_copy        # the gateway's own function; re-exported for callers and tests


def _check_scan_table() -> None:
    """privacy/control_scan.py's field table must be exactly this codec's request fields and types,
    and its patterns this codec's patterns; checked at import, so the two can never drift."""
    want = {k: {f.name: f.metadata["kind"].name for f in fields(MESSAGES[k])} for k in REQUEST_KINDS}
    if want != _cs.REQUEST_FIELDS:
        raise RuntimeError("privacy/control_scan.py REQUEST_FIELDS differs from the DHCA codec")
    for kind, _ in SCAN_PLACEHOLDERS:
        if _cs.PLACEHOLDERS[kind.name][1].pattern != kind.pattern.pattern:
            raise RuntimeError("privacy/control_scan.py PLACEHOLDERS differs from the DHCA codec")


_check_scan_table()


# ---------------------------------------------------------------- framing (pure)

def frame(header: bytes, body: bytes = b"") -> bytes:
    """One wire body: `header` (a strictly decodable message), LF, `body`. Body only for messages
    that carry one, and then exactly the header's declared `length`."""
    msg = decode(header)
    _check_body(msg, body)
    return header + b"\n" + body


def unframe(data: bytes) -> tuple[_Message, bytes]:
    """Inverse of `frame`: the decoded header and the body bytes. Header capped at 64 KiB and
    body at one slice, so a frame is never larger than 64 KiB + 1 + 1 MiB."""
    if type(data) is not bytes:
        raise ProtocolError("expected bytes")
    if len(data) > REPLY_CAP_BYTES + 1 + SLICE_BYTES:
        raise ProtocolError("oversize frame")
    cut = data.find(b"\n", 0, REPLY_CAP_BYTES + 1)
    if cut < 0:
        raise ProtocolError("oversize message" if len(data) > REPLY_CAP_BYTES else "missing frame separator")
    msg, body = decode(data[:cut]), data[cut + 1:]
    _check_body(msg, body)
    return msg, body


def _check_body(msg: _Message, body: bytes) -> None:
    if type(body) is not bytes:
        raise ProtocolError("body must be bytes")
    if not msg.HAS_BODY:
        if body:
            raise ProtocolError("unexpected body")
        return
    if len(body) != msg.length:
        raise ProtocolError("body length differs from header")
    if body and content_hash(body) != msg.slice_sha256:
        raise ProtocolError("body hash differs from header")


def envelope(segments) -> bytes:
    """`Gateway.send(envelope=…)`: frame segment 1 (header) and optional segment 2 (slice bytes).
    Takes any objects with a `data` attribute; pure."""
    segs = list(segments)
    if not 1 <= len(segs) <= 2:
        raise ProtocolError("a DHCA request has one or two segments")
    return frame(segs[0].data, segs[1].data if len(segs) == 2 else b"")


# ---------------------------------------------------------------- control-message label

def label_control(store: LabelStore, data: bytes, *, allowed_hashes: Set[str]) -> Label:
    """Label an outbound control header public under `dhca-control:<sha256(data)>`.

    Re-decodes `data` with the strict codec (refuses on failure or for a reply kind), then
    requires every artifact-hash field to be in `allowed_hashes`; any failure raises before a
    label is written. There is no id parameter: the id is computed here, so no call can write
    an `artifact:*` row."""
    if isinstance(allowed_hashes, (str, bytes)) or not isinstance(allowed_hashes, Set):
        raise TypeError("allowed_hashes must be a set of hashes")
    msg = decode(data)
    if msg.KIND not in REQUEST_KINDS:
        raise ProtocolError("only coordinator requests are labelled for sending")
    for h in artifact_hashes(msg):
        if h not in allowed_hashes:
            raise HashNotAllowed(f"{msg.KIND}: artifact hash not allowed for this worker")
    digest = content_hash(data)
    label = Label(CONTROL_ID_PREFIX + digest, RepoClass.PUBLIC, digest, (), (CONTROL_ORIGIN,))
    store.put(label)
    return label


# ---------------------------------------------------------------- public names for hera.dacp.records
# Aliases only (DACP milestone 1, T02): the record codec reuses these building blocks. No message, kind or
# function above changed.
Kind = _Kind
Message = _Message
field_of = _f
int_kind = _int
enum_kind = _enum
list_kind = _list
to_plain = _to_plain
from_plain = _from_plain
canonical = _canonical
no_dupes = _no_dupes
refuse_number = _refuse
