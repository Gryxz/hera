"""W4.G: the gateway scans a control header sent to a worker with its typed hash, UUID and nonce
fields replaced by fixed placeholders (`protocol.scan_copy`); the real header is what is sent.

About 1 random SHA-256 hex value in 550 holds a digit run the personal-data scanner reads as a card
or tracking number, so before W4.G a healthy job was refused at random. The substitution is keyed on
the codec's declared field types, never on what the bytes look like; everything else keeps full
scanning. Every value here is invented: hashes come from a seeded RNG and the card-shaped numbers
are standard Luhn-valid test numbers.
"""
import json
import random
import uuid
from dataclasses import fields, replace

import pytest

from hera.dhca import dispatch as D
from hera.dhca import protocol as P
from hera.privacy import gateway as G
from hera.privacy import control_scan as CS
from hera.privacy.gateway import Destination, Gateway, Segment
from hera.privacy.labels import content_hash
from hera.privacy.scanners import BLOCKING, default_scanners
from hera.privacy.scanners.pii import luhn_ok
from hera.types import Label, RepoClass

from test_dhca_dispatch import FakeClock, one  # noqa: F401  (one is a fixture)
from test_gateway_worker import Env, certs, endpoint  # noqa: F401  (certs is a fixture)

CARD = "4111111111111111"                                  # the classic Luhn-valid test card number
assert luhn_ok(CARD)
SCANNERS = default_scanners()
JOB = "0f1e2d3c-4b5a-4987-a6b5-c4d3e2f1a0b9"
TASK = "1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"
NONCE = "ab" * 32
SPEC = "cd" * 32
CARD_NONCE = CARD + "ab" * 24                             # valid 64 hex, but a card-shaped digit run
CARD_UUID = "41111111-1111-4115-a111-ab0000000000"        # digits 4111111111114115 (Luhn-valid) across dashes
CARD_TASK = "41111111-1111-1111-0000-000000000000"        # a user's UUID-shaped task id holding a card


def blocks(data: bytes) -> bool:
    found = [str(n) for s in SCANNERS for n in s(data)]
    return bool(found) and bool(BLOCKING(found))


def control_label(data: bytes) -> Label:
    """The label `label_control` writes, built by hand (for headers the codec would refuse)."""
    h = content_hash(data)
    return Label(P.CONTROL_ID_PREFIX + h, RepoClass.PUBLIC, h, (), (P.CONTROL_ORIGIN,))


def view(data: bytes, *, dest=None, envelope=P.envelope, index=0, label=None) -> bytes:
    dest = dest or Destination("w", "https://pc-1.lan.invented:8443/v1/dhca",
                               worker=G.WorkerEndpoint("00" * 32, "c.crt", "c.key"))
    label = label or control_label(data)
    seg = Segment(label.artefact_id, data)
    return Gateway._scan_view(dest, envelope, index, seg, label, False)


def card_number(multiple_of: int = 1) -> int:
    """A 16-digit, Luhn-valid, Visa-prefixed number that is a multiple of `multiple_of`."""
    n = (4_000_000_000_000_000 // multiple_of + 1) * multiple_of
    while not luhn_ok(str(n)):
        n += multiple_of
    assert len(str(n)) == 16 and str(n)[0] == "4"
    return n


# ---------------------------------------------------------------- the type table

def test_the_typed_kinds_are_exactly_hash_uuid_and_nonce():
    assert [k for k, _ in P.SCAN_PLACEHOLDERS] == [P.ARTIFACT_HASH, P.SHA256, P.NONCE, P.UUID]
    holders = [ph for _, ph in P.SCAN_PLACEHOLDERS]
    assert len(set(holders)) == len(holders)
    for ph in holders:                                     # a placeholder is never itself a value
        assert not any(k.pattern.fullmatch(ph) for k, _ in P.SCAN_PLACEHOLDERS)
        assert not blocks(json.dumps(ph).encode("ascii"))


def test_scan_copy_replaces_only_typed_fields_and_keeps_the_rest_byte_for_byte():
    msg = P.OfferRequest(job_id=JOB, task_id=TASK, worker_id="pc-1", epoch=7, lease_nonce=NONCE,
                         attempt_no=2, ttl_ms=90_000, job_spec_hash=SPEC)
    copy = json.loads(P.scan_copy(P.encode(msg)))
    assert copy == {"kind": "offer", "v": 1, "job_id": "typed-uuid", "task_id": TASK,
                    "worker_id": "pc-1", "epoch": 7, "lease_nonce": "typed-nonce", "attempt_no": 2,
                    "ttl_ms": 90_000, "job_spec_hash": "typed-artifact-hash"}
    put = P.encode(P.BlobPutRequest(hash=SPEC, offset=0, length=5, slice_sha256=NONCE))
    assert json.loads(P.scan_copy(put)) == {"kind": "blob/put", "v": 1, "hash": "typed-artifact-hash",
                                            "offset": 0, "length": 5, "slice_sha256": "typed-sha256"}


def test_scan_copy_returns_replies_and_undecodable_bytes_unchanged():
    reply = P.encode(P.BlobHasReply(hash=CARD_NONCE, present=False, size=0, committed=0))
    assert P.scan_copy(reply) == reply                     # only coordinator requests
    for raw in (b"", b"not json", b'{"kind":"poll"}', P.encode(P.ProbeRequest(worker_id="a")) + b" "):
        assert P.scan_copy(raw) == raw
    with pytest.raises(TypeError):
        P.scan_copy("text")


# ---------------------------------------------------------------- 100,000 random hashes

def _headers(rng: random.Random):
    """100,000 request headers, each carrying one fresh random SHA-256 in a hash-typed field (and
    random UUIDs in the UUID-typed ones), over every request kind that has such a field."""
    def h() -> str:
        return rng.getrandbits(256).to_bytes(32, "big").hex()

    def u() -> str:
        return str(uuid.UUID(int=rng.getrandbits(128), version=4))
    makers = (
        lambda x: P.OfferRequest(job_id=u(), task_id=TASK, worker_id="pc-1", epoch=3, lease_nonce=NONCE,
                                 attempt_no=1, ttl_ms=90_000, job_spec_hash=x),
        lambda x: P.OfferRequest(job_id=u(), task_id=TASK, worker_id="pc-1", epoch=3, lease_nonce=x,
                                 attempt_no=1, ttl_ms=90_000, job_spec_hash=SPEC),
        lambda x: P.PollRequest(job_id=u(), epoch=3, lease_nonce=x),
        lambda x: P.ResultRequest(job_id=u(), epoch=3, lease_nonce=x),
        lambda x: P.ReleaseRequest(job_id=u(), epoch=3, lease_nonce=x, reason="accepted"),
        lambda x: P.BlobHasRequest(hash=x),
        lambda x: P.BlobPutRequest(hash=x, offset=0, length=1, slice_sha256=SPEC),
        lambda x: P.BlobPutRequest(hash=SPEC, offset=0, length=1, slice_sha256=x),
        lambda x: P.BlobGetRequest(hash=x, offset=0, length=1),
    )
    for i in range(100_000):
        yield P.encode(makers[i % len(makers)](h()))


def test_100000_random_hashes_in_typed_fields_give_zero_refusals():
    refused = [hdr for hdr in _headers(random.Random(20261123)) if blocks(view(hdr))]
    assert refused == []


def test_the_same_random_hashes_scanned_raw_would_be_refused():
    """Control: the problem is real at this sample size, so zero above is not luck (about 1 in 550)."""
    raw = sum(blocks(hdr) for _, hdr in zip(range(20_000), _headers(random.Random(20261123))))
    assert raw >= 5


# ---------------------------------------------------------------- what still blocks

def _base(cls):
    return {
        P.ProbeRequest: dict(worker_id="pc-1"),
        P.OfferRequest: dict(job_id=JOB, task_id=TASK, worker_id="pc-1", epoch=3, lease_nonce=NONCE,
                             attempt_no=1, ttl_ms=90_000, job_spec_hash=SPEC),
        P.PollRequest: dict(job_id=JOB, epoch=3, lease_nonce=NONCE),
        P.ResultRequest: dict(job_id=JOB, epoch=3, lease_nonce=NONCE),
        P.ReleaseRequest: dict(job_id=JOB, epoch=3, lease_nonce=NONCE, reason="failed"),
        P.BlobHasRequest: dict(hash=SPEC),
        P.BlobPutRequest: dict(hash=SPEC, offset=0, length=1, slice_sha256=SPEC),
        P.BlobGetRequest: dict(hash=SPEC, offset=0, length=1),
    }[cls]


def _untyped_card_cases():
    """Every untyped field of every request kind that can hold a 13-to-19 digit value."""
    typed = [k for k, _ in P.SCAN_PLACEHOLDERS]
    out = []
    for kind in sorted(P.REQUEST_KINDS):
        cls = P.MESSAGES[kind]
        for f in fields(cls):
            k = f.metadata["kind"]
            if any(k is t for t in typed):
                continue
            if k is P.WORKER_ID:
                out.append((cls, f.name, CARD))
            elif k is P.TASK_ID:
                out.append((cls, f.name, CARD_TASK))
            elif k.name == "int" and k.hi >= 10 ** 16:
                out.append((cls, f.name, card_number(P.SLICE_BYTES if f.name == "offset" else 1)))
    return out


UNTYPED = _untyped_card_cases()


def test_the_untyped_cases_cover_worker_ids_and_large_integers():
    names = {(c.KIND, n) for c, n, _ in UNTYPED}
    assert {("probe", "worker_id"), ("offer", "worker_id"), ("offer", "task_id"), ("offer", "epoch"), ("poll", "epoch"),
            ("blob/put", "offset"), ("blob/get", "offset")} <= names


@pytest.mark.parametrize("cls,name,value", UNTYPED, ids=[f"{c.KIND}.{n}" for c, n, _ in UNTYPED])
def test_a_card_in_any_untyped_header_field_still_blocks(cls, name, value):
    header = P.encode(cls(**{**_base(cls), name: value}))
    assert blocks(view(header))
    assert str(value).encode() in P.scan_copy(header)


def _stuffed(field_name: str, bad: str) -> bytes:
    """A poll or offer header whose `field_name` holds `bad`, which the codec would refuse."""
    good = P.encode(P.OfferRequest(**_base(P.OfferRequest)))
    obj = json.loads(good)
    obj[field_name] = bad
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("ascii")


BAD_TYPED = [
    ("lease_nonce", CARD),                                 # too short
    ("lease_nonce", CARD + "AB" * 24),                     # upper-case hex
    ("job_spec_hash", CARD + "ab" * 24 + "a"),             # 65 characters
    ("job_spec_hash", CARD + "-" + "ab" * 23 + "a"),       # not hex
    ("job_id", CARD + "-1111-4111-a111-ab00000000"),       # not a UUID
    ("task_id", CARD_UUID.upper()),                        # upper-case UUID
]


@pytest.mark.parametrize("name,bad", BAD_TYPED)
def test_a_card_in_a_typed_field_that_does_not_validate_still_blocks(name, bad):
    header = _stuffed(name, bad)
    with pytest.raises(P.ProtocolError):
        P.decode(header)
    assert bad.encode() in P.scan_copy(header)              # the bad value is scanned as-is
    assert blocks(view(header))


@pytest.mark.parametrize("name,bad", BAD_TYPED[:3])
def test_through_send_a_stuffed_typed_field_is_refused_and_nothing_leaves(conn, certs, posts, name, bad):
    e = gw_env(conn, certs)
    header = _stuffed(name, bad)
    e.labels.put(control_label(header))                    # planted past label_control on purpose
    r = e.gw.send("w", [Segment(P.CONTROL_ID_PREFIX + content_hash(header), header)],
                  purpose="dhca:offer", envelope=P.envelope)
    assert not r.sent and r.reason == "restricted data finding"
    assert posts == [] and e.connects == []


def test_scan_copy_validates_each_value_against_its_type():
    """`placeholder` itself checks the value against its type."""
    assert CS.placeholder("nonce", NONCE) == "typed-nonce"
    assert CS.placeholder("nonce", CARD) is None
    assert CS.placeholder("artifact_hash", SPEC.upper()) is None
    assert CS.placeholder("uuid", JOB) == "typed-uuid"
    assert CS.placeholder("uuid", JOB.upper()) is None
    assert CS.placeholder("sha256", 12345) is None
    assert CS.placeholder("worker_id", "abc") is None      # untyped kinds are never placeholdered
    assert CS.placeholder("task_id", TASK) is None         # a task id may be user text
    assert CS.placeholder("version", "1") is None


# ---------------------------------------------------------------- through the gateway

@pytest.fixture
def posts(monkeypatch):
    calls, real = [], Gateway._post

    def spy(gw, dest, payload, **kw):
        calls.append((dest.name, payload))
        if dest.worker is None:
            raise AssertionError("a test reached a non-worker network send")
        return real(gw, dest, payload, **kw)
    monkeypatch.setattr(Gateway, "_post", spy)
    return calls


def gw_env(conn, certs):
    e = Env(conn, certs, scanners=SCANNERS)
    e.gw.blocking = BLOCKING
    return e


def test_a_card_shaped_nonce_and_uuid_are_sent_and_the_sent_bytes_are_the_real_header(conn, certs, posts):
    e = gw_env(conn, certs)
    header = P.encode(P.OfferRequest(job_id=CARD_UUID, task_id=TASK, worker_id="pc-1", epoch=3,
                                     lease_nonce=CARD_NONCE, attempt_no=1, ttl_ms=90_000,
                                     job_spec_hash=CARD_NONCE))
    assert blocks(header)                                  # raw, the scanner would refuse it
    lab = P.label_control(e.labels, header, allowed_hashes={CARD_NONCE})
    r = e.gw.send("w", [Segment(lab.artefact_id, header)], purpose="dhca:offer", envelope=P.envelope)
    assert r.sent, r.reason
    assert posts == [("w", header + b"\n")]
    (_, _, _, body, _), = e.requests()
    assert body == header + b"\n" and b"typed-" not in body
    row = e.rows()[-1]
    assert row["decision"] == "sent" and row["payload_hash"] == content_hash(header + b"\n")


def test_a_card_in_the_worker_id_is_still_refused_through_send(conn, certs, posts):
    e = gw_env(conn, certs)
    header = P.encode(P.ProbeRequest(worker_id=CARD))
    lab = P.label_control(e.labels, header, allowed_hashes=set())
    r = e.gw.send("w", [Segment(lab.artefact_id, header)], purpose="dhca:probe", envelope=P.envelope)
    assert not r.sent and r.reason == "restricted data finding"
    assert posts == [] and e.connects == []


def test_a_slice_with_card_shaped_content_still_blocks(conn, certs, posts):
    e = gw_env(conn, certs)
    body = f"invented customer card {CARD[:4]} {CARD[4:8]} {CARD[8:12]} {CARD[12:]}\n".encode()
    header = P.encode(P.BlobPutRequest(hash=SPEC, offset=0, length=len(body), slice_sha256=content_hash(body)))
    lab = P.label_control(e.labels, header, allowed_hashes={SPEC})
    sl = e.label(f"slice:{SPEC}:0", "pub", body)
    r = e.gw.send("w", [Segment(lab.artefact_id, header), sl], purpose="dhca:blob/put", envelope=P.envelope)
    assert not r.sent and r.reason == "restricted data finding"
    assert posts == [] and e.connects == []
    assert view(body, index=1, label=Label(sl.artefact_id, RepoClass.PUBLIC, content_hash(body))) is body


def test_a_slice_that_is_a_control_header_is_scanned_in_full():
    """Only segment 1 is ever a header: the same bytes as segment 2 are scanned as they are."""
    header = P.encode(P.PollRequest(job_id=JOB, epoch=3, lease_nonce=CARD_NONCE))
    assert view(header, index=1) is header and blocks(header)


def test_non_worker_paths_scan_the_real_bytes(conn, certs, posts):
    header = P.encode(P.PollRequest(job_id=JOB, epoch=3, lease_nonce=CARD_NONCE))
    remote = Destination("api", "https://api.invented.example/v1")
    assert view(header, dest=remote) is header                         # not a worker destination
    assert view(header, envelope=None) is header                       # not the DHCA envelope
    assert view(header, envelope=None) is header                       # no envelope at all
    plain = Label("a", RepoClass.PUBLIC, content_hash(header))
    assert view(header, label=plain) is header                         # not a control label
    for wrong in (Label(P.CONTROL_ID_PREFIX + content_hash(header), RepoClass.PROPRIETARY,
                        content_hash(header), (), (P.CONTROL_ORIGIN,)),
                  Label(P.CONTROL_ID_PREFIX + content_hash(header), RepoClass.PUBLIC,
                        content_hash(header), (), ("artifact:x",)),
                  Label(P.CONTROL_ID_PREFIX + content_hash(header), RepoClass.PUBLIC,
                        content_hash(header), (), (P.CONTROL_ORIGIN, "artifact:x"))):
        assert view(header, label=wrong) is header                     # not label_control's label
    other = P.encode(P.PollRequest(job_id=JOB, epoch=4, lease_nonce=NONCE))
    assert view(header, label=control_label(other)) is header          # id names other bytes

    e = gw_env(conn, certs)
    e.gw.add_destination(remote, key="api")
    lab = P.label_control(e.labels, header, allowed_hashes=set())
    for name, env_fn in (("api", P.envelope), ("w", None)):
        r = e.gw.send(name, [Segment(lab.artefact_id, header)], purpose="dhca:poll", envelope=env_fn)
        assert not r.sent and r.reason == "restricted data finding", name
    seg = e.label("plain-artefact", "pub", header)                     # same bytes, ordinary label
    r = e.gw.send("w", [seg], purpose="dhca:poll", envelope=P.envelope)
    assert not r.sent and r.reason == "restricted data finding"
    assert posts == []


def test_send_tool_is_never_given_the_typed_view():
    header = P.encode(P.PollRequest(job_id=JOB, epoch=3, lease_nonce=CARD_NONCE))
    w = Destination("w", "https://pc-1.lan.invented:8443/v1/dhca",
                    worker=G.WorkerEndpoint("00" * 32, "c.crt", "c.key"))
    lab = control_label(header)
    assert Gateway._scan_view(w, P.envelope, 0, Segment(lab.artefact_id, header), lab, True) is header


# ---------------------------------------------------------------- the offer's task id (Fable review)

def test_the_offer_task_id_is_typed_apart_from_placeholdered_uuids():
    task = {f.name: f.metadata["kind"] for f in fields(P.OfferRequest)}["task_id"]
    assert task is P.TASK_ID and all(task is not k for k, _ in P.SCAN_PLACEHOLDERS)


def test_a_card_shaped_user_task_id_is_carried_verbatim_and_so_blocks():
    assert D.wire_task_id(CARD_TASK) == CARD_TASK
    header = P.encode(P.OfferRequest(**{**_base(P.OfferRequest), "task_id": D.wire_task_id(CARD_TASK)}))
    assert CARD_TASK.encode() in P.scan_copy(header) and blocks(view(header))


def test_through_send_a_card_shaped_task_id_is_refused_and_nothing_leaves(conn, certs, posts):
    e = gw_env(conn, certs)
    header = P.encode(P.OfferRequest(**{**_base(P.OfferRequest), "task_id": CARD_TASK}))
    lab = P.label_control(e.labels, header, allowed_hashes={SPEC})
    r = e.gw.send("w", [Segment(lab.artefact_id, header)], purpose="dhca:offer", envelope=P.envelope)
    assert not r.sent and r.reason == "restricted data finding"
    assert posts == [] and e.connects == []


def test_a_job_with_a_card_shaped_task_id_never_offers_it_to_a_worker(one):
    c, svc, bridge, _ = one
    out = c.dispatcher(FakeClock()).run_job(replace(c.job(), task_id=CARD_TASK))
    assert out.state == "BLOCKED"                                     # refused by the gateway's scan
    assert [m for m in bridge.requests if m.KIND == "offer"] == []
    rows = c.conn.execute("SELECT decision, reason FROM transmissions WHERE purpose='dhca:offer'").fetchall()
    assert rows and all(tuple(r) == ("blocked", "restricted data finding") for r in rows)


def test_derived_task_ids_are_coordinator_made_and_never_blocked():
    rng = random.Random(4242)
    names = [f"task-{rng.getrandbits(64):016x}" for _ in range(5_000)]
    for name in names:
        w = D.wire_task_id(name)
        assert w != name and P.TASK_ID.pattern.fullmatch(w)
        assert not blocks(P.encode(P.OfferRequest(**{**_base(P.OfferRequest), "task_id": w})))
    assert D.wire_task_id(names[0]) == D.wire_task_id(names[0])          # deterministic


def test_a_derived_task_id_the_scanners_would_block_is_derived_again():
    import hashlib
    first = lambda n: str(D.uuid.UUID(bytes=hashlib.sha256(n.encode()).digest()[:16], version=4))
    name = next(f"invented-{i}" for i in range(200_000) if blocks(json.dumps(first(f"invented-{i}")).encode()))
    w = D.wire_task_id(name)
    assert w != first(name) and not blocks(json.dumps(w).encode())


# ---------------------------------------------------------------- W4.G2: the gateway owns the copy

def test_no_caller_can_supply_a_copy_function(conn, certs, posts):
    """Fable's W4.G2 finding: a per-send copy function let a caller make the scanners read b""."""
    import inspect
    assert not hasattr(G, "ControlScan")
    for fn in (Gateway.send, Gateway.__init__, Gateway._decide, Gateway._scan_view):
        assert not ({"control_scan", "copy", "scan_copy"} & set(inspect.signature(fn).parameters))
    assert P.scan_copy is CS.scan_copy                                  # protocol re-exports privacy's
    e = gw_env(conn, certs)
    header = P.encode(P.PollRequest(job_id=JOB, epoch=3, lease_nonce=NONCE))
    lab = P.label_control(e.labels, header, allowed_hashes=set())
    with pytest.raises(TypeError):
        e.gw.send("w", [Segment(lab.artefact_id, header)], purpose="dhca:poll", envelope=P.envelope,
                  control_scan=object())
    assert posts == []


CARD_TEXT = f"invented customer card {CARD[:4]} {CARD[4:8]} {CARD[8:12]} {CARD[12:]}".encode()


@pytest.mark.parametrize("prefix,origin", [("x:", "anything"), ("x:", P.CONTROL_ORIGIN),
                                           (P.CONTROL_ID_PREFIX, "anything"),
                                           ("dhca-control", P.CONTROL_ORIGIN)])
def test_a_forged_label_with_another_prefix_or_origin_is_never_placeholdered(conn, certs, posts, prefix, origin):
    header = P.encode(P.PollRequest(job_id=JOB, epoch=3, lease_nonce=CARD_NONCE))
    h = content_hash(header)
    lab = Label(prefix + h, RepoClass.PUBLIC, h, (), (origin,))
    assert view(header, label=lab) is header
    e = gw_env(conn, certs)
    e.labels.put(lab)
    r = e.gw.send("w", [Segment(lab.artefact_id, header)], purpose="dhca:poll", envelope=P.envelope)
    assert not r.sent and r.reason == "restricted data finding" and posts == []


@pytest.mark.parametrize("data", [
    CARD_TEXT,                                                           # not JSON at all
    json.dumps({"kind": "poll", "v": 1, "note": CARD}, sort_keys=True, separators=(",", ":")).encode(),
    json.dumps({"kind": "poll", "v": 1, "job_id": JOB, "lease_nonce": NONCE, "epoch": int(CARD)},
               sort_keys=True, separators=(",", ":")).encode(),
    json.dumps({"kind": "poll", "v": 1, "lease_nonce": CARD}, separators=(",", ":")).encode(),
])
def test_a_forged_control_label_on_card_text_still_blocks(conn, certs, posts, data):
    """Even under the real prefix and origin (LabelStore.put takes any label), only validated typed
    fields of a canonical request ever change; the rest is scanned as it is."""
    e = gw_env(conn, certs)
    lab = control_label(data)
    e.labels.put(lab)
    assert CARD.encode() in view(data) or CARD[:4].encode() in view(data)
    r = e.gw.send("w", [Segment(lab.artefact_id, data)], purpose="dhca:poll", envelope=P.envelope)
    assert not r.sent and r.reason == "restricted data finding" and posts == []


def test_a_typed_view_send_must_leave_as_exactly_the_framed_header(conn, certs, posts):
    e = gw_env(conn, certs)
    header = P.encode(P.PollRequest(job_id=JOB, epoch=3, lease_nonce=CARD_NONCE))
    lab = P.label_control(e.labels, header, allowed_hashes=set())
    seg = Segment(lab.artefact_id, header)
    for env_fn in (lambda segs: segs[0].data + b"\n" + CARD_TEXT, lambda segs: CARD_TEXT,
                   lambda segs: segs[0].data):
        r = e.gw.send("w", [seg], purpose="dhca:poll", envelope=env_fn)
        assert not r.sent and r.reason == "envelope error"
    assert posts == []
    r = e.gw.send("w", [seg], purpose="dhca:poll", envelope=lambda segs: segs[0].data + b"\n")
    assert r.sent and posts == [("w", header + b"\n")]


def test_the_privacy_field_table_is_the_codec_s(monkeypatch):
    P._check_scan_table()
    bad = {k: dict(v) for k, v in CS.REQUEST_FIELDS.items()}
    bad["offer"]["task_id"] = "uuid"                                    # the W4.G review hole
    monkeypatch.setattr(CS, "REQUEST_FIELDS", bad)
    with pytest.raises(RuntimeError):
        P._check_scan_table()


def test_privacy_control_scan_imports_only_the_standard_library():
    import ast
    tree = ast.parse(open(CS.__file__, encoding="utf-8").read())
    names = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    names |= {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert names <= {"__future__", "json", "re"}
