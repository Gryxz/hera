"""HDT1 tensor file and HTK1 token file (tickets T04, T05)."""
import array
import hashlib
import json
import math
import struct

import pytest

from hera.dacp import tensorfile as T


def _arr(*xs):
    return array.array("f", xs)


def _ref():
    return {"l0.q_proj.b": ((2, 2), _arr(1, 2, 3, 4)), "l0.v_proj.b": ((1, 2), _arr(0.5, -0.5))}


HEADER = b'{"dtype":"f32","salt":0,"tensors":[["l0.q_proj.b",[2,2]],["l0.v_proj.b",[1,2]]]}'


def _file(header: bytes, body: bytes = b"", magic=b"HDT1") -> bytes:
    return magic + struct.pack("<I", len(header)) + header + body


def test_reference_vector():
    data = T.encode(_ref())
    assert len(data) == 112
    assert hashlib.sha256(data).hexdigest() == "c95bd158a13c8023b74206a812aec121904953204a203b6f62422e88ff590087"
    assert data[:4] == b"HDT1"
    assert data[8:8 + struct.unpack("<I", data[4:8])[0]] == HEADER


def test_round_trip_and_order_independent():
    a = _ref()
    b = dict(reversed(list(a.items())))
    assert list(a) != list(b)
    assert T.encode(a) == T.encode(b)
    tensors, salt = T.decode(T.encode(a))
    assert salt == 0 and tensors == a


def test_decode_refuses(monkeypatch):
    good = T.encode(_ref())
    body = good[8 + len(HEADER):]

    def hdr(**kw):
        h = {"dtype": "f32", "salt": 0, "tensors": [["l0.q_proj.b", [2, 2]], ["l0.v_proj.b", [1, 2]]]}
        h.update(kw)
        return json.dumps(h, sort_keys=True, separators=(",", ":")).encode("ascii")

    tensors2 = lambda *names: [[n, [1, 1]] for n in names]  # noqa: E731
    cases = {
        "not bytes": "HDT1",
        "wrong magic": _file(HEADER, body, magic=b"HDT2"),
        "header length past the end": good[:4] + struct.pack("<I", 10_000) + good[8:],
        "header not json": _file(b"{not json", b""),
        "header not ascii": _file('{"dtype":"f32","salt":0,"tensors":[["é",[1,1]]]}'.encode("utf-8"), b""),
        "header not canonical": _file(HEADER.replace(b'"salt":0,', b'"salt": 0,'), body),
        "extra key": _file(hdr(extra=1), body),
        "dtype": _file(hdr(dtype="f16"), body),
        "salt too big": _file(hdr(salt=4096), body),
        "salt not int": _file(hdr(salt=True), body),
        "bad name": _file(hdr(tensors=tensors2("Bad")), b"\0" * 4),
        "names not ascending": _file(hdr(tensors=tensors2("b", "a")), b"\0" * 8),
        "duplicate name": _file(hdr(tensors=tensors2("a", "a")), b"\0" * 8),
        "three dimensions": _file(hdr(tensors=[["a", [1, 1, 1]]]), b"\0" * 4),
        "zero dimension": _file(hdr(tensors=[["a", [0, 1]]]), b""),
        "dimension too big": _file(hdr(tensors=[["a", [2 ** 31, 1]]]), b""),
        "length short": good[:-1],
        "length long": good + b"\0",
        "too short to hold a header": b"HDT1",
    }
    for name, data in cases.items():
        with pytest.raises(T.TensorFileError):
            T.decode(data)
        assert name
    monkeypatch.setattr(T, "MAX_BYTES", len(good) - 1)
    with pytest.raises(T.TensorFileError):
        T.decode(good)


def test_too_many_tensors(monkeypatch):
    data = T.encode(_ref())
    monkeypatch.setattr(T, "MAX_TENSORS", 1)
    with pytest.raises(T.TensorFileError):
        T.decode(data)
    with pytest.raises(T.TensorFileError):
        T.encode(_ref())


def test_encode_refuses_bad_input():
    with pytest.raises(T.TensorFileError):
        T.encode({"a": ((2,), _arr(1))})                    # length differs from the shape
    with pytest.raises(T.TensorFileError):
        T.encode({"a": ((1,), array.array("d", [1.0]))})    # wrong typecode
    with pytest.raises(T.TensorFileError):
        T.encode({"A": ((1,), _arr(1))})                    # bad name
    with pytest.raises(T.TensorFileError):
        T.encode({"a": ((1, 1, 1), _arr(1))})               # three dimensions
    with pytest.raises(T.TensorFileError):
        T.encode(_ref(), salt=4096)


def test_one_extra_byte_and_one_missing_byte_are_refused():
    good = T.encode(_ref())
    for bad in (good + b"\0", good[:-1]):
        with pytest.raises(T.TensorFileError):
            T.decode(bad)
        with pytest.raises(T.TensorFileError):
            T.layout(bad)


def test_all_finite():
    assert T.all_finite(_ref())
    assert not T.all_finite({"a": ((1,), _arr(math.nan))})
    assert not T.all_finite({"a": ((2,), _arr(1, math.inf))})


def test_expected_size_matches():
    for salt in (0, 7):
        data = T.encode(_ref(), salt=salt)
        assert T.expected_size(T.layout(data), salt) == len(data)


def test_layout_zeros_and_flat():
    lay = T.layout(T.encode(_ref()))
    assert lay == (("l0.q_proj.b", (2, 2)), ("l0.v_proj.b", (1, 2)))
    z = T.zeros_like(lay)
    assert list(T.flat(z)) == [0.0] * 6 and z["l0.v_proj.b"][0] == (1, 2)
    assert list(T.flat(_ref())) == [1, 2, 3, 4, 0.5, -0.5]


def test_encode_clean_changes_only_the_salt():
    blocked0 = json.dumps(hashlib.sha256(T.encode(_ref(), salt=0)).hexdigest()).encode("ascii")
    seen = []

    def is_blocked(d):
        seen.append(d)
        return d == blocked0

    data, salt = T.encode_clean(_ref(), is_blocked)
    assert salt == 1 and data == T.encode(_ref(), salt=1)
    assert all(d.startswith(b'"') and len(d) == 66 for d in seen)       # only the quoted hash, never the body
    assert T.decode(data)[0] == _ref()
    with pytest.raises(T.TensorFileError):
        T.encode_clean(_ref(), lambda d: True)


# ================================================================ T05: HTK1

def _sets():
    return {"train": (T.Example(0, 1, (5, 6)), T.Example(3, 0, (7,))), "heldout": (T.Example(1, 2, (9, 9, 9)),)}


def test_tokens_round_trip():
    data = T.encode_tokens(_sets())
    sets, salt = T.decode_tokens(data)
    assert salt == 0 and sets == _sets()
    assert T.encode_tokens(sets, salt=salt) == data
    assert data[:4] == b"HTK1"
    assert T.encode_tokens({"heldout": _sets()["heldout"], "train": _sets()["train"]}) == data   # SETS order


def test_tokens_refusals():
    good = T.encode_tokens(_sets())
    hl = struct.unpack("<I", good[4:8])[0]
    head, rest = good[8:8 + hl], good[8 + hl:]

    def tok(header: bytes, body: bytes = rest):
        return _file(header, body, magic=b"HTK1")

    cases = {
        "not bytes": "HTK1",
        "wrong magic": b"HTK2" + good[4:],
        "trailing byte": good + b"\0",
        "truncated": good[:-1],
        "header not canonical": tok(head.replace(b'"salt":0,', b'"salt": 0,')),
        "unknown set": tok(head.replace(b'"heldout"', b'"secret"')),
        "sets out of order": tok(b'{"salt":0,"sets":[["heldout",1],["train",2]]}'),
        "salt out of range": tok(head.replace(b'"salt":0', b'"salt":5000')),
        "ids not ascending": tok(
            b'{"salt":0,"sets":[["train",2]]}',
            struct.pack("<IHHI", 5, 0, 1, 1) + struct.pack("<IHHI", 2, 0, 1, 1)),
        "zero length example": tok(b'{"salt":0,"sets":[["train",1]]}', struct.pack("<IHH", 0, 0, 0)),
        "length past end": tok(b'{"salt":0,"sets":[["train",1]]}', struct.pack("<IHHI", 0, 0, 3, 1)),
    }
    for name, data in cases.items():
        with pytest.raises(T.TensorFileError):
            T.decode_tokens(data)
        assert name


def test_tokens_encode_refusals():
    for sets in ({"train": (T.Example(1, 0, (1,)), T.Example(1, 0, (1,)))},       # duplicate id
                 {"train": (T.Example(0, 0, ()),)},                                # empty prompt
                 {"train": (T.Example(0, 0, (1,) * (T.MAX_SEQ + 1)),)},
                 {"train": (T.Example(0, 65536, (1,)),)},
                 {"train": (T.Example(0, 0, (2 ** 32,)),)},
                 {"train": (T.Example(2 ** 32, 0, (1,)),)},
                 {"nope": (T.Example(0, 0, (1,)),)},
                 {"train": (T.Example(2, 0, (1,)), T.Example(1, 0, (1,)))}):
        with pytest.raises(T.TensorFileError):
            T.encode_tokens(sets)


def test_select_keeps_the_given_order():
    ex = _sets()["train"] + (T.Example(9, 1, (1,)),)
    assert T.select(ex, [2, 0]) == (ex[2], ex[0])
    with pytest.raises(T.TensorFileError):
        T.select(ex, [3 + 1])
    with pytest.raises(T.TensorFileError):
        T.select(ex, [-1])


@pytest.mark.xfail(strict=True, reason="OPEN BUG DACP-1: HDT cap is checked after copying the payload")
def test_encode_refuses_oversize_layout_before_copying_payload(monkeypatch):
    class OneRead(dict):
        def __getitem__(self, name):
            assert not self.read, "oversized tensor reached the payload serialization pass"
            self.read = True
            return super().__getitem__(name)

    tensors = OneRead(w=((4,), _arr(0, 0, 0, 0)))
    tensors.read = False
    monkeypatch.setattr(T, "MAX_BYTES", T.expected_size((("w", (4,)),), 0) - 1)
    with pytest.raises(T.TensorFileError, match="file too large"):
        T.encode(tensors)
