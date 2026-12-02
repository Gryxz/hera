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


# ================================================================ T03: the nine record types

def _h(name: str) -> str:
    return hashlib.sha256(name.encode("ascii")).hexdigest()


def _checkpoint(**kw):
    base = dict(job=_h("job"), state=_h("state"), momentum=_h("momentum"), predecessor=_h("pred"),
                bundle=_h("bundle"), eval_report=_h("eval_report"), round=3, lineage=0, steps_total=30,
                wire_bytes_total=1000, probe_loss_e6=500_000, momentum_reset=False, accepted_slots=(0, 2),
                rejected_slots=(1,), coordinator_id="coord-a", salt=0)
    base.update(kw)
    return R.CheckpointManifest(**base)


def _score(i, n):
    return R.CandidateScore(index=i, probe_loss_e6=1, probe_correct=1, probe_n=2, canary_loss_e6=3,
                            regress_loss_e6=4, heldout_correct=n // 2, heldout_n=n, heldout_pass=(True,) * n)


def _one_of_each():
    return [
        R.example_job(),
        R.RoundSpec(job=_h("job"), base_checkpoint=_h("c"), state=_h("s"), shard=_h("sh"), round=1, slot=0,
                    attempt=0, steps_h=10, shard_examples=40, salt=0),
        R.TrainReceipt(job=_h("job"), round_spec=_h("rs"), state=_h("s"), delta=_h("d"), round=1, slot=0,
                       steps_done=10, examples=40, tok_count=1000, loss_first_e6=900_000, loss_last_e6=-5,
                       wall_ms=1000, peak_mem_mb=100, backend="fake", compute_dtype="fp32",
                       trainer_version="1.0", yielded=False),
        R.PreflightReport(base_model=_h("b"), backend="mlx", compute_dtype="bf16", device_ok=True,
                          mem_total_mb=16000, mem_free_mb=8000, model_load_ms=500, steps_per_ks=1000,
                          tok_per_s=900, peak_mem_mb=100, vocab_probe=_h("probe")),
        R.EvalRequest(job=_h("job"), n_candidates=2, sets=("canary", "heldout", "probe"), salt=0),
        R.EvalReport(job=_h("job"), request=_h("req"), backend="torch-cpu", scores=(_score(0, 3), _score(1, 0))),
        _checkpoint(),
        R.HeadAnnouncement(job=_h("job"), checkpoint=_h("c"), round=3, seq=1, coordinator_id="coord-a", salt=0),
        R.Handover(job=_h("job"), from_checkpoint=_h("a"), adopted_checkpoint=_h("b"), own_eval_report=_h("e"),
                   verified_rounds=3, lineage=1, recomputed_ok=True, from_coordinator="coord-a",
                   to_coordinator="coord-b", salt=0),
    ]


def test_every_record_round_trips():
    recs = _one_of_each()
    assert {type(r).KIND for r in recs} == set(R.RECORDS) - {"dacp/test"}
    assert len(recs) == 9
    for r in recs:
        assert R.decode(R.encode(r)) == r


def test_job_extra_checks():
    bad = [
        dict(layer_from=3, layer_to=1),
        dict(min_steps=11),
        dict(min_accept=5),
        dict(spot_num=5, spot_den=4),
        dict(label_ids=(1,)),
        dict(targets=("v_proj", "q_proj")),
        dict(round_deadline_ms=999),
    ]
    for kw in bad:
        with pytest.raises(P.ProtocolError):
            R.example_job(**kw)
    for kw in (dict(min_accept=0), dict(spot_den=0, spot_num=0), dict(label_ids=(2, 2)), dict(targets=()),
               dict(targets=("q_proj", "q_proj")), dict(steps_h=0, min_steps=0), dict(batch=0),
               dict(rounds_max=0), dict(round_deadline_ms=86_400_001)):
        with pytest.raises(P.ProtocolError):
            R.example_job(**kw)
    R.example_job(round_deadline_ms=1000)
    R.example_job(round_deadline_ms=86_400_000)


def test_example_job_matches_the_ticket():
    j = R.example_job()
    assert j.base_model == _h("base_model") and j.seed == "0" * 62 + "01" and j.slots == 4
    assert len(R.encode(j)) < 4096


def test_job_created_ms_round_trips_current_unix_milliseconds():
    created_ms = 1_796_000_000_000
    job = R.example_job(created_ms=created_ms)
    assert R.decode(R.encode(job), kind="dacp/job").created_ms == created_ms


@pytest.mark.parametrize("created_ms", [-1, 2 ** 53])
def test_job_created_ms_refuses_values_outside_its_bound(created_ms):
    with pytest.raises(P.ProtocolError):
        R.example_job(created_ms=created_ms)


def test_checkpoint_genesis_rules():
    genesis = dict(round=0, predecessor=None, bundle=None, eval_report=None, accepted_slots=(),
                   rejected_slots=(), momentum_reset=False)
    _checkpoint(**genesis)
    for kw in (dict(genesis, predecessor=_h("p")), dict(genesis, bundle=_h("b")),
               dict(genesis, accepted_slots=(0,)), dict(genesis, momentum_reset=True),
               dict(bundle=None), dict(eval_report=None), dict(predecessor=None),
               dict(accepted_slots=(0, 1), rejected_slots=(1,)), dict(accepted_slots=()),
               dict(accepted_slots=(2, 0)), dict(accepted_slots=(0, 0)),
               dict(heldout_correct=1), dict(heldout_n=1), dict(heldout_correct=3, heldout_n=2)):
        with pytest.raises(P.ProtocolError):
            _checkpoint(**kw)
    _checkpoint(heldout_correct=2, heldout_n=2)


def test_receipt_and_eval_report_checks():
    r = _one_of_each()
    with pytest.raises(P.ProtocolError):
        replace(r[2], steps_done=-1)
    with pytest.raises(P.ProtocolError):
        R.EvalReport(job=_h("j"), request=_h("r"), backend="fake", scores=(_score(1, 1),))
    with pytest.raises(P.ProtocolError):
        R.EvalReport(job=_h("j"), request=_h("r"), backend="fake",
                     scores=(replace(_score(0, 2), heldout_pass=(True,)),))


def test_no_field_can_hold_free_text():
    allowed = {"int", "bool", "enum", "tuple", "artifact_hash", "sha256", "nonce", "uuid", "worker_id", "version"}
    import dataclasses
    seen = 0
    for cls in [*R.RECORDS.values(), R.CandidateScore]:
        for f in dataclasses.fields(cls):
            kind = f.metadata["kind"]
            assert kind.name in allowed, (cls.__name__, f.name)
            if kind.name == "tuple" and isinstance(kind.item, type):
                for g in dataclasses.fields(kind.item):
                    assert g.metadata["kind"].name in allowed
            seen += 1
    assert seen > 100


def test_artifact_refs_of_checkpoint():
    c = _checkpoint()
    assert R.artifact_refs(c) == (c.job, c.state, c.momentum, c.predecessor, c.bundle, c.eval_report)
    assert R.artifact_refs(_checkpoint(round=0, predecessor=None, bundle=None, eval_report=None,
                                       accepted_slots=(), rejected_slots=())) == (_h("job"), _h("state"),
                                                                                 _h("momentum"))


def test_caps():
    big = R.EvalReport(job=_h("j"), request=_h("r"), backend="fake", scores=tuple(_score(i, 4096) for i in range(9)))
    with pytest.raises(R.RecordError):
        R.encode(big)
    ok = R.EvalReport(job=_h("j"), request=_h("r"), backend="fake", scores=tuple(_score(i, 500) for i in range(9)))
    assert R.decode(R.encode(ok)) == ok
    assert R.CAPS["dacp/job"] == 16384 and R.CAPS["dacp/eval-report"] == 65536


def test_eval_request_takes_one_to_nine_candidates():
    """Design section 4.2: `n_candidates` is 1..9 (the head plus at most eight slots)."""
    ok = dict(job="a" * 64, sets=("probe",), salt=0)
    for n in (1, 9):
        r = R.EvalRequest(n_candidates=n, **ok)
        assert R.decode(R.encode(r)) == r
    for n in (0, 10, 65535):
        with pytest.raises(P.ProtocolError):
            R.EvalRequest(n_candidates=n, **ok)
    with pytest.raises(R.RecordError):
        R.decode(R.encode(R.EvalRequest(n_candidates=9, **ok)).replace(b'"n_candidates":9', b'"n_candidates":10'))


# ================================================================ field names versus the secret scanner (DR6)

def test_no_field_name_reads_as_a_credential():
    """A key such as `tokens_train` followed by a hash is read by the gateway's secret scanner as an assigned
    secret, and no salt can change a key name. So no record field may contain one of the scanner's key words."""
    import dataclasses
    for cls in [*R.RECORDS.values(), R.CandidateScore]:
        for f in dataclasses.fields(cls):
            assert R.CREDENTIAL_WORDS.search(f.name) is None, (cls.__name__, f.name)
    for word in ("password", "passwd", "secret", "token", "api_key", "apikey", "api-key", "TOKENS_train"):
        assert R.CREDENTIAL_WORDS.search(word)
    for word in ("train_set", "label_ids", "tok_count", "tok_per_s", "vocab_probe", "spot_key"):
        assert R.CREDENTIAL_WORDS.search(word) is None


def test_register_refuses_a_credential_like_field_name():
    @dataclass(frozen=True)
    class _Bad(P.Message):
        KIND: ClassVar[str] = "dacp/bad"
        label_tokens: int = P.field_of(R.COUNT)
        salt: int = P.field_of(R.SALT)

    with pytest.raises(R.RecordError):
        R.register(_Bad)
    assert "dacp/bad" not in R.RECORDS
