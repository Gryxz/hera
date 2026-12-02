"""`HDT1` tensor files (and, further down, `HTK1` token files): strict, canonical, standard library only.

One tensor set has exactly one encoding for a given salt; `decode` refuses everything else. No clock, no randomness,
no I/O.
"""
from __future__ import annotations

import array
import hashlib
import json
import math
import re
import struct
import sys
from typing import Callable, Iterator, Mapping

MAGIC = b"HDT1"
MAX_BYTES = 512 * 1024 * 1024
MAX_TENSORS = 4096
NAME = re.compile(r"[a-z0-9_./-]{1,96}", re.ASCII)
_MAX_DIM = 2 ** 31 - 1

Layout = tuple[tuple[str, tuple[int, ...]], ...]
Tensors = dict[str, tuple[tuple[int, ...], array.array]]


class TensorFileError(ValueError):
    """A tensor or token file that the strict codec refuses."""


def _is_int(v) -> bool:
    return type(v) is int


def _check_salt(salt) -> None:
    if not _is_int(salt) or not 0 <= salt <= 4095:
        raise TensorFileError("salt must be an integer 0..4095")


def _check_shape(shape) -> int:
    if not isinstance(shape, (tuple, list)) or not 1 <= len(shape) <= 2:
        raise TensorFileError("a tensor has 1 or 2 dimensions")
    n = 1
    for d in shape:
        if not _is_int(d) or not 1 <= d <= _MAX_DIM:
            raise TensorFileError("dimension out of range")
        n *= d
    return n


def _header(layout_: Layout, salt: int) -> bytes:
    return json.dumps({"dtype": "f32", "salt": salt, "tensors": [[n, list(s)] for n, s in layout_]},
                      sort_keys=True, separators=(",", ":")).encode("ascii")


def _check_layout(layout_: Layout) -> int:
    """Validate names and shapes; return the element count."""
    if len(layout_) > MAX_TENSORS:
        raise TensorFileError("too many tensors")
    total, prev = 0, None
    for name, shape in layout_:
        if type(name) is not str or NAME.fullmatch(name) is None:
            raise TensorFileError("bad tensor name")
        if prev is not None and name.encode("ascii") <= prev:
            raise TensorFileError("tensor names must be strictly ascending")
        prev = name.encode("ascii")
        total += _check_shape(shape)
    return total


def expected_size(layout_: Layout, salt: int) -> int:
    _check_salt(salt)
    elements = _check_layout(tuple(layout_))
    return 8 + len(_header(tuple(layout_), salt)) + 4 * elements


def encode(tensors: Mapping[str, tuple[tuple[int, ...], array.array]], *, salt: int = 0) -> bytes:
    _check_salt(salt)
    names = sorted(tensors, key=lambda n: n.encode("ascii", "replace") if type(n) is str else b"")
    layout_ = []
    for name in names:
        shape, arr = tensors[name]
        if not isinstance(arr, array.array) or arr.typecode != "f":
            raise TensorFileError("tensor values must be an array('f')")
        if _check_shape(shape) != len(arr):
            raise TensorFileError("array length differs from the shape")
        layout_.append((name, tuple(shape)))
    _check_layout(tuple(layout_))
    head = _header(tuple(layout_), salt)
    parts = [MAGIC, struct.pack("<I", len(head)), head]
    for name in names:
        arr = array.array("f", tensors[name][1])        # a copy: the caller's array is never swapped in place
        if sys.byteorder == "big":
            arr.byteswap()
        parts.append(arr.tobytes())
    data = b"".join(parts)
    if len(data) > MAX_BYTES:
        raise TensorFileError("file too large")
    return data


def _no_dupes(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise TensorFileError("duplicate key")
        out[k] = v
    return out


def _refuse_number(_v):
    raise TensorFileError("non-integer number")


def _parse(data: bytes, magic: bytes = MAGIC) -> tuple[dict, int, int]:
    """Common front half: magic, length, header JSON. Returns (header object, header length, bytes before data)."""
    if type(data) is not bytes:
        raise TensorFileError("expected bytes")
    if len(data) > MAX_BYTES:
        raise TensorFileError("file too large")
    if len(data) < 8 or data[:4] != magic:
        raise TensorFileError("wrong magic or truncated")
    (hl,) = struct.unpack("<I", data[4:8])
    if 8 + hl > len(data):
        raise TensorFileError("header length past the end")
    raw = data[8:8 + hl]
    try:
        obj = json.loads(raw.decode("ascii"), object_pairs_hook=_no_dupes, parse_float=_refuse_number,
                         parse_constant=_refuse_number)
    except TensorFileError:
        raise
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise TensorFileError("header is not ASCII JSON") from None
    if type(obj) is not dict:
        raise TensorFileError("header is not an object")
    return obj, hl, 8 + hl


def _layout_of(data: bytes) -> tuple[Layout, int, int]:
    obj, hl, start = _parse(data)
    if set(obj) != {"dtype", "salt", "tensors"}:
        raise TensorFileError("unexpected header keys")
    if obj["dtype"] != "f32":
        raise TensorFileError("dtype must be f32")
    salt = obj["salt"]
    _check_salt(salt)
    items = obj["tensors"]
    if type(items) is not list or len(items) > MAX_TENSORS:
        raise TensorFileError("bad tensor list")
    lay = []
    for it in items:
        if type(it) is not list or len(it) != 2 or type(it[1]) is not list:
            raise TensorFileError("bad tensor entry")
        lay.append((it[0], tuple(it[1])))
    lay_t = tuple(lay)
    elements = _check_layout(lay_t)
    if _header(lay_t, salt) != data[8:start]:
        raise TensorFileError("header is not canonical")
    if len(data) != start + 4 * elements:
        raise TensorFileError("file length does not match the header")
    return lay_t, salt, start


def layout(data: bytes) -> Layout:
    """Names and shapes of a tensor file, with every `decode` check except building the arrays."""
    return _layout_of(data)[0]


def decode(data: bytes) -> tuple[Tensors, int]:
    lay, salt, pos = _layout_of(data)
    out: Tensors = {}
    for name, shape in lay:
        n = math.prod(shape)
        arr = array.array("f")
        arr.frombytes(data[pos:pos + 4 * n])
        if sys.byteorder == "big":
            arr.byteswap()
        out[name] = (shape, arr)
        pos += 4 * n
    return out, salt


def all_finite(tensors: Mapping[str, tuple[tuple[int, ...], array.array]]) -> bool:
    return all(math.isfinite(x) for _, arr in tensors.values() for x in arr)


def zeros_like(layout_: Layout) -> Tensors:
    return {name: (tuple(shape), array.array("f", bytes(4 * math.prod(shape)))) for name, shape in layout_}


def flat(tensors: Mapping[str, tuple[tuple[int, ...], array.array]]) -> Iterator[float]:
    """Every value, in file order (names ascending, row-major)."""
    for name in sorted(tensors, key=lambda n: n.encode("ascii")):
        yield from tensors[name][1]


def _quoted_digest(data: bytes) -> bytes:
    return json.dumps(hashlib.sha256(data).hexdigest()).encode("ascii")


def encode_clean(tensors: Mapping[str, tuple[tuple[int, ...], array.array]],
                 is_blocked: Callable[[bytes], bool]) -> tuple[bytes, int]:
    """First salt 0..4095 whose file hash (JSON-quoted hex, never the body) `is_blocked` does not flag."""
    for salt in range(4096):
        data = encode(tensors, salt=salt)
        if not is_blocked(_quoted_digest(data)):
            return data, salt
    raise TensorFileError("no clean salt")
