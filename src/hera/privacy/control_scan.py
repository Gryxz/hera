"""What the gateway's scanners read for a DHCA control header sent to a worker (units W4.G, W4.G2).

About 1 random SHA-256 hex value in 550 holds a digit run that the card or tracking rule reads as
personal data, so a worker protocol header naming a content hash, a nonce or a UUID would be refused
at random. For such a header the gateway scans `scan_copy(header)`: the same canonical JSON with
every field whose declared type is a 64-hex hash, a nonce or a UUID replaced by a fixed placeholder,
after the value is checked against its type. The real header is what is sent.

The gateway owns this logic and these constants: no caller supplies a copy function. The field
table is the DHCA codec's own declaration (`dhca/protocol.py` imports the constants from here, and
`tests/test_w4g_scanner_typed_fields.py` pins the table to the codec's field types). Keyed on the
field's declared type, never on what the bytes look like. Everything is fail-closed: bytes that are
not canonical JSON of a known request kind, an unknown field, or a value that does not validate are
left exactly as they are, so they are scanned as-is.

Pure module: standard library only, no clock, no randomness, no network."""
from __future__ import annotations

import json
import re

CONTROL_ID_PREFIX = "dhca-control:"     # label id of a control header: prefix + sha256 of its bytes
CONTROL_ORIGIN = "hera-dhca-control"    # the only `derived_from` entry of a control header's label

_HEX64 = re.compile(r"[0-9a-f]{64}", re.ASCII)
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.ASCII)

# type name (the codec's `_Kind.name`) -> (fixed placeholder, the pattern a value must fully match)
PLACEHOLDERS: dict[str, tuple[str, re.Pattern]] = {
    "artifact_hash": ("typed-artifact-hash", _HEX64),
    "sha256": ("typed-sha256", _HEX64),
    "nonce": ("typed-nonce", _HEX64),
    "uuid": ("typed-uuid", _UUID),
}

# Every coordinator request kind and every one of its fields, with the field's type name. Only the
# names in PLACEHOLDERS are ever replaced. An offer's `task_id` is typed "task_id": UUID-shaped but
# possibly the user's own text, so it is always scanned.
REQUEST_FIELDS: dict[str, dict[str, str]] = {
    "probe": {"worker_id": "worker_id"},
    "offer": {"job_id": "uuid", "task_id": "task_id", "worker_id": "worker_id", "epoch": "int",
              "lease_nonce": "nonce", "attempt_no": "int", "ttl_ms": "int", "job_spec_hash": "artifact_hash"},
    "poll": {"job_id": "uuid", "epoch": "int", "lease_nonce": "nonce"},
    "result": {"job_id": "uuid", "epoch": "int", "lease_nonce": "nonce"},
    "release": {"job_id": "uuid", "epoch": "int", "lease_nonce": "nonce", "reason": "enum"},
    "blob/has": {"hash": "artifact_hash"},
    "blob/put": {"hash": "artifact_hash", "offset": "int", "length": "int", "slice_sha256": "sha256"},
    "blob/get": {"hash": "artifact_hash", "offset": "int", "length": "int"},
}


def _canonical(obj: dict) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                      allow_nan=False).encode("ascii")


class _NotCanonical(ValueError):
    pass


def _no_dupes(pairs: list) -> dict:
    out: dict = {}
    for k, v in pairs:
        if k in out:
            raise _NotCanonical("duplicate key")
        out[k] = v
    return out


def _refuse(_value: str):
    raise _NotCanonical("non-integer number")


def placeholder(type_name: str, value) -> str | None:
    """The fixed placeholder for `value` if `type_name` is one of PLACEHOLDERS and `value` fully
    matches its pattern (64 lower-case hex, or a lower-case UUID); else None."""
    entry = PLACEHOLDERS.get(type_name) if isinstance(type_name, str) else None
    if entry is None or type(value) is not str or entry[1].fullmatch(value) is None:
        return None
    return entry[0]


def scan_copy(data: bytes) -> bytes:
    """The bytes to scan in place of control header `data`. If `data` is canonical JSON (sorted keys,
    no spaces, ASCII, no duplicate keys, no floats) of an object whose `kind` is a request kind in
    REQUEST_FIELDS, whose `v` is an integer and whose other keys are all that kind's fields, the
    result is that JSON with every PLACEHOLDERS-typed field that validates replaced by its
    placeholder; every other field is kept byte for byte. Anything else is returned unchanged."""
    if type(data) is not bytes:
        raise TypeError("expected bytes")
    try:
        obj = json.loads(data.decode("ascii"), object_pairs_hook=_no_dupes, parse_float=_refuse,
                         parse_constant=_refuse)
        if type(obj) is not dict or _canonical(obj) != data:
            return data
    except (UnicodeDecodeError, ValueError, RecursionError, TypeError):
        return data
    kind = obj.get("kind")
    table = REQUEST_FIELDS.get(kind) if type(kind) is str else None
    if table is None or type(obj.get("v")) is not int or not set(obj) - {"kind", "v"} <= set(table):
        return data
    out = dict(obj)
    for name, type_name in table.items():
        ph = placeholder(type_name, obj.get(name))
        if ph is not None:
            out[name] = ph
    return _canonical(out)
