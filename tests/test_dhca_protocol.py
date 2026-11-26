"""W4.1: DHCA wire messages, strict codec, slice framing, control-message labels (DHCA v2 sections 4-5)."""
from __future__ import annotations

import ast
import hashlib
import inspect
import json
import sqlite3
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from hera.dhca import protocol as P
from hera.privacy.labels import LabelStore
from hera.types import Label, RepoClass

SRC = Path(__file__).resolve().parents[1] / "src" / "hera" / "dhca"
JOB = "0f8e2a1c-3b4d-4e5f-8a9b-0c1d2e3f4a5b"
TASK = "1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"
H1 = hashlib.sha256(b"invented job spec").hexdigest()
H2 = hashlib.sha256(b"invented output").hexdigest()
NONCE = "ab" * 32
BODY = b"invented slice bytes"
BODY_H = hashlib.sha256(BODY).hexdigest()


def samples() -> dict[str, P._Message]:
    return {
        "probe": P.ProbeRequest(worker_id="pc-1"),
        "probe/reply": P.ProbeReply(
            worker_id="pc-1", schema_version=1, protocol_version=1, worker_program_version="0.4.1",
            probe_time_ms=1_700_000_000_000, probe_hash="cd" * 32, os="linux", arch="x86_64",
            sandbox_mechanism="bwrap", sandbox_ok=True, cpu_cores=16, total_ram_bytes=32 * 2 ** 30,
            free_ram_bytes_at_probe=20 * 2 ** 30, backends=("cuda", "cpu"),
            gpus=(P.GpuInfo(vendor="nvidia", vram_bytes=12 * 2 ** 30, unified_memory=False),),
            runtimes=(P.RuntimeInfo(name="llama.cpp", version="b4321"),), mode="jobs",
            max_concurrent=1, power_class="desktop"),
        "offer": P.OfferRequest(job_id=JOB, task_id=TASK, worker_id="pc-1", epoch=3, lease_nonce=NONCE,
                                attempt_no=1, ttl_ms=90_000, job_spec_hash=H1),
        "offer/reply": P.OfferReply(job_id=JOB, epoch=3, status="refused", reason="stale_epoch"),
        "poll": P.PollRequest(job_id=JOB, epoch=3, lease_nonce=NONCE),
        "poll/reply": P.PollReply(job_id=JOB, epoch=3, status="running", reason="none"),
        "result": P.ResultRequest(job_id=JOB, epoch=3, lease_nonce=NONCE),
        "result/reply": P.ResultReply(job_id=JOB, epoch=3, status="ok", exit_code=0,
                                      output_manifest_hash=H2, outputs=(P.OutputEntry(hash=H2, size=7),)),
        "release": P.ReleaseRequest(job_id=JOB, epoch=3, lease_nonce=NONCE, reason="accepted"),
        "release/reply": P.ReleaseReply(job_id=JOB, epoch=3, released=True),
        "blob/has": P.BlobHasRequest(hash=H1),
        "blob/has/reply": P.BlobHasReply(hash=H1, present=False, size=0, committed=P.SLICE_BYTES),
        "blob/put": P.BlobPutRequest(hash=H1, offset=P.SLICE_BYTES, length=len(BODY), slice_sha256=BODY_H),
        "blob/put/reply": P.BlobPutReply(hash=H1, status="bad_offset", committed=0),
        "blob/get": P.BlobGetRequest(hash=H2, offset=0, length=P.SLICE_BYTES),
        "blob/get/reply": P.BlobGetReply(hash=H2, offset=0, length=len(BODY), status="ok", slice_sha256=BODY_H),
    }


def test_all_eight_message_kinds_have_request_and_reply():
    assert P.REQUEST_KINDS == {"probe", "offer", "poll", "result", "release", "blob/has", "blob/put", "blob/get"}
    assert set(P.MESSAGES) == P.REQUEST_KINDS | {k + "/reply" for k in P.REQUEST_KINDS}
    assert set(samples()) == set(P.MESSAGES)


@pytest.mark.parametrize("kind", sorted(P.MESSAGES))
def test_round_trip_is_canonical(kind):
    msg = samples()[kind]
    data = P.encode(msg)
    assert P.decode(data) == msg
    obj = json.loads(data)
    assert data == json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()
    assert obj["kind"] == kind and obj["v"] == P.PROTOCOL_VERSION
    assert P.encode(P.decode(data)) == data


def _mutate(kind: str, fn) -> bytes:
    obj = json.loads(P.encode(samples()[kind]))
    fn(obj)
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()


BAD = {
    "unknown field": _mutate("offer", lambda o: o.update(note="x")),
    "unknown nested field": _mutate("result/reply", lambda o: o["outputs"][0].update(path="a.txt")),
    "missing field": _mutate("offer", lambda o: o.pop("ttl_ms")),
    "missing list field": _mutate("result/reply", lambda o: o.pop("outputs")),
    "string for int": _mutate("offer", lambda o: o.update(epoch="3")),
    "bool for int": _mutate("offer", lambda o: o.update(epoch=True)),
    "float for int": b'{"epoch":3.0,"job_id":"%s","kind":"poll","lease_nonce":"%s","v":1}' % (
        JOB.encode(), NONCE.encode()),
    "int for bool": _mutate("release/reply", lambda o: o.update(released=1)),
    "list for string": _mutate("blob/has", lambda o: o.update(hash=[H1])),
    "null for required": _mutate("blob/has", lambda o: o.update(hash=None)),
    "explicit null optional": _mutate("probe/reply", lambda o: o.update(disk_free_bytes=None)),
    "free string in enum": _mutate("release", lambda o: o.update(reason="user said so")),
    "free string as worker id": _mutate("probe", lambda o: o.update(worker_id="see /etc/passwd")),
    "free string as hash": _mutate("blob/has", lambda o: o.update(hash="password=hunter2")),
    "free string as version": _mutate("probe/reply", lambda o: o.update(worker_program_version="1.0 beta")),
    "free string in nested enum": _mutate("probe/reply", lambda o: o["gpus"][0].update(vendor="RTX 4090")),
    "uppercase hash": _mutate("blob/has", lambda o: o.update(hash=H1.upper())),
    "short hash": _mutate("blob/has", lambda o: o.update(hash=H1[:63])),
    "hash with trailing newline": _mutate("blob/has", lambda o: o.update(hash=H1 + "\n")),
    "uppercase uuid": _mutate("poll", lambda o: o.update(job_id=JOB.upper())),
    "negative int": _mutate("blob/get", lambda o: o.update(offset=-1)),
    "zero epoch offer": _mutate("offer", lambda o: o.update(epoch=0)),
    "int out of range": _mutate("offer", lambda o: o.update(epoch=2 ** 63)),
    "slice too long": _mutate("blob/get", lambda o: o.update(length=P.SLICE_BYTES + 1)),
    "offset not a slice multiple": _mutate("blob/get", lambda o: o.update(offset=5)),
    "list too long": _mutate("probe/reply", lambda o: o.update(backends=["cpu"] * 6)),
    "reason without refusal": _mutate("offer/reply", lambda o: o.update(status="accepted")),
    "outputs with failure": _mutate("result/reply", lambda o: o.update(status="fenced")),
    "unknown kind": _mutate("poll", lambda o: o.update(kind="exec")),
    "missing kind": _mutate("poll", lambda o: o.pop("kind")),
    "wrong version": _mutate("poll", lambda o: o.update(v=2)),
    "trust field from worker": _mutate("probe/reply", lambda o: o.update(cert_fingerprint="ab" * 32)),
    "spaces": json.dumps(json.loads(P.encode(samples()["poll"])), sort_keys=True).encode(),
    "unsorted keys": json.dumps(dict(reversed(list(json.loads(P.encode(samples()["poll"])).items())),
                                ), separators=(",", ":")).encode(),
    "escaped ascii": P.encode(samples()["probe"]).replace(b"pc-1", b"pc\\u002d1"),
    "duplicate key": P.encode(samples()["blob/has"])[:-1] + b',"v":1}',
    "nan": b'{"epoch":NaN}',
    "not an object": b"[1,2]",
    "not utf-8": b"\xff\xfe",
    "non-ascii": "{\"kind\":\"probe\",\"v\":1,\"worker_id\":\"pé\"}".encode(),
    "trailing newline": P.encode(samples()["poll"]) + b"\n",
    "empty": b"",
}


@pytest.mark.parametrize("case", sorted(BAD))
def test_strict_codec_rejects(case):
    with pytest.raises(P.ProtocolError):
        P.decode(BAD[case])


def test_codec_rejects_non_bytes():
    with pytest.raises(P.ProtocolError):
        P.decode(P.encode(samples()["poll"]).decode())


def test_oversize_rejected_before_parsing():
    big = b'{"kind":"probe","v":1,"worker_id":"' + b"a" * P.REPLY_CAP_BYTES + b'"}'
    with pytest.raises(P.ProtocolError, match="oversize"):
        P.decode(big)
    ok = P.encode(samples()["poll"])
    with pytest.raises(P.ProtocolError, match="oversize"):
        P.decode(ok, max_bytes=len(ok) - 1)
    assert P.decode(ok, max_bytes=len(ok)) == samples()["poll"]
    assert P.REPLY_CAP_BYTES == 65_536


def test_largest_result_descriptor_fits_the_cap():
    outs = tuple(P.OutputEntry(hash=hashlib.sha256(str(i).encode()).hexdigest(), size=2 ** 40)
                 for i in range(P.MAX_OUTPUTS))
    msg = P.ResultReply(job_id=JOB, epoch=1, status="ok", exit_code=-9, output_manifest_hash=H2, outputs=outs)
    assert len(P.encode(msg)) <= P.REPLY_CAP_BYTES and P.decode(P.encode(msg)) == msg
    with pytest.raises(P.ProtocolError):
        replace(msg, outputs=outs + outs[:1])


def test_construction_validates_so_encode_cannot_emit_bad_messages():
    with pytest.raises(P.ProtocolError):
        P.OfferRequest(job_id=JOB, task_id=TASK, worker_id="PC One", epoch=1, lease_nonce=NONCE,
                       attempt_no=1, ttl_ms=1, job_spec_hash=H1)
    with pytest.raises(P.ProtocolError):
        P.PollReply(job_id=JOB, epoch=1, status="failed", reason="none")
    with pytest.raises(P.ProtocolError):
        P.BlobPutRequest(hash=H1, offset=1, length=1, slice_sha256=BODY_H)
    with pytest.raises(P.ProtocolError):
        P.encode(P.GpuInfo(vendor="nvidia", vram_bytes=1, unified_memory=False))  # not a top-level message
    with pytest.raises(P.ProtocolError):
        P.ProbeReply(**{**samples()["probe/reply"].__dict__, "backends": ["cpu"]})  # list, not tuple


def test_artifact_hash_fields_are_typed():
    s = samples()
    assert P.artifact_hashes(s["offer"]) == (H1,)                       # nonce is not an artifact hash
    assert P.artifact_hashes(s["blob/put"]) == (H1,)                    # slice_sha256 is not either
    assert P.artifact_hashes(s["probe/reply"]) == ()                    # probe_hash is not either
    assert P.artifact_hashes(s["result/reply"]) == (H2, H2)
    assert P.artifact_hashes(s["poll"]) == ()


# ---------------------------------------------------------------- framing

def test_frame_round_trip_and_purity():
    header = P.encode(samples()["blob/put"])
    f1, f2 = P.frame(header, BODY), P.frame(header, BODY)
    assert f1 == f2 == header + b"\n" + BODY
    assert P.unframe(f1) == (samples()["blob/put"], BODY)
    ctl = P.encode(samples()["poll"])
    assert P.frame(ctl) == ctl + b"\n" and P.unframe(ctl + b"\n") == (samples()["poll"], b"")


def test_full_slice_frames_and_gateway_sized():
    body = bytes(range(256)) * (P.SLICE_BYTES // 256)
    msg = P.BlobGetReply(hash=H2, offset=0, length=len(body), status="ok",
                         slice_sha256=hashlib.sha256(body).hexdigest())
    data = P.frame(P.encode(msg), body)
    assert P.unframe(data) == (msg, body)
    assert len(data) < 2_000_000            # gateway max_payload_bytes / W4.4a max_response_bytes default


@pytest.mark.parametrize("header,body,reason", [
    ("blob/put", BODY[:-1], "length"),
    ("blob/put", b"X" + BODY[1:], "hash"),
    ("poll", b"x", "unexpected body"),
    ("blob/get/reply", b"", "length"),
])
def test_frame_rejects_body_mismatch(header, body, reason):
    h = P.encode(samples()[header])
    with pytest.raises(P.ProtocolError, match=reason):
        P.frame(h, body)
    with pytest.raises(P.ProtocolError, match=reason):
        P.unframe(h + b"\n" + body)


def test_unframe_rejects_bad_frames():
    with pytest.raises(P.ProtocolError, match="separator"):
        P.unframe(P.encode(samples()["poll"]))
    with pytest.raises(P.ProtocolError, match="oversize"):
        P.unframe(b"a" * (P.REPLY_CAP_BYTES + 10) + b"\n")
    with pytest.raises(P.ProtocolError, match="oversize"):
        P.unframe(P.encode(samples()["blob/put"]) + b"\n" + b"x" * (P.REPLY_CAP_BYTES + P.SLICE_BYTES))
    with pytest.raises(P.ProtocolError):
        P.unframe(b"garbage\n")
    with pytest.raises(P.ProtocolError):
        P.unframe("text\n")
    with pytest.raises(P.ProtocolError):
        P.frame(b"not a message")


def test_envelope_frames_one_or_two_segments():
    seg = lambda d: SimpleNamespace(artefact_id="x", data=d)  # noqa: E731
    put = P.encode(samples()["blob/put"])
    assert P.envelope([seg(put), seg(BODY)]) == P.frame(put, BODY)
    assert P.envelope([seg(P.encode(samples()["poll"]))]) == P.encode(samples()["poll"]) + b"\n"
    for bad in ([], [seg(put), seg(BODY), seg(BODY)], [seg(b"free text")]):
        with pytest.raises(P.ProtocolError):
            P.envelope(bad)


# ---------------------------------------------------------------- label_control

def _rows(conn) -> list[tuple]:
    return [tuple(r) for r in conn.execute("SELECT artefact_id, repo_class FROM labels ORDER BY artefact_id")]


def test_label_control_signature_has_no_id_parameter():
    params = inspect.signature(P.label_control).parameters
    assert list(params) == ["store", "data", "allowed_hashes"]
    assert params["allowed_hashes"].kind is inspect.Parameter.KEYWORD_ONLY
    assert not any("id" in p for p in params)


def test_label_control_own_id_public(conn):
    store = LabelStore(conn)
    data = P.encode(samples()["offer"])
    lab = P.label_control(store, data, allowed_hashes={H1})
    digest = hashlib.sha256(data).hexdigest()
    assert lab == Label("dhca-control:" + digest, RepoClass.PUBLIC, digest, (), ("hera-dhca-control",))
    assert store.get(lab.artefact_id) == lab
    assert _rows(conn) == [("dhca-control:" + digest, "public")]


def test_label_control_refuses_a_caller_id(conn):
    with pytest.raises(TypeError):
        P.label_control(LabelStore(conn), P.encode(samples()["poll"]), allowed_hashes=set(),
                        artefact_id="artifact:" + H1)
    assert _rows(conn) == []


def test_no_call_writes_an_artifact_row(conn):
    """Every request kind, every allowed hash: only dhca-control rows appear."""
    store = LabelStore(conn)
    for kind in sorted(P.REQUEST_KINDS):
        P.label_control(store, P.encode(samples()[kind]), allowed_hashes=frozenset({H1, H2}))
    ids = [r[0] for r in _rows(conn)]
    assert len(ids) == len(P.REQUEST_KINDS)
    assert all(i.startswith("dhca-control:") for i in ids) and not any(i.startswith("artifact:") for i in ids)


def test_v8_trigger_refuses_public_over_proprietary_artifact(conn):
    conn.execute("INSERT INTO artifacts(hash,kind,size,created,label,origin) VALUES(?,?,?,?,?,?)",
                 (H1, "dataset", 1, 0.0, "proprietary", "local:test"))
    with pytest.raises(sqlite3.DatabaseError, match="artifact label differs from index"):
        LabelStore(conn).put(Label("artifact:" + H1, RepoClass.PUBLIC, H1))


@pytest.mark.parametrize("kind", ["offer", "blob/has", "blob/put", "blob/get"])
def test_hash_outside_allowed_raises_and_writes_nothing(conn, kind):
    store = LabelStore(conn)
    data = P.encode(samples()[kind])
    with pytest.raises(P.HashNotAllowed):
        P.label_control(store, data, allowed_hashes={"ee" * 32})
    assert _rows(conn) == []
    hashes = set(P.artifact_hashes(samples()[kind]))
    assert P.label_control(store, data, allowed_hashes=hashes).repo_class is RepoClass.PUBLIC


def test_nonce_and_slice_hash_are_not_checked(conn):
    store = LabelStore(conn)
    assert P.label_control(store, P.encode(samples()["poll"]), allowed_hashes=set())
    assert P.label_control(store, P.encode(samples()["blob/put"]), allowed_hashes={H1})   # BODY_H not in set


@pytest.mark.parametrize("data", [
    BAD["unknown field"], BAD["free string in enum"], BAD["spaces"], b"free text from a repository",
    P.encode(samples()["result/reply"]), P.encode(samples()["probe/reply"]),     # replies are never sent
    P.encode(samples()["blob/put"]) + b"\n" + BODY,                              # a frame, not a header
])
def test_label_control_refuses_anything_but_a_canonical_request(conn, data):
    with pytest.raises(P.ProtocolError):
        P.label_control(LabelStore(conn), data, allowed_hashes={H1, H2})
    assert _rows(conn) == []


def test_allowed_hashes_must_be_a_set(conn):
    data = P.encode(samples()["blob/has"])
    for bad in (H1, "xx" + H1 + "yy", H1.encode(), [H1], None):
        with pytest.raises(TypeError):
            P.label_control(LabelStore(conn), data, allowed_hashes=bad)
    assert _rows(conn) == []


# ---------------------------------------------------------------- isolation

BANNED = {"urllib", "http", "socket", "ssl", "requests", "httpx", "aiohttp", "websockets", "ftplib",
          "smtplib", "asyncio", "time", "datetime", "random", "secrets", "subprocess", "os"}


def _imports(path: Path) -> set[str]:
    out = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            out |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            out.add(node.module.split(".")[0])
    return out


@pytest.mark.parametrize("name", ["protocol.py", "leases.py"])
def test_no_network_clock_or_random_import(name):
    assert _imports(SRC / name) & BANNED == set()


def test_importing_does_not_load_a_network_module():
    code = ("import sys; import hera.dhca.protocol, hera.dhca.leases; "
            "print(sorted(m for m in sys.modules if m.split('.')[0] in "
            "{'urllib','http','socket','ssl'} and m not in ('urllib', 'urllib.parse')))")   # the bare urllib package has no network code; urllib.request/error/response stay banned
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout
    assert out.strip() == "[]"
