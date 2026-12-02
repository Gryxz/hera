"""Write the DACP vector files that the Rust crate `hera-tensor` must reproduce (ticket R6, DR-RUST-2 5.1).

    python tests/gen_dacp_vectors.py           rewrite tests/vectors/dacp/*.json from the Python reference
    python tests/gen_dacp_vectors.py --check   exit 1 if the committed files differ from a fresh run

Every expected value comes from running the Python sources of truth: `hera.dacp.tensorfile`,
`hera.dacp.aggregate`, `hera.dacp.checkpoints` and `hera.dhca.transfer`. Nothing here re-implements them; the
only local code builds inputs and writes them down. Inputs come from a seeded `random.Random` using integer
operations only, so a run gives the same files on every platform.

Encodings used in the files:
- bytes: lower-case hex; f32: the 8 hex digits of its bits; f64: the 16 hex digits of its bits;
- a tensor set: a list of `[name, shape, [f32, ...]]`;
- a refusal: `{"error": <exception class name>, "message": <str(exception)>}`;
- in `aggregate.json` and the float outputs of `floats.json` (`fsum`), a NaN *result* is written as `"nan"`:
  the sign and payload of a NaN made by an invalid operation (inf - inf) depend on the CPU (x86 sets the sign,
  ARM does not), in Python as in Rust. NaN *inputs* keep their exact bits everywhere;
- a few large inputs are written as a rule instead of bytes, so the files stay small:
  `"tensors_rule": "many:<n>"` is `n` tensors `t00000`, `t00001`, ... of shape `[1]`, each holding its own index;
  `"file_rule": "nest_arrays:<n>"` is a tensor file with no body whose header is
  `{"dtype":` + `[` * (n - 1) + `]` * (n - 1) + `,"salt":0,"tensors":[]}` (containers nested `n` deep), and
  `"file_rule": "nest_objects:<n>"` is the same with the header `{"a":` * (n - 1) + `{"a":1` + `}` * n.

The expected values describe CPython 3.13 (its `list.sort` run detection, its float packing and its 4300-digit
integer limit), so the script refuses to run on another version. JSON nesting is tested only at depth 100 (parsed
everywhere) and 200,000 (refused everywhere): CPython's own limit depends on the platform and the call depth, and
the Rust reader stops at 1000.

Contract for the Rust port where Python's integers are unbounded or its algorithms differ:
- `to_e6` results are Python integers of any size. Rust returns an `i64` and refuses a result outside the `i64`
  range (a Rust-only refusal); an expected integer that does not fit `i64` therefore expects that refusal.
- `expected_size` has no cap in Python; Rust computes sizes as `u128`, which holds every layout the file format
  admits (at most 4096 tensors of at most (2**31 - 1)**2 elements).
- The `sort` vectors cover lists shorter than 64 only, where CPython 3.13 sorts by run detection and binary
  insertion and Rust ports both. For 64 or more floats Rust uses a stable sort, which gives the same result
  unless there is a NaN; with a NaN it refuses. `median_long_nan` (inputs only) asserts that refusal.
"""
from __future__ import annotations

import argparse
import array
import hashlib
import json
import math
import random
import struct
import sys
from pathlib import Path
from types import SimpleNamespace

from hera.dacp import aggregate as ag
from hera.dacp import checkpoints as ck
from hera.dacp import tensorfile as T
from hera.dhca import transfer

OUT = Path(__file__).resolve().parent / "vectors" / "dacp"
SEED = 20261202


# ---------------------------------------------------------------- encodings

def f32_bits(x: float) -> str:
    """Bits of the f32 nearest to `x` (`x` must already be an f32 value)."""
    return struct.pack(">f", x).hex()


def f32_of(bits: str) -> float:
    return struct.unpack(">f", bytes.fromhex(bits))[0]


def f64_bits(x: float) -> str:
    return struct.pack(">d", x).hex()


def f64_of(bits: str) -> float:
    return struct.unpack(">d", bytes.fromhex(bits))[0]


def f32_out(x: float) -> str:
    return "nan" if math.isnan(x) else f32_bits(x)


def f64_out(x: float) -> str:
    return "nan" if math.isnan(x) else f64_bits(x)


def arr_of(bits: list[str]) -> array.array:
    """An `array('f')` holding exactly these bit patterns (signalling NaNs included)."""
    out = array.array("f")
    out.frombytes(b"".join(bytes.fromhex(b)[::-1] for b in bits))
    return out


def arr_bits(arr: array.array) -> list[str]:
    raw = arr.tobytes()
    return [raw[i:i + 4][::-1].hex() for i in range(0, len(raw), 4)]


def tensors_in(spec: list) -> dict:
    return {name: (tuple(shape), arr_of(bits)) for name, shape, bits in spec}


def tensors_out(tensors: dict, *, nan_free: bool = False) -> list:
    out = []
    for name in sorted(tensors, key=lambda n: n.encode("ascii")):
        shape, arr = tensors[name]
        values = [f32_out(x) for x in arr] if nan_free else arr_bits(arr)
        out.append([name, list(shape), values])
    return out


def refusal(e: Exception) -> dict:
    return {"error": type(e).__name__, "message": str(e)}


def run(fn, *args, **kw):
    """`(result, None)` or `(None, refusal)` for the exceptions the reference raises on bad input."""
    try:
        return fn(*args, **kw), None
    except (ValueError, OverflowError) as e:      # TensorFileError and ChainError are ValueErrors
        return None, refusal(e)


# ---------------------------------------------------------------- inputs

class Gen:
    """Seeded inputs. Integer operations only, so every platform draws the same values."""

    def __init__(self, seed: int) -> None:
        self.rng = random.Random(seed)

    def small(self) -> str:
        """A dyadic value in (-8, 8) with 20 fraction bits: exact in f32, products exact in f64."""
        return f32_bits((self.rng.getrandbits(24) - 2 ** 23) / 2 ** 20)

    def wide(self) -> str:
        """Any finite f32 bit pattern."""
        while True:
            bits = self.rng.getrandbits(32)
            if (bits >> 23) & 0xFF != 0xFF:
                return f"{bits:08x}"

    def values(self, n: int, kind: str = "small") -> list[str]:
        return [getattr(self, kind)() for _ in range(n)]

    def tensors(self, layout_: list, kind: str = "small") -> list:
        return [[name, list(shape), self.values(math.prod(shape), kind)] for name, shape in layout_]


SPECIAL = {
    "zero": "00000000", "negzero": "80000000", "one": "3f800000", "inf": "7f800000", "neginf": "ff800000",
    "qnan": "7fc00000", "negqnan": "ffc00000", "qnan_payload": "7fc12345", "snan": "7f800001",
    "negsnan": "ff800001", "max": "7f7fffff", "negmax": "ff7fffff", "min_normal": "00800000",
    "max_subnormal": "007fffff", "min_subnormal": "00000001", "negmin_subnormal": "80000001",
}


# ---------------------------------------------------------------- tensorfile.json

REF = [["l0.q_proj.b", [2, 2], [f32_bits(x) for x in (1, 2, 3, 4)]],
       ["l0.v_proj.b", [1, 2], [f32_bits(x) for x in (0.5, -0.5)]]]


def _file(header: bytes, body: bytes = b"", magic: bytes = b"HDT1") -> bytes:
    return magic + struct.pack("<I", len(header)) + header + body


def _encode_case(name: str, spec: list, salt: int, *, digest_only: bool = False, rule: str | None = None) -> dict:
    data, err = run(T.encode, tensors_in(spec), salt=salt)
    case = {"name": name, "salt": salt, **({"tensors_rule": rule} if rule else {"tensors": spec})}
    if err:
        case["expect"] = err
    elif digest_only:
        case["expect"] = {"file_len": len(data), "file_sha256": hashlib.sha256(data).hexdigest()}
    else:
        case["expect"] = {"file": data.hex()}
    return case


def _many_tensors(n: int) -> list:
    """Rule `many:<n>`: tensors `t00000` .. of shape [1] holding their own index as a float."""
    return [[f"t{i:05d}", [1], [f32_bits(float(i))]] for i in range(n)]


def encode_cases(g: Gen) -> list:
    cases = [
        _encode_case("reference vector of the Python tests", REF, 0),
        _encode_case("reference vector, salt 7", REF, 7),
        _encode_case("reference vector, salt 4095", REF, 4095),
        _encode_case("empty tensor set", [], 0),
        _encode_case("one element", [["a", [1], ["3f800000"]]], 0),
        _encode_case("odd shapes", g.tensors([("a", (3, 5)), ("b", (7,)), ("c", (1, 1)), ("d", (1, 9))]), 3),
        _encode_case("every name character", [["-./09_az", [2], ["00000000", "80000000"]]], 0),
        _encode_case("96-character name", [["n" * 96, [1], ["3f800000"]]], 0),
        _encode_case("names sort by bytes", [["b", [1], ["3f800000"]], ["a.b", [1], ["40000000"]],
                                            ["a", [1], ["40400000"]], ["a_", [1], ["40800000"]]], 0),
        _encode_case("special values keep their bits", [["s", [len(SPECIAL)], list(SPECIAL.values())]], 0),
        _encode_case("random bit patterns", g.tensors([("w", (4, 16))], "wide"), 11),
        _encode_case("4096 tensors (the maximum)", _many_tensors(T.MAX_TENSORS), 0, digest_only=True,
                     rule=f"many:{T.MAX_TENSORS}"),
        _encode_case("4097 tensors", _many_tensors(T.MAX_TENSORS + 1), 0, rule=f"many:{T.MAX_TENSORS + 1}"),
        _encode_case("salt 4096", REF, 4096),
        _encode_case("array length differs from the shape", [["a", [2, 2], ["3f800000"] * 3]], 0),
        _encode_case("no dimensions", [["a", [], ["3f800000"]]], 0),
        _encode_case("three dimensions", [["a", [1, 1, 1], ["3f800000"]]], 0),
        _encode_case("zero dimension", [["a", [2, 0], []]], 0),
        _encode_case("dimension 2**31", [["a", [2 ** 31], []]], 0),
        _encode_case("bad shape before a bad name", [["B", [1], ["3f800000"]], ["a", [0], []]], 0),
    ]
    for label, bad in (("upper case", "A"), ("empty", ""), ("97 characters", "n" * 97), ("space", "a b"),
                       ("non-ASCII", "é"), ("colon", "a:b"), ("newline", "a\n")):
        cases.append(_encode_case(f"bad name: {label}", [["ok", [1], ["00000000"]], [bad, [1], ["00000000"]]], 0))
    return cases


def _hdr(**kw) -> bytes:
    h = {"dtype": "f32", "salt": 0, "tensors": [["l0.q_proj.b", [2, 2]], ["l0.v_proj.b", [1, 2]]]}
    h.update(kw)
    return json.dumps(h, sort_keys=True, separators=(",", ":")).encode("ascii")


def _malformed_files() -> dict[str, bytes]:
    good = T.encode(tensors_in(REF))
    head = _hdr()
    body = good[8 + len(head):]
    one = lambda *names: [[n, [1, 1]] for n in names]  # noqa: E731
    big = "1" * 4300
    return {
        "empty input": b"",
        "too short to hold a header": b"HDT1",
        "seven bytes": b"HDT1\0\0\0",
        "wrong magic": _file(head, body, magic=b"HDT2"),
        "token magic": _file(head, body, magic=b"HTK1"),
        "header length past the end": good[:4] + struct.pack("<I", 10_000) + good[8:],
        "header length 2**32-1": good[:4] + b"\xff\xff\xff\xff" + good[8:],
        "empty header": _file(b""),
        "header not json": _file(b"{not json"),
        "header not ascii": _file('{"dtype":"f32","salt":0,"tensors":[["é",[1,1]]]}'.encode("utf-8")),
        "header is a list": _file(b"[]"),
        "header is a string": _file(b'"f32"'),
        "header not canonical: space": _file(head.replace(b'"salt":0,', b'"salt": 0,'), body),
        "header not canonical: leading whitespace": _file(b" " + head, body),
        "header not canonical: trailing newline": _file(head + b"\n", body),
        "header not canonical: escaped name": _file(head.replace(b"l0.q", b"\\u006c0.q"), body),
        "header not canonical: key order": _file(
            b'{"salt":0,"dtype":"f32","tensors":[["l0.q_proj.b",[2,2]],["l0.v_proj.b",[1,2]]]}', body),
        "header not canonical: salt -0": _file(head.replace(b'"salt":0', b'"salt":-0'), body),
        "trailing data after the header object": _file(head + b"x", body),
        "trailing comma": _file(b'{"dtype":"f32","salt":0,"tensors":[],}'),
        "extra key": _file(_hdr(extra=1), body),
        "missing key": _file(b'{"dtype":"f32","salt":0}'),
        "duplicate key": _file(b'{"dtype":"f32","dtype":"f32","salt":0,"tensors":[]}'),
        "duplicate key inside a nested object": _file(b'{"dtype":{"a":1,"a":2},"salt":0,"tensors":[]}'),
        "duplicate lone-surrogate keys differ": _file(b'{"\\ud800":1,"\\ud801":1}'),
        "duplicate surrogate-pair keys": _file(b'{"\\ud83d\\ude00":1,"\\ud83d\\ude00":1}'),
        "float before a duplicate key": _file(b'{"a":1,"a":1.5}'),
        "duplicate key before a later float": _file(b'{"a":{"b":1,"b":2},"c":1.5}'),
        "dtype f16": _file(_hdr(dtype="f16"), body),
        "dtype is a list": _file(_hdr(dtype=["f32"]), body),
        "salt too big": _file(_hdr(salt=4096), body),
        "salt negative": _file(_hdr(salt=-1), body),
        "salt true": _file(_hdr(salt=True), body),
        "salt null": _file(_hdr(salt=None), body),
        "salt float": _file(head.replace(b'"salt":0', b'"salt":0.0'), body),
        "salt exponent": _file(head.replace(b'"salt":0', b'"salt":1e2'), body),
        "salt NaN": _file(head.replace(b'"salt":0', b'"salt":NaN'), body),
        "salt Infinity": _file(head.replace(b'"salt":0', b'"salt":Infinity'), body),
        "salt -Infinity": _file(head.replace(b'"salt":0', b'"salt":-Infinity'), body),
        "salt leading zero": _file(head.replace(b'"salt":0', b'"salt":00'), body),
        "salt minus alone": _file(head.replace(b'"salt":0', b'"salt":-'), body),
        "salt 4300 digits": _file(head.replace(b'"salt":0', b'"salt":' + big.encode()), body),
        "salt 4301 digits": _file(head.replace(b'"salt":0', b'"salt":' + big.encode() + b"1"), body),
        "salt -4300 digits": _file(head.replace(b'"salt":0', b'"salt":-' + big.encode()), body),
        "tensors not a list": _file(_hdr(tensors={"a": [1]})),
        "tensor entry not a list": _file(_hdr(tensors=["a"])),
        "tensor entry of three": _file(_hdr(tensors=[["a", [1], 1]])),
        "tensor shape not a list": _file(_hdr(tensors=[["a", 1]])),
        "tensor name not a string": _file(_hdr(tensors=[[1, [1]]]), b"\0" * 4),
        "bad name": _file(_hdr(tensors=one("Bad")), b"\0" * 4),
        "empty name": _file(_hdr(tensors=one("")), b"\0" * 4),
        "name of 97 characters": _file(_hdr(tensors=one("n" * 97)), b"\0" * 4),
        "names not ascending": _file(_hdr(tensors=one("b", "a")), b"\0" * 8),
        "duplicate name": _file(_hdr(tensors=one("a", "a")), b"\0" * 8),
        "bad name after a bad shape": _file(_hdr(tensors=[["a", [0]], ["B", [1]]]), b""),
        "no dimensions": _file(_hdr(tensors=[["a", []]])),
        "three dimensions": _file(_hdr(tensors=[["a", [1, 1, 1]]]), b"\0" * 4),
        "zero dimension": _file(_hdr(tensors=[["a", [0, 1]]])),
        "negative dimension": _file(_hdr(tensors=[["a", [-1]]])),
        "dimension true": _file(_hdr(tensors=[["a", [True]]]), b"\0" * 4),
        "dimension a string": _file(_hdr(tensors=[["a", ["1"]]]), b"\0" * 4),
        "dimension too big": _file(_hdr(tensors=[["a", [2 ** 31, 1]]])),
        "dimension of 4300 digits": _file(_hdr(tensors=[["a", [int(big)]]])),
        "largest shape, no data": _file(_hdr(tensors=[["a", [2 ** 31 - 1, 2 ** 31 - 1]]])),
        "length short": good[:-1],
        "length long": good + b"\0",
        "4097 entries": _file(_hdr(tensors=[[f"t{i:05d}", [1]] for i in range(4097)]), b"\0" * 4 * 4097),
        "control character in a string": _file(b'{"dtype":"f\x0132","salt":0,"tensors":[]}'),
        "bad escape": _file(b'{"dtype":"\\x","salt":0,"tensors":[]}'),
        "short unicode escape": _file(b'{"dtype":"\\u12","salt":0,"tensors":[]}'),
        "unterminated string": _file(b'{"dtype":"f32'),
        "nesting 100 deep": _nested("nest_arrays:100"),
        "nested objects 100 deep": _nested("nest_objects:100"),
        "literals": _file(b'{"dtype":[true,false,null],"salt":0,"tensors":[]}'),
        "misspelt literal": _file(b'{"dtype":tru,"salt":0,"tensors":[]}'),
    }


def _nested(rule: str) -> bytes:
    """Rules `nest_arrays:<n>` and `nest_objects:<n>` (see the module docstring): headers nested `n` deep."""
    kind, n = rule.split(":")
    depth = int(n)
    if kind == "nest_arrays":
        return _file(b'{"dtype":' + b"[" * (depth - 1) + b"]" * (depth - 1) + b',"salt":0,"tensors":[]}')
    assert kind == "nest_objects", rule
    return _file(b'{"a":' * (depth - 1) + b'{"a":1' + b"}" * depth)


def decode_cases(g: Gen) -> list:
    cases = []
    valid = [("reference vector", REF, 0), ("empty tensor set", [], 0), ("salt 4095", REF, 4095),
             ("special values keep their bits", [["s", [len(SPECIAL)], list(SPECIAL.values())]], 9),
             ("odd shapes", g.tensors([("a", (3, 5)), ("b", (7,)), ("z", (1, 1))], "wide"), 1)]
    for name, spec, salt in valid:
        data = T.encode(tensors_in(spec), salt=salt)
        tensors, got_salt = T.decode(data)
        cases.append({"name": name, "file": data.hex(),
                      "expect": {"salt": got_salt, "tensors": tensors_out(tensors)}})
    for name, data in _malformed_files().items():
        result, err = run(T.decode, data)
        expect = err or {"salt": result[1], "tensors": tensors_out(result[0])}
        cases.append({"name": name, "file": data.hex(), "expect": expect})
    for name, rule in (("nesting 200000 deep", "nest_arrays:200000"),
                       ("nested objects 200000 deep", "nest_objects:200000")):
        _, err = run(T.decode, _nested(rule))
        assert err, rule
        cases.append({"name": name, "file_rule": rule, "expect": err})
    return cases


def layout_cases() -> list:
    out = []
    for name, data in [("reference vector", T.encode(tensors_in(REF))), ("length long", T.encode(tensors_in(REF)) + b"\0"),
                       ("empty", T.encode({}))]:
        lay, err = run(T.layout, data)
        out.append({"name": name, "file": data.hex(),
                    "expect": err or {"layout": [[n, list(s)] for n, s in lay]}})
    return out


def expected_size_cases() -> list:
    m = 2 ** 31 - 1
    # A layout whose file is exactly MAX_BYTES long, and one 4 bytes over.
    head_len = len(T._header((("a", (1,)),), 0))
    exact = (T.MAX_BYTES - 8 - head_len) // 4
    lays = [
        ("reference", [["l0.q_proj.b", [2, 2]], ["l0.v_proj.b", [1, 2]]], 0),
        ("reference, salt 4095", [["l0.q_proj.b", [2, 2]], ["l0.v_proj.b", [1, 2]]], 4095),
        ("empty", [], 0),
        ("largest single tensor", [["a", [m, m]]], 0),
        ("4096 largest tensors", [[f"t{i:05d}", [m, m]] for i in range(T.MAX_TENSORS)], 0),
        ("4097 tensors", [[f"t{i:05d}", [1]] for i in range(T.MAX_TENSORS + 1)], 0),
        ("near MAX_BYTES", [["a", [exact]]], 0),
        ("near MAX_BYTES plus one element", [["a", [exact + 1]]], 0),
        ("salt 4096", [["a", [1]]], 4096),
        ("bad name", [["A", [1]]], 0),
        ("not ascending", [["b", [1]], ["a", [1]]], 0),
        ("zero dimension", [["a", [0]]], 0),
        ("dimension too big", [["a", [m + 1]]], 0),
        ("three dimensions", [["a", [1, 1, 1]]], 0),
        ("no dimensions", [["a", []]], 0),
    ]
    out = []
    for name, lay, salt in lays:
        size, err = run(T.expected_size, tuple((n, tuple(s)) for n, s in lay), salt)
        out.append({"name": name, "layout": lay, "salt": salt,
                    "expect": err or {"size": str(size)}})
    return out


def encode_clean_cases() -> list:
    out = []
    for name, blocked_salts in (("nothing blocked", []), ("salt 0 blocked", [0]), ("salts 0 to 9 blocked", list(range(10))),
                                ("salts 0, 1 and 3 blocked", [0, 1, 3])):
        blocked = {json.dumps(hashlib.sha256(T.encode(tensors_in(REF), salt=s)).hexdigest()).encode("ascii")
                   for s in blocked_salts}
        seen: list[bytes] = []

        def is_blocked(d: bytes, blocked=blocked, seen=seen) -> bool:
            seen.append(d)
            return d in blocked

        data, salt = T.encode_clean(tensors_in(REF), is_blocked)
        out.append({"name": name, "tensors": REF, "blocked": sorted(b.decode() for b in blocked),
                    "expect": {"salt": salt, "file_sha256": hashlib.sha256(data).hexdigest(),
                               "asked": [d.decode() for d in seen]}})
    _, err = run(T.encode_clean, tensors_in(REF), lambda d: True)
    out.append({"name": "every salt blocked", "tensors": REF, "blocked": "all", "expect": err})
    return out


def all_finite_cases() -> list:
    S = SPECIAL
    sets = [("finite", REF), ("empty set", []),
            ("subnormals, signed zero and the largest value", [["a", [4], [S["min_subnormal"], S["max_subnormal"],
                                                                         S["negzero"], S["negmax"]]]]),
            ("inf in the last tensor", REF + [["z", [1], [S["inf"]]]]), ("negative inf", [["a", [1], [S["neginf"]]]]),
            ("quiet nan", [["a", [2], [S["one"], S["qnan"]]]]), ("signalling nan", [["a", [1], [S["snan"]]]])]
    return [{"name": name, "tensors": spec, "expect": {"all_finite": T.all_finite(tensors_in(spec))}}
            for name, spec in sets]


def tensorfile_vectors(g: Gen) -> dict:
    return {"constants": {"MAX_BYTES": T.MAX_BYTES, "MAX_TENSORS": T.MAX_TENSORS},
            "encode": encode_cases(g), "decode": decode_cases(g), "layout": layout_cases(),
            "expected_size": expected_size_cases(), "encode_clean": encode_clean_cases(),
            "all_finite": all_finite_cases()}


# ---------------------------------------------------------------- tokens.json

def _sets_out(sets: dict) -> list:
    return [[name, [[ex.id, ex.label, list(ex.tokens)] for ex in exs]] for name, exs in sets.items()]


def _sets_in(spec: list) -> dict:
    return {name: tuple(T.Example(i, lab, tuple(toks)) for i, lab, toks in exs) for name, exs in spec}


def token_vectors() -> dict:
    u32 = 2 ** 32 - 1
    base = [["train", [[0, 1, [5, 6]], [3, 0, [7]]]], ["heldout", [[1, 2, [9, 9, 9]]]]]
    valid = [
        ("reference sets of the Python tests", base, 0),
        ("no sets", [], 0),
        ("every set, salt 4095", [[n, [[i, i, [i]]]] for i, n in enumerate(T.SETS)], 4095),
        ("empty set", [["probe", []]], 3),
        ("largest values", [["canary", [[u32 - 1, 65535, [u32, 0]], [u32, 0, [u32]]]]], 0),
        ("longest sequence", [["regress", [[7, 1, [i * 977 % (u32 + 1) for i in range(T.MAX_SEQ)]]]]], 0),
    ]
    enc = []
    for name, spec, salt in valid:
        data = T.encode_tokens(_sets_in(spec), salt=salt)
        enc.append({"name": name, "sets": spec, "salt": salt, "expect": {"file": data.hex()}})
    refused = [
        ("ids not ascending", [["train", [[2, 0, [1]], [1, 0, [1]]]]], 0),
        ("duplicate id", [["train", [[1, 0, [1]], [1, 0, [1]]]]], 0),
        ("empty sequence", [["train", [[0, 0, []]]]], 0),
        ("sequence too long", [["train", [[0, 0, [1] * (T.MAX_SEQ + 1)]]]], 0),
        ("salt 4096", base, 4096),
        ("unknown set name", [["secret", [[0, 0, [1]]]]], 0),
        ("unknown set name after a known one", [["train", [[0, 0, [1]]]], ["secret", [[0, 0, [1]]]]], 0),
        ("id above u32", [["train", [[u32 + 1, 0, [1]]]]], 0),
        ("label above 65535", [["train", [[0, 65536, [1]]]]], 0),
        ("token above u32", [["train", [[0, 0, [1, u32 + 1]]]]], 0),
    ]
    for name, spec, salt in refused:
        _, err = run(T.encode_tokens, _sets_in(spec), salt=salt)
        enc.append({"name": name, "sets": spec, "salt": salt, "expect": err})

    good = T.encode_tokens(_sets_in(base))
    hl = struct.unpack("<I", good[4:8])[0]
    head, rest = good[8:8 + hl], good[8 + hl:]
    tok = lambda header, body=rest: _file(header, body, magic=b"HTK1")  # noqa: E731
    one = struct.pack("<IHHI", 0, 0, 1, 1)
    bad = {
        "wrong magic": b"HTK2" + good[4:],
        "tensor magic": b"HDT1" + good[4:],
        "trailing byte": good + b"\0",
        "truncated": good[:-1],
        "header not canonical": tok(head.replace(b'"salt":0,', b'"salt": 0,')),
        "unknown set": tok(head.replace(b'"heldout"', b'"secret"')),
        "sets out of order": tok(b'{"salt":0,"sets":[["heldout",1],["train",2]]}'),
        "set repeated": tok(b'{"salt":0,"sets":[["train",1],["train",1]]}', one + one),
        "six sets": tok(b'{"salt":0,"sets":[["train",0],["probe",0],["canary",0],["regress",0],["heldout",0],'
                        b'["train",0]]}', b""),
        "salt out of range": tok(head.replace(b'"salt":0', b'"salt":5000')),
        "extra key": tok(b'{"salt":0,"sets":[],"x":1}', b""),
        "sets not a list": tok(b'{"salt":0,"sets":{}}', b""),
        "set entry of one": tok(b'{"salt":0,"sets":[["train"]]}', b""),
        "set name not a string": tok(b'{"salt":0,"sets":[[1,0]]}', b""),
        "count negative": tok(b'{"salt":0,"sets":[["train",-1]]}', b""),
        "count true": tok(b'{"salt":0,"sets":[["train",true]]}', one),
        "count float": tok(b'{"salt":0,"sets":[["train",1.0]]}', one),
        "count of 30 digits": tok(b'{"salt":0,"sets":[["train",' + b"9" * 30 + b"]]}", one),
        "ids not ascending": tok(b'{"salt":0,"sets":[["train",2]]}',
                                 struct.pack("<IHHI", 5, 0, 1, 1) + struct.pack("<IHHI", 2, 0, 1, 1)),
        "zero length example": tok(b'{"salt":0,"sets":[["train",1]]}', struct.pack("<IHH", 0, 0, 0)),
        "example longer than MAX_SEQ": tok(b'{"salt":0,"sets":[["train",1]]}',
                                           struct.pack("<IHH", 0, 0, T.MAX_SEQ + 1) + b"\0" * 4 * (T.MAX_SEQ + 1)),
        "length past end": tok(b'{"salt":0,"sets":[["train",1]]}', struct.pack("<IHHI", 0, 0, 3, 1)),
        "truncated example head": tok(b'{"salt":0,"sets":[["train",1]]}', b"\0" * 7),
        "empty set, no body": tok(b'{"salt":0,"sets":[["train",0]]}', b""),
    }
    dec = []
    for name, data in bad.items():
        result, err = run(T.decode_tokens, data)
        expect = err or {"salt": result[1], "sets": _sets_out(result[0])}
        dec.append({"name": name, "file": data.hex(), "expect": expect})
    for case in enc:
        if "file" in case["expect"]:
            sets, salt = T.decode_tokens(bytes.fromhex(case["expect"]["file"]))
            dec.append({"name": "round trip: " + case["name"], "file": case["expect"]["file"],
                        "expect": {"salt": salt, "sets": _sets_out(sets)}})
    return {"constants": {"MAX_SEQ": T.MAX_SEQ, "SETS": list(T.SETS)}, "encode": enc, "decode": dec,
            "select": select_cases()}


def select_cases() -> list:
    examples = [[0, 1, [5, 6]], [3, 0, [7]], [9, 2, [1, 2, 3]]]
    exs = _sets_in([["train", examples]])["train"]
    out = []
    for name, positions in (("in order", [0, 1, 2]), ("reordered with a repeat", [2, 0, 2]), ("none", []),
                            ("one past the end", [0, 3]), ("far past the end", [7, 0])):
        result, err = run(T.select, exs, positions)
        expect = err or {"examples": [[ex.id, ex.label, list(ex.tokens)] for ex in result]}
        out.append({"name": name, "examples": examples, "positions": positions, "expect": expect})
    return out


# ---------------------------------------------------------------- floats.json

def _f64_specials() -> list[str]:
    vals = [0.0, -0.0, 1.0, -1.0, 0.1, 1 / 3, math.inf, -math.inf, 3.4028234663852886e38,
            3.4028235677973362e38, 3.4028235677973366e38, 1e39, -1e39, 1e-45, 7e-46, 1.401298464324817e-45,
            1.1754942106924411e-38, 2.0 ** -150, 2.0 ** -149 * 1.5, 1 + 2 ** -24, 1 + 2 ** -24 + 2 ** -52,
            1 + 3 * 2 ** -24, 5e-324, 1.7976931348623157e308]
    bits = [f64_bits(v) for v in vals]
    bits += ["7ff8000000000000", "fff8000000000000", "7ff0000000000001", "fff0000000000001",
             "7ff0c00000000001", "7ffff86789abcdef", "7ff00000e0000000"]
    return bits


def fl32_cases(g: Gen) -> list:
    out = []
    inputs = _f64_specials() + [f64_bits(g.rng.getrandbits(53) / 2 ** g.rng.randrange(0, 80)) for _ in range(40)]
    for bits in inputs:
        r, err = run(ag.fl32, f64_of(bits))
        out.append({"x": bits, "expect": err or {"f32": f32_bits(r)}})
    return out


def to_e6_cases(g: Gen) -> list:
    vals = [0.0, -0.0, 0.5e-6, 1.5e-6, 2.5e-6, -2.5e-6, 0.1234565, 1.0, -1.0, 1 / 3, 9.2e12, 9.3e12, -9.3e12,
            9223372036854.775, 9223372036854.7758, 1e300, math.inf, -math.inf, math.nan]
    vals += [g.rng.getrandbits(40) / 2 ** 20 for _ in range(10)]
    out = []
    for v in vals:
        r, err = run(ag.to_e6, v)
        out.append({"x": f64_bits(v), "expect": err or {"int": str(r)}})
    return out


def fsum_cases(g: Gen) -> list:
    lists = [[], [0.0], [-0.0], [0.0, -0.0], [-0.0, -0.0], [1e-16, 1.0, 1e16], [1e100, 1.0, -1e100, 1e-100],
             [1.0, 2.0 ** -53, 2.0 ** -106], [2.0 ** 53, 1.0, 2.0 ** -53], [math.inf, 1.0], [math.inf, -math.inf],
             [math.nan, 1.0], [math.inf, math.nan], [1e308, 1e308], [1e308, 1e308, -1e308], [-math.inf, 5.0],
             [0.1] * 10, [1e16, 1.0, 1e-16, -1e16]]
    for _ in range(30):
        n = g.rng.randrange(1, 40)
        lists.append([(g.rng.getrandbits(53) - 2 ** 52) * 2.0 ** g.rng.randrange(-60, 60) for _ in range(n)])
    out = []
    for xs in lists:
        r, err = run(math.fsum, xs)
        out.append({"xs": [f64_bits(x) for x in xs], "expect": err or {"f64": f64_out(r)}})
    return out


SYMBOLS = {"Z": -0.0, "z": 0.0, "1": 1.0, "2": 2.0, "n": f64_of("7ff8000000000001"), "m": f64_of("7ff8000000000002")}


def _symbol(x: float) -> str:
    for s, v in SYMBOLS.items():
        if struct.pack(">d", v) == struct.pack(">d", x):
            return s
    raise AssertionError(x)


def sort_cases(g: Gen) -> list:
    """`sorted()` of float lists, NaNs included. A NaN compares false both ways, so the result depends on CPython's
    run detection and binary insertion sort; each symbol is one distinguishable float (see SYMBOLS)."""
    import itertools
    lists = ["".join(p) for n in range(1, 5) for p in itertools.product(SYMBOLS, repeat=n)]
    for _ in range(3000):
        lists.append("".join(g.rng.choice(list(SYMBOLS)) for _ in range(g.rng.randrange(5, 64))))
    return [[s, "".join(_symbol(x) for x in sorted(SYMBOLS[c] for c in s))] for s in lists]


def float_vectors(g: Gen) -> dict:
    return {"symbols": {k: f64_bits(v) for k, v in SYMBOLS.items()},
            "fl32": fl32_cases(g), "to_e6": to_e6_cases(g), "fsum": fsum_cases(g), "sort": sort_cases(g)}


# ---------------------------------------------------------------- aggregate.json

def _t(*bits: str, name: str = "t") -> list:
    return [[name, [len(bits)], list(bits)]]


def _agg_case(name: str, fn, args: dict, call) -> dict:
    result, err = run(call)
    return {"name": name, **args, "expect": err or fn(result)}


def sub_cases(g: Gen) -> list:
    S = SPECIAL
    lay = [("a", (2, 3)), ("b", (5,))]
    pairs = [("random", g.tensors(lay), g.tensors(lay)), ("random wide", g.tensors(lay, "wide"), g.tensors(lay, "wide")),
             ("specials", _t(*SPECIAL.values()), _t(*reversed(list(SPECIAL.values())))),
             ("inf minus inf", _t(S["inf"]), _t(S["inf"])),
             ("zero minus zero", _t(S["zero"], S["negzero"]), _t(S["zero"], S["zero"])),
             ("overflow", _t(S["max"]), _t(S["negmax"])),
             ("shapes differ", _t("00000000", "00000000"), [["t", [1, 2], ["00000000", "00000000"]]]),
             ("names differ", _t("00000000"), _t("00000000", name="u")),
             ("lengths differ", _t("00000000"), _t("00000000", "00000000"))]
    return [_agg_case(n, lambda r: {"tensors": tensors_out(r, nan_free=True)}, {"after": a, "before": b},
                      lambda a=a, b=b: ag.sub(tensors_in(a), tensors_in(b))) for n, a, b in pairs]


def norm_cases(g: Gen) -> list:
    S = SPECIAL
    ins = [("random", g.tensors([("b", (3, 4)), ("a", (5,))])), ("wide", g.tensors([("w", (64,))], "wide")),
           ("zeros", _t("00000000", "80000000")), ("empty", []), ("max values", _t(S["max"], S["negmax"], S["max"])),
           ("subnormals", _t(S["min_subnormal"], S["max_subnormal"])), ("inf", _t(S["one"], S["neginf"])),
           ("nan", _t(S["qnan"], S["one"])), ("nan and inf", _t(S["inf"], S["qnan"])), ("3-4-5", _t("40400000", "40800000"))]
    return [_agg_case(n, lambda r: {"f64": f64_out(r)}, {"tensors": t}, lambda t=t: ag.norm(tensors_in(t)))
            for n, t in ins]


def cosine_cases(g: Gen) -> list:
    S = SPECIAL
    lay = [("a", (4, 4)), ("b", (3,))]
    a = g.tensors(lay)
    pairs = [("random", a, g.tensors(lay)), ("same", a, a), ("wide", g.tensors(lay, "wide"), g.tensors(lay, "wide")),
             ("orthogonal with signed zeros", _t(S["one"], S["zero"]), _t(S["zero"], "bf800000")),
             ("opposite", _t("3f800000", "40000000"), _t("bf800000", "c0000000")),
             ("first zero", _t(S["zero"], S["negzero"]), _t(S["one"], S["one"])),
             ("second zero", _t(S["one"], S["one"]), _t(S["zero"], S["zero"])),
             ("cancellation", _t("5e800000", "3f800000", "de800000"), _t("3f800000", "3f800000", "3f800000")),
             ("inf", _t(S["inf"], S["one"]), _t(S["one"], S["one"])),
             ("inf plus minus inf in the dot product", _t(S["inf"], S["inf"]), _t(S["one"], "bf800000")),
             ("nan", _t(S["qnan"], S["one"]), _t(S["one"], S["one"])),
             ("layouts differ", _t(S["one"]), _t(S["one"], name="u"))]
    return [_agg_case(n, lambda r: {"f64": f64_out(r)}, {"a": a_, "b": b_},
                      lambda a_=a_, b_=b_: ag.cosine(tensors_in(a_), tensors_in(b_))) for n, a_, b_ in pairs]


def clip_cases(g: Gen) -> list:
    nan, inf = f64_bits(math.nan), f64_bits(math.inf)
    lists = [([], 2000), ([1.0, 1.0, 10.0], 2000), ([1.0, 1.0, 10.0], 0), ([0.0, 1.0, 1.0], 2000),
             ([3.0, 1.0], 500), ([5.0], 1000), ([1.0, 2.0, 3.0, 4.0], 1), ([1e-300, 1e300], 1_000_000)]
    lists += [([g.rng.getrandbits(30) / 2 ** g.rng.randrange(0, 30) for _ in range(g.rng.randrange(1, 9))],
               g.rng.choice([1, 999, 2000, 3500, 1_000_000])) for _ in range(12)]
    cases = [{"norms": [f64_bits(x) for x in xs], "clip_milli": c} for xs, c in lists]
    cases += [{"norms": [nan, f64_bits(1.0), f64_bits(2.0)], "clip_milli": 2000},
              {"norms": [f64_bits(1.0), nan, f64_bits(2.0), f64_bits(4.0)], "clip_milli": 2000},
              {"norms": [inf, f64_bits(1.0), f64_bits(2.0)], "clip_milli": 2000},
              {"norms": [inf, inf], "clip_milli": 2000}, {"norms": [inf, f64_bits(0.0)], "clip_milli": 2000}]
    for c in cases:
        r, err = run(ag.clip_factors, [f64_of(b) for b in c["norms"]], c["clip_milli"])
        c["expect"] = err or {"factors": [f64_out(x) for x in r]}
    return cases


def scale_cases(g: Gen) -> list:
    S = SPECIAL
    t = g.tensors([("a", (2, 2)), ("b", (3,))])
    fs = [("identity", t, 1.0), ("half", t, 0.5), ("zero", t, 0.0), ("third", t, 1 / 3), ("negative", t, -0.75),
          ("specials by a third", _t(*SPECIAL.values()), 1 / 3), ("overflow", _t(S["max"]), 2.0),
          ("nan factor", t, math.nan)]
    cases = [_agg_case(n, lambda r: {"tensors": tensors_out(r, nan_free=True)}, {"tensors": x, "f": f64_bits(f)},
                       lambda x=x, f=f: ag.scale(tensors_in(x), f)) for n, x, f in fs]
    # A factor of exactly 1 returns the input untouched, so even NaN payloads keep their bits.
    x = _t(S["snan"], S["qnan_payload"])
    cases.append(_agg_case("identity keeps NaN bits", lambda r: {"tensors": tensors_out(r)},
                           {"tensors": x, "f": f64_bits(1.0)}, lambda: ag.scale(tensors_in(x), 1.0)))
    return cases


def _deltas(g: Gen, k: int, lay, kind="small") -> list:
    return [g.tensors(lay, kind) for _ in range(k)]


def mean_median_cases(g: Gen, fn) -> list:
    S = SPECIAL
    lay = [("a", (3, 3)), ("b", (2,))]
    sets = [(f"{k} random", _deltas(g, k, lay)) for k in range(1, 9)]
    sets += [("4 wide", _deltas(g, 4, lay, "wide")), ("none", []),
             ("signed zeros", [_t(S["negzero"], S["zero"]), _t(S["negzero"], S["negzero"]), _t(S["zero"], S["negzero"])]),
             ("with nan", [_t(S["qnan"], S["one"]), _t(S["one"], S["qnan"]), _t("40000000", "40000000")]),
             ("with inf", [_t(S["inf"], S["inf"]), _t(S["neginf"], S["one"])]),
             ("max values", [_t(S["max"]), _t(S["max"])]),
             ("layouts differ", [_t(S["one"]), _t(S["one"], S["one"])]),
             ("odd count", [_t("40400000"), _t("3f800000"), _t("40000000")]),
             ("10 with nan", [_t(g.small() if i % 3 else S["qnan"]) for i in range(10)]),
             ("63 with nan", [_t(S["qnan"] if i in (5, 30) else g.small()) for i in range(63)]),
             ("70 without nan", [_t(g.small()) for _ in range(70)])]
    return [_agg_case(n, lambda r: {"tensors": tensors_out(r, nan_free=True)}, {"deltas": ds},
                      lambda ds=ds: fn([tensors_in(d) for d in ds])) for n, ds in sets]


def median_long_nan_cases(g: Gen) -> list:
    """Inputs only: `median` of 64 or more deltas with a NaN in a column. Python's result depends on CPython's
    merge sort; Rust refuses these (see the module docstring), so no expected value is written."""
    S = SPECIAL
    sets = [("64 with nan", [_t(g.small(), S["qnan"] if i == 63 else g.small()) for i in range(64)]),
            ("70 with nan", [_t(S["qnan"] if i in (3, 40) else g.small()) for i in range(70)])]
    return [{"name": n, "deltas": ds} for n, ds in sets]


def outer_cases(g: Gen) -> list:
    S = SPECIAL
    lay = [("a", (2, 3)), ("b", (4,))]
    out = []
    params = [("nesterov", 700, 900), ("sgd", 700, 900), ("nesterov", 1, 0), ("nesterov", 1_000_000, 1_000_000),
              ("sgd", 0, 0), ("adam", 700, 900)]
    for opt, lr, mu in params:
        th, v, d = g.tensors(lay), g.tensors(lay), g.tensors(lay)
        out.append((f"{opt} lr {lr} mu {mu}", th, v, d, opt, lr, mu))
    out += [("python test vector", _t("00000000", "3f800000"), _t("00000000", "00000000"), _t("3f800000", "bf000000"),
             "nesterov", 700, 900),
            ("overflow", _t(S["max"]), _t(S["zero"]), _t(S["max"]), "nesterov", 1000, 0),
            ("velocity overflow", _t(S["zero"]), _t(S["max"]), _t(S["max"]), "nesterov", 1000, 1000),
            ("inf theta", _t(S["inf"]), _t(S["zero"]), _t(S["one"]), "nesterov", 700, 900),
            ("nan delta", _t(S["one"]), _t(S["zero"]), _t(S["qnan"]), "sgd", 700, 900),
            ("layouts differ", _t(S["one"]), _t(S["one"]), _t(S["one"], name="u"), "sgd", 700, 900)]
    cases = []
    for name, th, v, d, opt, lr, mu in out:
        def fmt(r):
            return {"theta": tensors_out(r[0], nan_free=True), "velocity": tensors_out(r[1], nan_free=True)}
        cases.append(_agg_case(name, fmt, {"theta": th, "velocity": v, "delta_bar": d, "outer_opt": opt,
                                           "lr_milli": lr, "mu_milli": mu},
                               lambda th=th, v=v, d=d, opt=opt, lr=lr, mu=mu: ag.outer_step(
                                   tensors_in(th), tensors_in(v), tensors_in(d), outer_opt=opt, lr_milli=lr,
                                   mu_milli=mu)))
    return cases


MANIFESTS = {
    "default": dict(clip_milli=2000, aggregator="mean", outer_opt="nesterov", outer_lr_milli=700, outer_mu_milli=900),
    "median sgd": dict(clip_milli=2000, aggregator="median", outer_opt="sgd", outer_lr_milli=1000, outer_mu_milli=0),
    "no clip": dict(clip_milli=0, aggregator="mean", outer_opt="nesterov", outer_lr_milli=500, outer_mu_milli=500),
    "tight clip median": dict(clip_milli=500, aggregator="median", outer_opt="nesterov", outer_lr_milli=700,
                              outer_mu_milli=900),
}


def _round_out(r) -> dict:
    th, v, info = r
    return {"theta": tensors_out(th, nan_free=True), "velocity": tensors_out(v, nan_free=True),
            "info": {k: [str(x) for x in vs] for k, vs in info.items()}}


def round_cases(g: Gen) -> list:
    S = SPECIAL
    lay = [("l0.q_proj.b", (4, 4)), ("l0.v_proj.b", (6,))]
    cases = []
    for mname, m in MANIFESTS.items():
        for slots in ([0], [2, 0, 1], list(range(8)), [7, 3]):
            th, v = g.tensors(lay), g.tensors(lay)
            deltas = {s: g.tensors(lay) for s in slots}
            cases.append((f"{mname}, slots {slots}", th, v, deltas, mname))
    one = _t(S["one"], S["one"])
    cases += [("no deltas", one, one, {}, "default"),
              ("zero delta", one, one, {0: _t(S["zero"], S["zero"]), 1: one}, "default"),
              ("inf in a delta", one, one, {0: _t(S["inf"], S["one"]), 1: one}, "default"),
              ("nan in a delta", one, one, {0: _t(S["qnan"], S["one"]), 1: one}, "default"),
              ("nan in theta", _t(S["qnan"], S["one"]), one, {0: one}, "default"),
              ("overflow in the outer step", _t(S["max"], S["max"]), one, {0: _t(S["max"], S["max"])}, "median sgd"),
              ("layouts differ", one, one, {0: one, 1: _t(S["one"])}, "default")]
    out = []
    for name, th, v, deltas, mname in cases:
        m = SimpleNamespace(**MANIFESTS[mname])
        out.append(_agg_case(name, _round_out, {"theta": th, "velocity": v,
                                               "deltas_by_slot": [[s, d] for s, d in deltas.items()],
                                               "manifest": mname},
                             lambda th=th, v=v, deltas=deltas, m=m: ag.aggregate_round(
                                 tensors_in(th), tensors_in(v), {s: tensors_in(d) for s, d in deltas.items()}, m)))
    return out


def aggregate_vectors(g: Gen) -> dict:
    return {"manifests": MANIFESTS, "sub": sub_cases(g), "norm": norm_cases(g), "cosine": cosine_cases(g),
            "clip_factors": clip_cases(g), "scale": scale_cases(g),
            "mean": mean_median_cases(g, ag.mean), "median": mean_median_cases(g, ag.median),
            "outer_step": outer_cases(g), "aggregate_round": round_cases(g),
            "median_long_nan": median_long_nan_cases(g)}


# ---------------------------------------------------------------- digests.json

def pattern(n: int) -> bytes:
    """The test pattern the Rust side rebuilds: byte i is i % 251."""
    return bytes(i % 251 for i in range(n))


def digest_vectors(g: Gen) -> dict:
    S = transfer.SLICE
    content = [{"data": d.hex(), "sha256": hashlib.sha256(d).hexdigest()}
               for d in (b"", b"abc", b"\0" * 64, T.encode(tensors_in(REF)))]
    sizes = [0, 1, S - 1, S, S + 1, 2 * S + 5, 3 * S]
    slices = [{"size": n, "expect": [list(x) for x in transfer.slices(n)]} for n in sizes]
    slices.append({"size": 10 * 2 ** 30 + 7, "expect_count": len(transfer.slices(10 * 2 ** 30 + 7)),
                   "expect_last": list(transfer.slices(10 * 2 ** 30 + 7)[-1])})
    slice_digests = [{"pattern_len": n, "expect": [hashlib.sha256(pattern(n)[o:o + ln]).hexdigest()
                                                   for o, ln in transfer.slices(n)]} for n in sizes]
    lay = [("q", (2, 2)), ("v", (3,))]
    deltas = {s: tensors_in(g.tensors(lay)) for s in (5, 0, 7)}
    bundle = ck.bundle_encode(deltas)
    bundle_cases = [{"name": "three slots", "deltas_by_slot": [[s, tensors_out(d)] for s, d in deltas.items()],
                     "expect": {"tensors": tensors_out(bundle),
                                "file_sha256": hashlib.sha256(T.encode(bundle)).hexdigest()}}]
    for name, slot in (("slot 8", 8), ("slot -1", -1)):
        _, err = run(ck.bundle_encode, {slot: tensors_in(_t("3f800000"))})
        bundle_cases.append({"name": name, "deltas_by_slot": [[slot, _t("3f800000")]], "expect": err})
    decode_cases = []
    for name, names in (("valid", ["s0/a", "s0/b", "s7/a"]), ("slot 8", ["s8/a"]),
                        ("leading zero", ["s01/a"]), ("no slash", ["s1"]), ("empty rest", ["s1/"]),
                        ("no s", ["1/a"]), ("nested slash", ["s3/a/b"]), ("slot 10", ["s10/a"])):
        spec = [[n, [1], ["3f800000"]] for n in names]
        result, err = run(ck.bundle_decode, tensors_in(spec))
        expect = err or {"slots": [[s, tensors_out(d)] for s, d in result.items()]}
        decode_cases.append({"name": name, "tensors": spec, "expect": expect})
    return {"constants": {"SLICE_BYTES": S}, "content_hash": content, "slices": slices,
            "slice_digests": slice_digests, "bundle_encode": bundle_cases, "bundle_decode": decode_cases,
            "recompute": recompute_cases(g), "zero_file": zero_file_cases()}


def recompute_cases(g: Gen) -> list:
    """The arithmetic half of `checkpoints.recompute`: aggregate a round, encode with the stored salts, hash."""
    out = []
    lay = [("l0.q_proj.b", (8, 8))]
    for mname, salts in (("default", (0, 0)), ("median sgd", (3, 4095)), ("no clip", (17, 1))):
        th, v = g.tensors(lay), g.tensors(lay)
        deltas = {s: g.tensors(lay) for s in (2, 0, 1)}
        new_th, new_v, _ = ag.aggregate_round(tensors_in(th), tensors_in(v),
                                              {s: tensors_in(d) for s, d in deltas.items()},
                                              SimpleNamespace(**MANIFESTS[mname]))
        out.append({"manifest": mname, "theta": th, "velocity": v,
                    "deltas_by_slot": [[s, d] for s, d in deltas.items()], "state_salt": salts[0],
                    "momentum_salt": salts[1],
                    "expect": {"state": hashlib.sha256(T.encode(new_th, salt=salts[0])).hexdigest(),
                               "momentum": hashlib.sha256(T.encode(new_v, salt=salts[1])).hexdigest()}})
    return out


def zero_file_cases() -> list:
    """`_genesis_ok`'s per-file rule: the bytes equal `encode(zeros_like(layout(raw)), salt)`."""
    def rule(raw: bytes) -> dict:
        try:
            lay, salt = T.layout(raw), T.decode(raw)[1]
        except T.TensorFileError as e:
            return refusal(e)
        return {"zero": raw == T.encode(T.zeros_like(lay), salt=salt)}
    zero = T.encode(T.zeros_like((("a", (2, 3)), ("b", (1,)))), salt=5)
    neg = T.encode({"a": ((1,), arr_of(["80000000"]))})
    files = {"zeros, salt 5": zero, "negative zero": neg, "one": T.encode({"a": ((1,), arr_of(["3f800000"]))}),
             "empty": T.encode({}), "malformed": zero[:-1]}
    return [{"name": n, "file": d.hex(), "expect": rule(d)} for n, d in files.items()]


# ---------------------------------------------------------------- driver

def build() -> dict[str, str]:
    g = Gen(SEED)
    files = {"tensorfile.json": tensorfile_vectors(g), "tokens.json": token_vectors(),
             "floats.json": float_vectors(g), "aggregate.json": aggregate_vectors(g),
             "digests.json": digest_vectors(g)}
    head = {"generator": "tests/gen_dacp_vectors.py", "python": "3.13", "seed": SEED}
    return {name: dump({"about": head, **body}) for name, body in files.items()}


def dump(doc: dict) -> str:
    """JSON with one top-level key per line and one vector per line, so a diff shows which vectors changed."""
    lines = ["{"]
    for i, key in enumerate(sorted(doc)):
        value, comma = doc[key], "," if i < len(doc) - 1 else ""
        if isinstance(value, list) and value:
            items = ",\n".join("  " + json.dumps(v, sort_keys=True, separators=(",", ":")) for v in value)
            lines.append(f" {json.dumps(key)}: [\n{items}\n ]{comma}")
        else:
            lines.append(f" {json.dumps(key)}: {json.dumps(value, sort_keys=True, separators=(',', ':'))}{comma}")
    lines.append("}")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="compare with the committed files; write nothing")
    args = parser.parse_args(argv)
    if sys.version_info[:2] != (3, 13) or sys.get_int_max_str_digits() != 4300:
        print("gen_dacp_vectors: needs CPython 3.13 with the default 4300-digit integer limit", file=sys.stderr)
        return 2
    built = build()
    if args.check:
        stale = [n for n, text in built.items()
                 if not (OUT / n).is_file() or (OUT / n).read_text(encoding="utf-8") != text]
        extra = sorted(p.name for p in OUT.glob("*.json") if p.name not in built) if OUT.is_dir() else []
        for n in stale + extra:
            print(f"gen_dacp_vectors: {n} is not current", file=sys.stderr)
        if not stale and not extra:
            print(f"gen_dacp_vectors: {len(built)} files current")
        return 1 if stale or extra else 0
    OUT.mkdir(parents=True, exist_ok=True)
    for n, text in built.items():
        (OUT / n).write_text(text, encoding="utf-8", newline="\n")
    print(f"gen_dacp_vectors: wrote {len(built)} files to {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
