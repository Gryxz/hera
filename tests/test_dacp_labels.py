"""T11: recording and labelling coordinator-written artifacts. Invented data only."""
import array

import pytest

from hera.artifacts import index
from hera.artifacts.store import LocalArtifactStore
from hera.dacp import labels as L
from hera.dacp import records, tensorfile
from hera.privacy.gateway import Gateway
from hera.privacy.grants import GrantStore
from hera.privacy.labels import LabelStore
from hera.privacy.scanners import BLOCKING, default_scanners
from hera.types import Label, RepoClass

NOW = 1000.0
H = "ab" * 32


@pytest.fixture
def env(conn, tmp_path):
    store = LocalArtifactStore(tmp_path / "store")
    gw = Gateway(conn, LabelStore(conn), GrantStore(conn), {}, scanners=default_scanners(), blocking=BLOCKING,
                 resolver=lambda h, p: ["10.0.0.5"], clock=lambda: NOW)
    return conn, store, gw


def parent(env, cls=RepoClass.PUBLIC, data=b"parent bytes"):
    conn, store, _ = env
    h = store.put(data)
    index.record(conn, store, h, kind="dataset", label=cls, origin="local:cli")
    return index.label_id(h), h


def rec():
    # not the job manifest: its field `tokens_train` + a hash trips `secret:generic_assignment` (see ledger)
    return records.HeadAnnouncement(job="cd" * 32, checkpoint="ef" * 32, round=1, seq=1, coordinator_id="coord-a",
                                    salt=0)


def count(conn):
    return conn.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0]


def test_record_public_refuses_a_non_public_parent(env):
    conn, store, _ = env
    pid, _ = parent(env, RepoClass.PERSONAL)
    before = count(conn)
    with pytest.raises(L.LabelRefused):
        L.record_public(conn, store, b"child", kind="config", parents=[pid])
    assert count(conn) == before
    from hera.dhca.transfer import content_hash
    assert index.get(conn, content_hash(b"child")) is None


def test_record_public_refuses_an_unlabelled_parent(env):
    conn, store, _ = env
    with pytest.raises(L.LabelRefused):
        L.record_public(conn, store, b"child", kind="config", parents=["artifact:" + H])
    with pytest.raises(L.LabelRefused):
        L.record_public(conn, store, b"child", kind="config", parents=["slice:" + H])


def test_record_public_labels_and_derives(env):
    conn, store, _ = env
    pid, _ = parent(env)
    h = L.record_public(conn, store, b"child", kind="config", parents=[pid])
    lab = LabelStore(conn).get(index.label_id(h))
    assert lab.repo_class is RepoClass.PUBLIC and lab.derived_from == (pid,)
    assert index.get(conn, h)["origin"] == L.ORIGIN
    L.require_public(conn, [h])


def test_put_record_salts_until_clean(env, monkeypatch):
    conn, store, gw = env
    real = L.blocked_by

    def fake(g):
        inner = real(g)
        seen = []

        def blocked(data):
            try:
                salt = records.decode(data).salt
            except Exception:
                return inner(data)           # the JSON-quoted digest
            seen.append(salt)
            return salt < 2
        return blocked
    monkeypatch.setattr(L, "blocked_by", fake)
    h, salted = L.put_record(conn, store, gw, rec(), kind="config", parents=[])
    assert salted.salt == 2
    assert records.decode(store.get(h)).salt == 2
    row = index.get(conn, h)
    assert row["label"] == "public" and row["kind"] == "config" and row["origin"] == "local:dacp"
    assert row["scanned_at"] is not None


def test_scan_raises_unsendable_when_the_scanner_blocks_the_body(env):
    conn, store, gw = env
    body = b"config\nAWS_SECRET_ACCESS_KEY=AKIAIOSFODNN7EXAMPLE\nghp_" + b"a1B2c3D4e5" * 4 + b"\n"
    h = L.record_public(conn, store, body, kind="config", parents=[])
    with pytest.raises(L.Unsendable) as e:
        L.scan(conn, store, gw, h)
    assert e.value.content_hash == h


def test_put_tensors_is_scanned_and_public(env):
    conn, store, gw = env
    t = {"l0.q_proj.b": ((2,), array.array("f", [1.0, 2.0]))}
    h = L.put_tensors(conn, store, gw, t, kind="checkpoint", parents=[])
    row = index.get(conn, h)
    assert row["label"] == "public" and row["scanned_at"] is not None
    assert tensorfile.decode(store.get(h))[0]["l0.q_proj.b"][1].tolist() == [1.0, 2.0]


def test_record_root_needs_a_human(env):
    conn, store, _ = env
    h = store.put(b"base model tree")
    with pytest.raises(ValueError):
        L.record_root(conn, store, h, kind="dataset", declared_public_by="rule:x")
    with pytest.raises(ValueError):
        L.record_root(conn, store, h, kind="dataset", declared_public_by="human:")
    assert index.get(conn, h) is None
    L.record_root(conn, store, h, kind="dataset", declared_public_by="human:connor")
    lab = LabelStore(conn).get(index.label_id(h))
    assert lab.repo_class is RepoClass.PUBLIC and lab.derived_from == ("dacp-import:human:connor",)
    assert index.get(conn, h)["origin"] == "local:dacp-import"


def test_labels_never_get_looser(env):
    conn, store, _ = env
    data = b"already proprietary"
    h = store.put(data)
    index.record(conn, store, h, kind="dataset", label=RepoClass.PROPRIETARY, origin="local:cli")
    assert L.record_public(conn, store, data, kind="dataset", parents=[]) == h
    assert LabelStore(conn).get(index.label_id(h)).repo_class is RepoClass.PROPRIETARY
    with pytest.raises(L.LabelRefused):
        L.require_public(conn, [h])
    with pytest.raises(L.LabelRefused):
        L.require_public(conn, ["cd" * 32])


# ---------------------------------------------------------------- field names versus the secret scanner

def _findings(gw, data):
    return [str(n) for s in gw.scanners for n in s(data)]


def test_the_field_name_rule_covers_the_scanners_key_words():
    # if the scanner's key-word list changes, this fails and `records.CREDENTIAL_WORDS` must follow it
    from hera.privacy.scanners import secrets
    assert "(?:" + records.CREDENTIAL_WORDS.pattern + ")" in secrets._ASSIGN.pattern


def test_the_old_field_names_are_what_the_scanner_flags(env):
    _, _, gw = env
    assert "secret:generic_assignment" in _findings(gw, b'{"tokens_train":"%s"}' % (b"3f" * 32))
    assert "secret:generic_assignment" in _findings(gw, b'{"label_tokens":[1234,5678,9012]}')
    assert "secret:generic_assignment" in _findings(gw, b'{"tokens":123456789,"x":1}')
    assert "secret:generic_assignment" not in _findings(gw, b'{"train_set":"%s"}' % (b"3f" * 32))


def test_no_record_type_gets_an_assignment_finding_even_with_large_values(env):
    _, _, gw = env
    big = 2 ** 40
    h = lambda s: __import__("hashlib").sha256(s.encode()).hexdigest()
    score = records.CandidateScore(index=0, probe_loss_e6=big, probe_correct=big, probe_n=big, canary_loss_e6=big,
                                   regress_loss_e6=big, heldout_correct=2, heldout_n=2, heldout_pass=(True, False))
    recs = [
        records.example_job(label_ids=tuple(range(10_000, 10_064)), created_ms=big),
        records.RoundSpec(job=h("j"), base_checkpoint=h("c"), state=h("s"), shard=h("sh"), round=1, slot=0,
                          attempt=0, steps_h=10, shard_examples=big, salt=0),
        records.TrainReceipt(job=h("j"), round_spec=h("rs"), state=h("s"), delta=h("d"), round=1, slot=0,
                             steps_done=10, examples=big, tok_count=big, loss_first_e6=big, loss_last_e6=big,
                             wall_ms=big, peak_mem_mb=big, backend="fake", compute_dtype="fp32",
                             trainer_version="1.0", yielded=False),
        records.PreflightReport(base_model=h("b"), backend="mlx", compute_dtype="fp16", device_ok=True,
                                mem_total_mb=big, mem_free_mb=big, model_load_ms=big, steps_per_ks=big,
                                tok_per_s=big, peak_mem_mb=big, vocab_probe=h("probe")),
        records.EvalRequest(job=h("j"), n_candidates=2, sets=("canary", "heldout", "probe"), salt=0),
        records.EvalReport(job=h("j"), request=h("r"), backend="fake", scores=(score,)),
        records.CheckpointManifest(job=h("j"), state=h("s"), momentum=h("m"), predecessor=h("p"), bundle=h("bu"),
                                   eval_report=h("e"), round=3, lineage=0, steps_total=big, wire_bytes_total=big,
                                   probe_loss_e6=big, momentum_reset=False, accepted_slots=(0, 2),
                                   rejected_slots=(1,), coordinator_id="coord-a", salt=0),
        rec(),
        records.Handover(job=h("j"), from_checkpoint=h("a"), adopted_checkpoint=h("b"), own_eval_report=h("e"),
                         verified_rounds=3, lineage=1, recomputed_ok=True, from_coordinator="coord-a",
                         to_coordinator="coord-b", salt=0),
    ]
    assert {type(r).KIND for r in recs} == set(records.RECORDS)
    for r in recs:
        found = _findings(gw, records.encode(r))
        assert not [f for f in found if f.startswith("secret:")], (type(r).KIND, found)


def test_a_job_manifest_is_put_scanned_and_clean(env):
    conn, store, gw = env
    pid, _ = parent(env)
    h, salted = L.put_record(conn, store, gw, records.example_job(), kind="config", parents=[pid])
    row = index.get(conn, h)
    assert row["label"] == "public" and row["scanned_at"] is not None
    assert LabelStore(conn).get(index.label_id(h)).restricted_findings == ()
    assert records.record_hash(salted) == h


def test_tree_paths_and_train_specs_do_not_read_as_assignments(env, tmp_path):
    # the file names of design 4.6 (`out/tokens.tok`, `shard.tok`, ...) and the entry name `tokenize` sit in a
    # tree manifest and a job spec, which are scanned as raw bytes too
    from hera.artifacts import manifest
    from hera.inference import encode_job_spec, train_spec
    _, store, gw = env
    root = tmp_path / "tree"
    for rel in ("job.json", "round.json", "eval.json", "state.hdt", "a.hdt", "shard.tok", "sets.tok", "cand/0.hdt",
                "out/delta.hdt", "out/receipt.json", "out/preflight.json", "out/eval-report.json", "out/tokens.tok"):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(b"invented " + rel.encode())
    found = _findings(gw, store.get(manifest.put_tree(store, root)))
    assert "secret:generic_assignment" not in found
    for entry in ("train", "eval", "preflight", "tokenize"):
        spec = encode_job_spec(train_spec(base_model="3f" * 32, tree="4e" * 32, entry=entry, backend="fake", wall_s=60))
        assert "secret:generic_assignment" not in _findings(gw, spec)


def test_put_tensors_can_leave_a_local_only_file_unscanned_and_it_then_cannot_be_sent(env):
    # scanning is slow (measured about 0.2 MB/s); a file that never leaves this machine (an evaluation candidate)
    # is stored unscanned, and the transfer layer refuses any unscanned artifact, so nothing is weakened
    from hera.dhca import transfer
    conn, store, gw = env
    t = {"l0.q_proj.b": ((2,), array.array("f", [1.0, 2.0]))}
    h = L.put_tensors(conn, store, gw, t, kind="checkpoint", parents=[], scan=False)
    row = index.get(conn, h)
    assert row["label"] == "public" and row["scanned_at"] is None
    with pytest.raises(transfer.TransferRefused):
        transfer.label_slice(LabelStore(conn), store, h, 0)
    L.scan(conn, store, gw, h)                               # scanning later makes it sendable
    assert index.get(conn, h)["scanned_at"] is not None
