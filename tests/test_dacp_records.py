"""DACP record codec and record types (tickets T02, T03)."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, replace
from typing import ClassVar

import pytest

from hera.dacp import records as R
from hera.dhca import protocol as P


@dataclass(frozen=True)
class _T(P.Message):
    KIND: ClassVar[str] = "dacp/test"
    h: str = P.field_of(P.ARTIFACT_HASH)
    n: int = P.field_of(R.COUNT)
    salt: int = P.field_of(R.SALT)


H = "ab" * 32


@pytest.fixture
def tkind():
    R.register(_T)
    R.CAPS["dacp/test"] = 4096
    yield
    R.RECORDS.pop("dacp/test", None)
    R.CAPS.pop("dacp/test", None)


def _t(**kw):
    return _T(**{"h": H, "n": 9, "salt": 0, **kw})


def test_round_trip(tkind):
    r = _t()
    assert R.decode(R.encode(r)) == r
    assert R.decode(R.encode(r), kind="dacp/test") == r
    assert R.record_hash(r) == hashlib.sha256(R.encode(r)).hexdigest()


def test_decode_refuses(tkind):
    good = R.encode(_t())
    plain = {"kind": "dacp/test", "v": 1, "h": H, "n": 9, "salt": 0}

    def enc(d):
        return P.canonical(d)

    cases = {
        "float": enc({**plain, "n": 9}).replace(b'"n":9', b'"n":9.0'),
        "duplicate key": good.replace(b'"n":9', b'"n":9,"n":9'),
        "unknown field": enc({**plain, "extra": 1}),
        "missing field": enc({k: v for k, v in plain.items() if k != "salt"}),
        "key order": b'{"v":1,"kind":"dacp/test","h":"%s","n":9,"salt":0}' % H.encode(),
        "trailing space": good + b" ",
        "version": enc({**plain, "v": 2}),
        "unknown kind": enc({**plain, "kind": "dacp/nope"}),
        "over cap": enc({**plain, "n": 10}),
        "not bytes": "text",
    }
    R.CAPS["dacp/test"] = len(good)
    for name, data in cases.items():
        with pytest.raises(R.RecordError):
            R.decode(data)
        assert name


def test_encode_refuses_unregistered_and_oversize(tkind):
    class Other(P.Message):
        KIND = "dacp/other"
    with pytest.raises(R.RecordError):
        R.encode(Other())
    R.CAPS["dacp/test"] = 10
    with pytest.raises(R.RecordError):
        R.encode(_t())


def test_register_refuses_a_duplicate(tkind):
    with pytest.raises(R.RecordError):
        R.register(_T)


def test_decode_kind_mismatch(tkind):
    with pytest.raises(R.RecordError):
        R.decode(R.encode(_t()), kind="dacp/other")


def test_encode_clean_picks_the_first_passing_salt(tkind):
    data, rec = R.encode_clean(_t(), lambda d: b'"salt":0' in d or b'"salt":1' in d)
    assert rec.salt == 2 and R.decode(data) == rec


def test_encode_clean_tests_the_hash_too(tkind):
    h0 = json.dumps(hashlib.sha256(R.encode(_t(salt=0))).hexdigest()).encode("ascii")
    seen = []

    def blocked(d):
        seen.append(d)
        return d == h0

    _, rec = R.encode_clean(_t(), blocked)
    assert rec.salt == 1 and h0 in seen


def test_encode_clean_gives_up(tkind):
    with pytest.raises(R.RecordError):
        R.encode_clean(_t(), lambda d: True)


def test_protocol_aliases_are_the_same_objects():
    for new, old in (("Kind", "_Kind"), ("Message", "_Message"), ("field_of", "_f"), ("int_kind", "_int"),
                     ("enum_kind", "_enum"), ("list_kind", "_list"), ("to_plain", "_to_plain"),
                     ("from_plain", "_from_plain"), ("canonical", "_canonical"), ("no_dupes", "_no_dupes"),
                     ("refuse_number", "_refuse")):
        assert getattr(P, new) is getattr(P, old)


def test_wire_codec_unchanged():
    assert set(P.MESSAGES) == {"probe", "probe/reply", "offer", "offer/reply", "poll", "poll/reply", "result",
                               "result/reply", "release", "release/reply", "blob/has", "blob/has/reply",
                               "blob/put", "blob/put/reply", "blob/get", "blob/get/reply"}
