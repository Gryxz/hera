"""DACP record artifacts: strict canonical-JSON records built from the DHCA codec's building blocks.

No free string and no float in any record (reals are scaled integers). Pure: no clock, no randomness, no I/O.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import fields, replace
from typing import Callable

from hera.dhca import protocol as P

RECORD_VERSION = 1


class RecordError(ValueError):
    """A record that the strict codec refuses."""


RECORDS: dict[str, type] = {}
CAPS: dict[str, int] = {}          # kind -> byte cap

SALT = P.int_kind(0, 4095)
E6 = P.int_kind(-(2 ** 62), 2 ** 62)
COUNT = P.int_kind(0, 2 ** 40)
SMALL = P.int_kind(0, 65535)


def register(cls):
    """Class decorator: add `cls` to `RECORDS` under `cls.KIND`; a duplicate or empty kind is refused."""
    kind = getattr(cls, "KIND", "")
    if not kind:
        raise RecordError("record class has no KIND")
    if kind in RECORDS:
        raise RecordError(f"duplicate record kind {kind}")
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


def encode_clean(rec, is_blocked: Callable[[bytes], bool]) -> tuple[bytes, object]:
    """Try `salt` = 0..4095 and return the first encoding that neither `is_blocked` flags itself nor flags its
    JSON-quoted SHA-256 hex digest (so a digest that happens to look like private text is avoided)."""
    if "salt" not in {f.name for f in fields(rec)}:
        raise RecordError("record has no salt field")
    for salt in range(4096):
        cand = replace(rec, salt=salt)
        data = encode(cand)
        quoted = json.dumps(hashlib.sha256(data).hexdigest()).encode("ascii")
        if not is_blocked(data) and not is_blocked(quoted):
            return data, cand
    raise RecordError("no clean salt")
