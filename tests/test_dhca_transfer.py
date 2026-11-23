"""W4.5: artifact transfer between coordinator and worker (docs/DHCA-v2.md section 5).

No real network. The coordinator side is the real gateway; its `worker_connector` seam hands each
request to an in-process `WorkerService` (the worker program's request handler), or, in one test,
to the worker listener on 127.0.0.1 over mutual TLS (as in tests/test_worker_server.py). The
destination names an invented LAN host. Bytes, secrets, receipts, checks and certificates are
invented."""
import hashlib
import json
import os
import stat

import pytest

from hera.artifacts import index
from hera.artifacts.store import ArtifactCorrupt, LocalArtifactStore
from hera.dhca import protocol as P
from hera.dhca import transfer as T
from hera.oracle.checkstore import freeze
from hera.privacy import gateway as G
from hera.privacy.gateway import Destination, Gateway, Segment
from hera.privacy.grants import GrantStore
from hera.privacy.labels import LabelStore, content_hash
from hera.privacy.scanners import BLOCKING, default_scanners
from hera.types import Label, RepoClass
from hera.worker import server as S

from test_gateway_worker import LAN, URL, WORKER_DER, WORKER_PIN, certs, endpoint  # noqa: F401
from test_worker_server import config, make_service
from toyrepo import CHECK_FILES, CHECKS, HIDDEN_NEW, REQUIREMENTS, VISIBLE_NEW

SLICE = P.SLICE_BYTES
WID, OTHER = "pc-1", "pc-2"
URL2 = "https://pc-2.lan.invented:8443/v1/dhca"
NOW = 1000.0
JOB = "0f8e2a64-5b1c-4d3e-9a7f-1c2b3d4e5f60"
JOB2 = "6c1d2e3f-4a5b-4c6d-8e7f-0a1b2c3d4e5f"
NONCE = "ab" * 32
NULL_SCANNER = [lambda data: []]


# ---------------------------------------------------------------- in-process worker connection

class _Resp:
    def __init__(self, status, body):
        self.status, self._body = status, body

    def read(self, n=None):
        return self._body if n is None else self._body[:n]


class _Conn:
    def __init__(self, bridge):
        self.bridge, self.body = bridge, None

    def set_deadline(self, deadline, monotonic):
        pass

    def connect(self):
        pass

    def peer_certificate(self):
        return WORKER_DER

    def request(self, method, target, body=None, headers=None):
        self.body = body

    def getresponse(self):
        b = self.bridge
        msg, _ = P.unframe(self.body)
        if b.before:
            b.before(msg)                    # raise here: the request never reached the worker
        status, out = b.svc.handle(self.body)
        b.requests.append(msg)
        if status == 200:
            b.replies.append(P.unframe(out)[0])
        if b.after:
            b.after(msg)                     # raise here: the worker acted, the reply was lost
        if b.rewrite:
            out = b.rewrite(msg, out)        # a misbehaving worker's reply
        return _Resp(status, out)

    def close(self):
        pass


class Bridge:
    """The gateway's `worker_connector` seam, answered by an in-process `WorkerService`."""

    def __init__(self, svc):
        self.svc, self.before, self.after, self.rewrite = svc, None, None, None
        self.requests, self.replies = [], []

    def __call__(self, address, port, host, timeout, context):
        return _Conn(self)

    def kinds(self):
        return [m.KIND for m in self.requests]


def lose_nth(kind, n, *, where="before"):
    """A hook raising a connection reset at the n-th (1-based) request of `kind`."""
    seen = []

    def hook(msg):
        if msg.KIND == kind:
            seen.append(msg)
            if len(seen) == n:
                raise ConnectionResetError("invented reset")
    return hook


class Env:
    def __init__(self, conn, certs, tmp_path, *, scanners=NULL_SCANNER, blocking=list):
        self.conn, self.tmp = conn, tmp_path
        self.store = LocalArtifactStore(tmp_path / "coordinator-store")
        self.svc = make_service(tmp_path)
        self.bridge = Bridge(self.svc)
        self.labels, self.grants = LabelStore(conn), GrantStore(conn)
        self.gw = Gateway(conn, self.labels, self.grants,
                          {"w": Destination("w", URL, worker=endpoint(certs)),
                           "w2": Destination("w2", URL2, worker=endpoint(certs))},
                          scanners=scanners, blocking=blocking, resolver=lambda h, p: [LAN],
                          worker_connector=self.bridge, clock=lambda: NOW)
        for wid, url in ((WID, URL), (OTHER, URL2)):
            conn.execute("INSERT INTO workers(worker_id, name, endpoint_url, cert_fingerprint, allowed_labels_json, "
                         "enabled, added_by, added_at) VALUES (?, ?, ?, ?, ?, 1, 'human:owner', 1.0)",
                         (wid, wid, url, WORKER_PIN, '["public","personal","proprietary"]'))

    def artifact(self, data, cls="public", *, scan=True, origin="local:cli", kind="dataset"):
        h = self.store.put(data)
        index.record(self.conn, self.store, h, kind=kind, label=cls, origin=origin)
        if scan:
            T.scan_artifact(self.conn, self.store, h, scanners=self.gw.scanners, blocking=self.gw.blocking,
                            clock=lambda: NOW - 1)
        return h

    def allowed(self, worker=WID, dest="w", **kw):
        return T.allowed_hashes(self.conn, self.gw, worker, destination=dest, **kw)

    def upload(self, h, allowed=None, dest="w"):
        return T.upload(self.gw, self.store, h, destination=dest,
                        allowed=self.allowed() if allowed is None else allowed)

    def worker_part(self, h):
        return self.svc.store.tmp_dir / f"{h}.part"

    def decisions(self):
        return [tuple(r) for r in self.conn.execute("SELECT decision, purpose, reason FROM transmissions ORDER BY seq")]

    def grant(self, hashes, dests=("w",), expires_at=NOW + 100, declassified=False):
        return self.grants.create(content_hashes=hashes, destinations=list(dests), purpose="invented",
                                  expires_at=expires_at, declassified=declassified)


@pytest.fixture
def env(conn, certs, tmp_path):
    return Env(conn, certs, tmp_path)


def blob(n, seed=b"invented"):
    out, i = bytearray(), 0
    while len(out) < n:
        out += hashlib.sha256(seed + i.to_bytes(8, "big")).digest()
        i += 1
    return bytes(out[:n])


def no_bytes_left(env):
    assert env.bridge.requests == []
    assert [d for d in env.decisions() if d[0] == "sent"] == []


# ================================================================ DONE 1: slices, resume, offsets

def test_slices_are_one_mib_and_the_last_may_be_shorter():
    assert SLICE == T.SLICE == 1_048_576
    assert T.slices(0) == [] and T.slices(1) == [(0, 1)] and T.slices(SLICE) == [(0, SLICE)]
    assert T.slices(2 * SLICE + 7) == [(0, SLICE), (SLICE, SLICE), (2 * SLICE, 7)]
    for bad in (-1, 1.0, True, "1"):
        with pytest.raises(ValueError):
            T.slices(bad)


def test_upload_sends_one_mib_slices_and_the_worker_adopts_the_object(env):
    data = blob(2 * SLICE + 123)
    h = env.artifact(data)
    r = env.upload(h)
    assert r == T.UploadResult(h, len(data), False, 0, 3)
    assert env.bridge.kinds() == ["blob/has", "blob/put", "blob/put", "blob/put", "blob/has"]
    puts = [m for m in env.bridge.requests if m.KIND == "blob/put"]
    assert [(m.offset, m.length) for m in puts] == [(0, SLICE), (SLICE, SLICE), (2 * SLICE, 123)]
    assert env.svc.store.get(h) == data and not env.worker_part(h).exists()
    assert [d[:2] for d in env.decisions()] == [("sent", "dhca:" + k) for k in env.bridge.kinds()]
    env.bridge.requests.clear()
    assert env.upload(h) == T.UploadResult(h, len(data), True, 0, 0)          # dedup: blob/has only
    assert env.bridge.kinds() == ["blob/has"]


def test_a_truncated_upload_resumes_from_the_committed_size(env):
    data = blob(3 * SLICE + 5)
    h = env.artifact(data)
    env.bridge.before = lose_nth("blob/put", 3)                 # the third slice never arrives
    with pytest.raises(T.TransferInterrupted):
        env.upload(h)
    assert env.worker_part(h).stat().st_size == 2 * SLICE and not env.svc.store.has(h)
    env.bridge.before = None
    env.bridge.requests.clear()
    r = env.upload(h)
    assert (r.resumed_from, r.slices_sent, r.skipped) == (2 * SLICE, 2, False)
    assert [m.offset for m in env.bridge.requests if m.KIND == "blob/put"] == [2 * SLICE, 3 * SLICE]
    assert env.svc.store.get(h) == data


def test_a_lost_reply_after_the_worker_committed_resumes_after_that_slice(env):
    data = blob(2 * SLICE + 9)
    h = env.artifact(data)
    env.bridge.after = lose_nth("blob/put", 1)                  # committed, reply lost
    with pytest.raises(T.TransferInterrupted):
        env.upload(h)
    env.bridge.after = None
    assert env.upload(h).resumed_from == SLICE
    assert env.svc.store.get(h) == data


def test_blob_put_refuses_an_offset_other_than_the_committed_size(env):
    data = blob(2 * SLICE + 1)
    h = env.artifact(data)
    allowed = env.allowed()
    lab, piece = T.label_slice(env.labels, env.store, h, SLICE)
    msg = P.BlobPutRequest(hash=h, offset=SLICE, length=len(piece), slice_sha256=lab.content_hash)
    reply, _ = T._exchange(env.gw, "w", msg, allowed, (lab, piece))
    assert (reply.status, reply.committed) == ("bad_offset", 0) and not env.worker_part(h).exists()
    # mid-upload, the worker's .part is cut back (a restart): upload follows its committed size
    calls = []

    def cut(msg):
        if msg.KIND == "blob/put":
            calls.append(msg.offset)
            if len(calls) == 3:
                os.truncate(env.worker_part(h), SLICE)
                env.svc._hashers.clear()
    env.bridge.before = cut
    r = env.upload(h, allowed)
    assert [x.status for x in env.bridge.replies if x.KIND == "blob/put/reply"].count("bad_offset") == 2
    assert calls == [0, SLICE, 2 * SLICE, SLICE, 2 * SLICE] and r.slices_sent == 4
    assert env.svc.store.get(h) == data


def test_a_worker_partial_that_cannot_be_resumed_is_reported_corrupt(env):
    data = blob(SLICE + 3)
    h = env.artifact(data)
    env.worker_part(h).write_bytes(b"\0" * SLICE)               # whole slice, wrong bytes
    with pytest.raises(T.TransferCorrupt):
        env.upload(h)
    assert not env.svc.store.has(h)


@pytest.mark.parametrize("committed", [5, SLICE + 1, -SLICE, "0", 1.5, None, 2 * SLICE, 4 * SLICE])
def test_an_unusable_committed_size_in_the_first_blob_has_is_refused_like_bad_offset(env, committed):
    """Not whole slices, negative, not an integer, or at/past the artifact's end (size SLICE + 3)."""
    data = blob(SLICE + 3)
    h = env.artifact(data)

    def rewrite(msg, out):
        if msg.KIND != "blob/has":
            return out
        reply = {"committed": committed, "hash": h, "kind": "blob/has/reply", "present": False, "size": 0,
                 "v": P.PROTOCOL_VERSION}
        return json.dumps(reply, sort_keys=True, separators=(",", ":")).encode("ascii") + b"\n"
    env.bridge.rewrite = rewrite
    with pytest.raises(T.TransferError) as e:
        env.upload(h)
    assert type(e.value) is T.TransferError and e.value.reason == T.BAD_RESUME
    assert env.bridge.kinds() == ["blob/has"] and not env.svc.store.has(h)


# ================================================================ DONE 2: corrupted transfers are discarded

def worker_holds(env, data):
    return env.svc.store.put(data)


def corrupt_worker_object(env, h, at):
    p = env.svc.store.object_path(h)
    os.chmod(p, 0o644)
    raw = bytearray(p.read_bytes())
    raw[at] ^= 0xFF
    p.write_bytes(bytes(raw))
    os.chmod(p, 0o444)


def coordinator_tmp(env):
    return sorted(os.listdir(env.store.tmp_dir))


def test_download_pulls_slices_resumes_and_adopts(env):
    data = blob(2 * SLICE + 77)
    h = worker_holds(env, data)
    allowed = frozenset({h})
    env.bridge.before = lose_nth("blob/get", 2)
    with pytest.raises(T.TransferInterrupted):
        T.download(env.gw, env.store, h, len(data), destination="w", allowed=allowed)
    assert (env.store.tmp_dir / f"{h}.part").stat().st_size == SLICE and not env.store.has(h)
    env.bridge.before = None
    env.bridge.requests.clear()
    assert T.download(env.gw, env.store, h, len(data), destination="w", allowed=allowed) == h
    assert [(m.offset, m.length) for m in env.bridge.requests] == [(SLICE, SLICE), (2 * SLICE, 77)]
    assert env.store.get(h) == data and coordinator_tmp(env) == []
    assert stat.S_IMODE(os.stat(env.store.object_path(h)).st_mode) == 0o444


def test_a_corrupted_download_is_discarded(env):
    data = blob(SLICE + 50)
    h = worker_holds(env, data)
    corrupt_worker_object(env, h, SLICE + 3)
    with pytest.raises(T.TransferCorrupt):
        T.download(env.gw, env.store, h, len(data), destination="w", allowed={h})
    assert not env.store.has(h) and coordinator_tmp(env) == []


@pytest.mark.parametrize("delta", [1, -1, SLICE])
def test_a_wrong_reported_size_is_discarded(env, delta):
    data = blob(SLICE + 50)
    h = worker_holds(env, data)
    with pytest.raises(T.TransferCorrupt):
        T.download(env.gw, env.store, h, len(data) + delta, destination="w", allowed={h})
    assert not env.store.has(h) and coordinator_tmp(env) == []


def test_a_tampered_partial_download_fails_adoption_and_a_retry_succeeds(env):
    data = blob(2 * SLICE + 1)
    h = worker_holds(env, data)
    env.bridge.before = lose_nth("blob/get", 2)
    with pytest.raises(T.TransferInterrupted):
        T.download(env.gw, env.store, h, len(data), destination="w", allowed={h})
    part = env.store.tmp_dir / f"{h}.part"
    raw = bytearray(part.read_bytes())
    raw[10] ^= 1
    part.write_bytes(bytes(raw))
    env.bridge.before = None
    with pytest.raises(T.TransferCorrupt):
        T.download(env.gw, env.store, h, len(data), destination="w", allowed={h})
    assert not env.store.has(h) and coordinator_tmp(env) == []
    assert T.download(env.gw, env.store, h, len(data), destination="w", allowed={h}) == h
    assert env.store.get(h) == data


def test_a_torn_partial_download_is_cut_to_whole_slices(env):
    data = blob(2 * SLICE + 1)
    h = worker_holds(env, data)
    (env.store.tmp_dir / f"{h}.part").write_bytes(data[:SLICE + 40])
    T.download(env.gw, env.store, h, len(data), destination="w", allowed={h})
    assert [m.offset for m in env.bridge.requests] == [SLICE, 2 * SLICE] and env.store.get(h) == data


def test_download_needs_the_hash_allowed_and_a_worker_destination(env):
    h = worker_holds(env, b"invented output")
    with pytest.raises(T.TransferRefused):
        T.download(env.gw, env.store, h, 15, destination="w", allowed=frozenset())
    with pytest.raises(T.TransferRefused):
        T.download(env.gw, env.store, h, 15, destination="nowhere", allowed={h})
    no_bytes_left(env)
    empty = content_hash(b"")
    assert T.download(env.gw, env.store, empty, 0, destination="w", allowed={empty}) == empty
    assert env.bridge.requests == [] and env.store.get(empty) == b""


def test_a_downloaded_output_is_recorded_with_the_strictest_input_label(env):
    a = env.artifact(b"invented public input")
    b = env.artifact(b"invented proprietary input", "proprietary")
    out = worker_holds(env, b"invented output bytes")
    T.download(env.gw, env.store, out, 21, destination="w", allowed={out})
    lab = T.record_worker_output(env.conn, env.store, out, worker_id=WID,
                                 label_inputs=[index.label_id(a), index.label_id(b)])
    row = index.get(env.conn, out)
    assert (row["kind"], row["origin"], row["label"], row["scanned_at"]) == (
        "worker-output", "worker:pc-1", "proprietary", None)
    assert lab.repo_class is RepoClass.PROPRIETARY and lab.derived_from == (index.label_id(a), index.label_id(b))
    with pytest.raises(T.TransferRefused):
        T.record_worker_output(env.conn, env.store, out, worker_id=WID, label_inputs=["artifact:" + "0" * 64])


# ================================================================ DONE 3: unlabelled or unscanned → nothing sent

def test_an_unscanned_artifact_is_refused_before_any_blob_request(env):
    data = blob(SLICE + 1)
    h = env.artifact(data, scan=False)
    assert index.get(env.conn, h)["scanned_at"] is None
    assert h not in env.allowed()
    with pytest.raises(T.TransferRefused, match="not scanned"):
        env.upload(h, allowed={h})
    with pytest.raises(T.TransferRefused, match="not scanned"):
        T.label_slice(env.labels, env.store, h, 0)
    with pytest.raises(P.HashNotAllowed):                       # nor may an offer or blob/has name it
        P.label_control(env.labels, P.encode(P.BlobHasRequest(hash=h)), allowed_hashes=env.allowed())
    no_bytes_left(env)
    T.scan_artifact(env.conn, env.store, h, scanners=NULL_SCANNER, clock=lambda: NOW)
    assert index.get(env.conn, h)["scanned_at"] == NOW and h in env.allowed()
    assert env.upload(h).slices_sent == 2 and env.svc.store.get(h) == data


def test_an_unlabelled_artifact_is_refused_before_any_blob_request(env):
    h = env.store.put(b"invented, never indexed")
    with pytest.raises(T.TransferRefused, match="unlabelled"):
        env.upload(h, allowed={h})
    with pytest.raises(T.TransferRefused, match="unlabelled"):
        T.label_slice(env.labels, env.store, h, 0)
    h2 = env.artifact(b"invented, label row lost")
    env.conn.execute("DELETE FROM labels WHERE artefact_id=?", (index.label_id(h2),))
    with pytest.raises(T.TransferRefused, match="unlabelled"):
        env.upload(h2, allowed={h2})
    assert h2 not in env.allowed()
    no_bytes_left(env)


def test_a_sensitive_artifact_never_leaves_even_with_a_declassified_grant(env):
    h = env.artifact(b"invented sensitive bytes", "sensitive")
    env.grant([h, content_hash(b"invented sensitive bytes")], declassified=True)
    assert h not in env.allowed()
    with pytest.raises(T.TransferRefused, match="sensitive"):
        env.upload(h, allowed={h})
    no_bytes_left(env)


def test_scanning_fails_closed(env):
    h = env.artifact(b"invented", scan=False)
    with pytest.raises(ValueError, match="no scanners"):
        T.scan_artifact(env.conn, env.store, h, scanners=())

    def broken(data):
        raise RuntimeError("invented scanner failure")
    with pytest.raises(RuntimeError):
        T.scan_artifact(env.conn, env.store, h, scanners=[broken])
    corrupt = env.artifact(blob(100), scan=False)
    p = env.store.object_path(corrupt)
    os.chmod(p, 0o644)
    p.write_bytes(b"x" * 100)
    with pytest.raises(ArtifactCorrupt):
        T.scan_artifact(env.conn, env.store, corrupt, scanners=NULL_SCANNER)
    assert index.get(env.conn, h)["scanned_at"] is None and index.get(env.conn, corrupt)["scanned_at"] is None


# ================================================================ DONE 4: a secret split across two slices

SECRET = b"-----BEGIN RSA PRIVATE KEY-----"


def split_secret_bytes():
    filler = b"plain invented text line\n"
    head = (filler * (SLICE // len(filler) + 1))[:SLICE - 12]
    data = head + SECRET + filler * 2000
    assert len(data) > SLICE and data[:SLICE].endswith(SECRET[:12]) and data[SLICE:].startswith(SECRET[12:])
    return data


def test_a_secret_split_across_two_slices_blocks_both(conn, certs, tmp_path):
    env = Env(conn, certs, tmp_path, scanners=default_scanners(), blocking=BLOCKING)
    data = split_secret_bytes()
    first, second = data[:SLICE], data[SLICE:]
    assert all(s(first) == [] and s(second) == [] for s in default_scanners())   # each passes alone
    h = env.artifact(data)                                      # the whole-artifact scan finds it
    lab = env.labels.get(index.label_id(h))
    assert "secret:private_key" in lab.restricted_findings and index.get(conn, h)["scanned_at"] is not None
    header_allowed = frozenset({h})
    results = []
    for off in (0, SLICE):
        sl, piece = T.label_slice(env.labels, env.store, h, off)
        assert sl.restricted_findings == lab.restricted_findings
        header = P.encode(P.BlobPutRequest(hash=h, offset=off, length=len(piece), slice_sha256=sl.content_hash))
        control = P.label_control(env.labels, header, allowed_hashes=header_allowed)
        results.append(env.gw.send("w", [Segment(control.artefact_id, header), Segment(sl.artefact_id, piece)],
                                   purpose="dhca:blob/put", envelope=P.envelope))
    assert [(r.sent, r.reason) for r in results] == [(False, "destination not permitted for these labels")] * 2
    assert env.bridge.requests == []
    assert h not in env.allowed()
    with pytest.raises(T.TransferRefused, match="not permitted"):
        env.upload(h, allowed={h})
    assert env.bridge.requests == []


def test_the_scan_window_overlap_covers_every_slice_boundary(env):
    seen = []

    def spy(window):
        seen.append(window)
        return []
    data = blob(3 * SLICE + 10)
    h = env.store.put(data)
    index.record(env.conn, env.store, h, kind="dataset", label="public", origin="local:cli")
    T.scan_artifact(env.conn, env.store, h, scanners=[spy])
    assert [len(w) for w in seen] == [SLICE, SLICE + T.SCAN_OVERLAP, SLICE + T.SCAN_OVERLAP, 10 + T.SCAN_OVERLAP]
    for i, w in enumerate(seen):
        start = max(0, i * SLICE - T.SCAN_OVERLAP)
        assert w == data[start:(i + 1) * SLICE]


# ================================================================ DONE 5: label_slice

def test_label_slice_reads_the_stored_bytes_at_that_offset(env):
    data = blob(2 * SLICE + 300)
    h = env.artifact(data, "proprietary")
    parent = env.labels.get(index.label_id(h))
    for off in (0, SLICE, 2 * SLICE):
        lab, piece = T.label_slice(env.labels, env.store, h, off)
        assert piece == data[off:off + SLICE]
        assert lab.content_hash == hashlib.sha256(data[off:off + SLICE]).hexdigest()
        assert (lab.artefact_id, lab.repo_class, lab.restricted_findings, lab.derived_from) == (
            f"slice:{h}:{off}", RepoClass.PROPRIETARY, parent.restricted_findings, (index.label_id(h),))
        assert env.labels.get(lab.artefact_id) == lab


def test_other_bytes_under_a_slice_label_are_blocked(env):
    data = blob(SLICE + 10)
    h = env.artifact(data)
    lab, piece = T.label_slice(env.labels, env.store, h, 0)
    other = bytes([piece[0] ^ 1]) + piece[1:]
    header = P.encode(P.BlobPutRequest(hash=h, offset=0, length=SLICE, slice_sha256=content_hash(other)))
    control = P.label_control(env.labels, header, allowed_hashes={h})
    r = env.gw.send("w", [Segment(control.artefact_id, header), Segment(lab.artefact_id, other)],
                    purpose="dhca:blob/put", envelope=P.envelope)
    assert (r.sent, r.reason) == (False, "content changed since labelling") and env.bridge.requests == []


@pytest.mark.parametrize("offset", [1, SLICE // 2, -SLICE, 2 * SLICE, 3 * SLICE, True, 1.0, "0"])
def test_label_slice_refuses_a_bad_offset(env, offset):
    h = env.artifact(blob(2 * SLICE))                           # exact multiple: 2 * SLICE is the end
    with pytest.raises(ValueError):
        T.label_slice(env.labels, env.store, h, offset)


@pytest.mark.parametrize("bad", ["ab" * 31, "AB" * 32, "g" * 64, None, b"\0" * 32])
def test_label_slice_refuses_a_malformed_hash(env, bad):
    with pytest.raises(ValueError):
        T.label_slice(env.labels, env.store, bad, 0)


# ================================================================ DONE 6: allowed_hashes

def lease(conn, job_id, worker_id, *, epoch=1):
    conn.execute("INSERT OR IGNORE INTO capability_snapshots(hash, snapshot_json, created_at) VALUES (?, '{}', 1.0)",
                 ("5e" * 32,))
    conn.execute("INSERT INTO job_leases(job_id, task_id, worker_id, epoch, attempt_no, state, lease_nonce, "
                 "snapshot_hash, granted_at) VALUES (?, 't-invented', ?, ?, 1, 'OFFERED', ?, ?, 1.0)",
                 (job_id, worker_id, epoch, NONCE, "5e" * 32))


def result_reply(job_id, manifest_hash, *outputs, epoch=1):
    return P.ResultReply(job_id=job_id, epoch=epoch, status="ok", exit_code=0, output_manifest_hash=manifest_hash,
                         outputs=tuple(P.OutputEntry(hash=h, size=1) for h in outputs))


def test_allowed_hashes_for_one_worker(env):
    pub = env.artifact(b"invented public")
    prop = env.artifact(b"invented proprietary", "proprietary")
    pers = env.artifact(b"invented personal", "personal")
    sens = env.artifact(b"invented sensitive", "sensitive")
    mine = env.artifact(b"invented output of pc-1", origin="worker:pc-1", kind="worker-output")
    theirs = env.artifact(b"invented output of pc-2", origin="worker:pc-2", kind="worker-output")
    unscanned = env.artifact(b"invented unscanned", scan=False)
    assert env.allowed() == {pub, mine}
    env.grant([prop], dests=("w2",))                            # names another worker only
    env.grant([pers], dests=("w",), expires_at=NOW - 1)         # expired
    env.grant([sens], dests=("w",), declassified=True)          # sensitive never leaves
    env.grant([theirs], dests=("w",), declassified=True)
    assert env.allowed() == {pub, mine}
    g = env.grant([prop, pers], dests=("w",))
    assert env.allowed() == {pub, mine, prop, pers}
    env.grants.revoke(g.grant_id)
    assert env.allowed() == {pub, mine}
    assert env.allowed(OTHER, "w2") == {pub, theirs, prop}
    assert unscanned not in env.allowed() | env.allowed(OTHER, "w2")


def test_allowed_hashes_respects_the_worker_config(env):
    pub = env.artifact(b"invented public")
    prop = env.artifact(b"invented proprietary", "proprietary")
    env.grant([prop])
    env.conn.execute("UPDATE workers SET allowed_labels_json='[\"public\"]' WHERE worker_id=?", (WID,))
    assert env.allowed() == {pub}
    env.conn.execute("UPDATE workers SET enabled=0 WHERE worker_id=?", (WID,))
    assert env.allowed() == frozenset()
    assert T.allowed_hashes(env.conn, env.gw, "pc-9", destination="w") == frozenset()
    assert T.allowed_hashes(env.conn, env.gw, OTHER, destination="nowhere") == frozenset()


def test_reported_outputs_count_only_for_a_job_the_worker_holds(env):
    sens = env.artifact(b"invented sensitive", "sensitive")
    theirs = env.artifact(b"invented output of pc-2", origin="worker:pc-2", kind="worker-output")
    local = env.artifact(b"invented local proprietary", "proprietary")
    fresh = [content_hash(b"invented fresh output %d" % i) for i in range(4)]
    lease(env.conn, JOB, WID)
    lease(env.conn, JOB2, OTHER)
    mine = result_reply(JOB, fresh[0], fresh[1], sens, theirs, local)
    allowed = env.allowed(reported=[mine])
    assert {fresh[0], fresh[1]} <= allowed and not {sens, theirs, local} & allowed
    assert not {fresh[2], fresh[3]} & env.allowed(reported=[result_reply(JOB2, fresh[2], fresh[3])])
    assert fresh[2] not in env.allowed(reported=[result_reply(JOB, fresh[2], epoch=2)])   # stale epoch
    assert env.allowed(reported=[P.ResultReply(job_id=JOB, epoch=1, status="not_done", exit_code=0)]) \
        == env.allowed()
    # another worker never gets pc-1's reported outputs
    assert fresh[0] not in env.allowed(OTHER, "w2", reported=[mine])


def test_the_owner_grant_names_the_artifact_and_every_slice(env):
    data = blob(2 * SLICE + 5)
    h = env.artifact(data, "proprietary")
    assert T.grant_hashes(env.store, h) == {h, *(content_hash(data[o:o + n]) for o, n in T.slices(len(data)))}
    env.grant([h])                                              # artifact hash only: slices not covered
    assert h in env.allowed()
    with pytest.raises(T.TransferRefused, match="not permitted"):
        env.upload(h)
    no_bytes_left(env)
    g = T.create_owner_grant(env.conn, env.store, h, destinations=["w"], purpose="invented", expires_at=NOW + 50)
    assert len(g.content_hashes) == 4
    assert env.upload(h).slices_sent == 3 and env.svc.store.get(h) == data
    assert all(d[0] == "sent" for d in env.decisions())
    for cls in ("public", "sensitive"):
        other = env.artifact(b"invented " + cls.encode(), cls)
        with pytest.raises(ValueError):
            T.create_owner_grant(env.conn, env.store, other, destinations=["w"], purpose="x", expires_at=NOW + 50)


def test_upload_refuses_a_hash_outside_allowed(env):
    h = env.artifact(b"invented public")
    with pytest.raises(T.TransferRefused, match="not allowed"):
        env.upload(h, allowed=frozenset())
    with pytest.raises(T.TransferRefused, match="not allowed"):
        env.upload(h, allowed=h)                                # a string is not a set
    with pytest.raises(T.TransferRefused, match="worker destination"):
        T.upload(env.gw, env.store, h, destination="nowhere", allowed={h})
    no_bytes_left(env)


# ================================================================ DONE 7: hidden checks and receipts

RECEIPT = '{"evidence":{"notes":["invented"]},"receipt":{"task_id":"t-invented","verdict":"PASS"}}'
RECEIPT_UTF8 = '{"evidence":{"notes":["naïve ✓"]},"receipt":{"task_id":"t-invented"}}'


def add_receipt(conn, rid, text):
    conn.execute("INSERT INTO receipts(id, task_id, candidate_commit, checkset_hash, env_hash, receipt_json, "
                 "created_at) VALUES (?, 't-invented', 'c0', ?, 'e0', ?, 1.0)", (rid, "cd" * 32, text))


def embedded(inner: bytes, at: int = SLICE - 20, size: int = 2 * SLICE + 100) -> bytes:
    filler = blob(size)
    return filler[:at] + inner + filler[at + len(inner):]


def assert_marked(env, h, prefix_id):
    lab = env.labels.get(index.label_id(h))
    assert prefix_id in lab.derived_from and lab.repo_class is RepoClass.SENSITIVE
    assert index.label_of(env.conn, h) is RepoClass.SENSITIVE


@pytest.fixture
def checkset(conn, hera_home):
    return freeze(conn, task_id="toy", requirements=REQUIREMENTS, checks=CHECKS, files=dict(CHECK_FILES))


def test_hidden_check_bytes_inside_a_larger_artifact_are_refused_before_blob_has(env, checkset):
    hidden = HIDDEN_NEW.encode()
    data = embedded(hidden)                                     # across the first slice boundary
    h = env.artifact(data)
    hid = f"hidden-check:{checkset.hash}:chk-hidden-r1-seven"
    assert_marked(env, h, hid)                                  # labelled at scan time
    assert h not in env.allowed()
    with pytest.raises(T.TransferRefused) as e:
        env.upload(h, allowed={h})
    assert e.value.reason == G.NEVER_LEAVES
    for off in (0, SLICE):                                      # and the gateway refuses every slice
        sl, piece = T.label_slice(env.labels, env.store, h, off)
        header = P.encode(P.BlobPutRequest(hash=h, offset=off, length=len(piece), slice_sha256=sl.content_hash))
        control = P.label_control(env.labels, header, allowed_hashes={h})
        r = env.gw.send("w", [Segment(control.artefact_id, header), Segment(sl.artefact_id, piece)],
                        purpose="dhca:blob/put", envelope=P.envelope)
        assert (r.sent, r.reason) == (False, G.NEVER_LEAVES)
    assert env.bridge.requests == []


def test_a_check_frozen_after_the_scan_is_still_refused_at_upload(env, hera_home):
    h = env.artifact(embedded(HIDDEN_NEW.encode(), at=5))
    assert h in env.allowed()
    cs = freeze(env.conn, task_id="toy", requirements=REQUIREMENTS, checks=CHECKS, files=dict(CHECK_FILES))
    with pytest.raises(T.TransferRefused) as e:
        env.upload(h, allowed={h})
    assert e.value.reason == G.NEVER_LEAVES
    assert_marked(env, h, f"hidden-check:{cs.hash}:chk-hidden-r1-seven")
    assert h not in env.allowed()
    no_bytes_left(env)


def test_visible_check_bytes_do_not_refuse(env, checkset):
    h = env.artifact(embedded(VISIBLE_NEW.encode()))
    assert env.labels.get(index.label_id(h)).derived_from == ()
    assert env.upload(h).slices_sent == 3


def test_an_unreadable_hidden_check_set_refuses_every_transfer(env):
    h = env.artifact(b"invented public")
    env.conn.execute("INSERT INTO checks(id, checkset_hash, requirement_id, kind, visibility, sha256) "
                     "VALUES ('c9', ?, 'R-1', 'new', 'hidden', ?)", ("cd" * 32, "ef" * 32))
    with pytest.raises(T.TransferRefused, match="hidden checks could not be read"):
        env.upload(h, allowed={h})
    with pytest.raises(T.TransferRefused):
        T.scan_artifact(env.conn, env.store, h, scanners=NULL_SCANNER)
    no_bytes_left(env)


@pytest.mark.parametrize("text, tail", [(RECEIPT, b"\xff\xfe\x00 binary tail"), (RECEIPT_UTF8, b""),
                                        (RECEIPT_UTF8, b"\x80 more")])
def test_receipt_bytes_are_refused_ascii_or_not(env, text, tail):
    add_receipt(env.conn, "rid1", text)
    inner = text.encode("utf-8")
    h = env.artifact(b"\xc3\x28 invented prefix " + inner + tail)
    assert_marked(env, h, "receipt:rid1")
    with pytest.raises(T.TransferRefused) as e:
        env.upload(h, allowed={h})
    assert e.value.reason == G.NEVER_LEAVES
    exact = env.artifact(inner)
    assert_marked(env, exact, "receipt:rid1")
    assert not {h, exact} & env.allowed()
    no_bytes_left(env)


def test_anything_derived_from_a_hidden_check_or_receipt_is_refused_before_blob_has(env):
    h = env.artifact(b"invented summary of a receipt")
    lab = env.labels.get(index.label_id(h))
    env.labels.put(Label(lab.artefact_id, lab.repo_class, h, (), ("receipt:r9",)))
    child = env.artifact(b"invented child")
    lab2 = env.labels.get(index.label_id(child))
    env.labels.put(Label(lab2.artefact_id, lab2.repo_class, child, (), (index.label_id(h),)))
    assert not {h, child} & env.allowed()
    for x in (h, child):
        with pytest.raises(T.TransferRefused) as e:
            env.upload(x, allowed={x})
        assert e.value.reason == G.NEVER_LEAVES
    no_bytes_left(env)


# ================================================================ over loopback mutual TLS

def test_upload_and_download_over_the_worker_listener(conn, certs, tmp_path):
    srv = S.WorkerServer(config(tmp_path, certs)).start()
    try:
        env = Env(conn, certs, tmp_path)
        port = srv.address[1]
        env.gw.worker_connector = lambda address, port_, host, timeout, context: G._WorkerConnection(
            "127.0.0.1", port, host, timeout, context)
        data = blob(2 * SLICE + 11)
        h = env.artifact(data, "proprietary")
        T.create_owner_grant(conn, env.store, h, destinations=["w"], purpose="invented", expires_at=NOW + 50)
        assert env.upload(h).slices_sent == 3
        assert srv.service.store.get(h) == data
        back = LocalArtifactStore(tmp_path / "second-coordinator-store")
        assert T.download(env.gw, back, h, len(data), destination="w", allowed={h}) == h
        assert back.get(h) == data
        rows = env.decisions()
        assert rows and all(d[0] == "sent" for d in rows)
    finally:
        srv.close()
