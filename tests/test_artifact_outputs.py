"""INF.1 reference OutputRecorder, artifacts/outputs.py (docs/INFERENCE.md sections 5, 10). Invented data."""
import hashlib

import pytest

from hera.artifacts import LocalArtifactStore, index
from hera.artifacts.outputs import ArtifactOutputRecorder
from hera.inference import InferenceRefused, JobSpec, job_spec_hash, label_parents
from hera.interfaces import OutputRecorder
from hera.privacy.labels import LabelStore
from hera.store import db
from hera.types import Label, RepoClass

REPLY = b"invented reply: the toy function returns 42\n"


@pytest.fixture
def store(tmp_path):
    return LocalArtifactStore(tmp_path / "artifacts")


@pytest.fixture
def c(tmp_path):
    conn = db.connect(tmp_path / "state.sqlite")
    yield conn
    conn.close()


@pytest.fixture
def rec(c, store):
    return ArtifactOutputRecorder(c, store)


def indexed(c, store, data: bytes, cls, findings=()):
    """Put ``data`` in the store and index it with ``cls``; return its ``artifact:<hash>`` label id."""
    h = store.put(data)
    index.record(c, store, h, kind="dataset", label=cls, origin="local:test")
    if findings:
        old = LabelStore(c).get(index.label_id(h))
        LabelStore(c).put(Label(old.artefact_id, old.repo_class, h, tuple(findings), old.derived_from))
    return index.label_id(h)


def mirror(c, h):
    return LabelStore(c).get(index.label_id(h))


def test_recorder_satisfies_protocol(rec):
    assert isinstance(rec, ArtifactOutputRecorder)
    for name in ("check_parents", "record_output"):
        assert callable(getattr(rec, name)) and hasattr(OutputRecorder, name)


def test_unlabelled_parent_refused_by_both_methods(c, store, rec):
    good = indexed(c, store, b"invented prompt\n", RepoClass.PUBLIC)
    LabelStore(c).put(Label("task:toy:prompt", None, "c" * 64))            # a labels row with no class
    for parents in (["artifact:" + "f" * 64], [good, "artifact:" + "f" * 64], [good, "task:toy:prompt"], []):
        with pytest.raises(InferenceRefused) as e:
            rec.check_parents(parents)
        assert e.value.code == "unlabelled_input"
        with pytest.raises(InferenceRefused) as e:
            rec.record_output(REPLY, label_inputs=parents, origin="local:inference")
        assert e.value.code == "unlabelled_input"
    h = hashlib.sha256(REPLY).hexdigest()
    assert not store.has(h) and index.get(c, h) is None and mirror(c, h) is None      # nothing stored


def test_check_parents_returns_strictest_class(c, store, rec):
    pub = indexed(c, store, b"invented public text\n", RepoClass.PUBLIC)
    per = indexed(c, store, b"invented personal note\n", RepoClass.PERSONAL)
    pro = indexed(c, store, b"invented proprietary code\n", RepoClass.PROPRIETARY)
    sen = indexed(c, store, b"invented sensitive dump\n", RepoClass.SENSITIVE)
    assert rec.check_parents([pub]) == "public"
    assert rec.check_parents([pub, per]) == "personal"
    assert rec.check_parents([per, pro, pub]) == "proprietary"
    assert rec.check_parents([sen, pub]) == "sensitive"


def test_record_output_indexes_worker_output_with_strictest_class(c, store, rec):
    pub = indexed(c, store, b"invented system prompt\n", RepoClass.PUBLIC, ["f-pub"])
    pro = indexed(c, store, b"invented repo file\n", RepoClass.PROPRIETARY, ["secret:toy"])
    h, cls = rec.record_output(REPLY, label_inputs=[pub, pro], origin="local:inference")
    assert h == hashlib.sha256(REPLY).hexdigest() and store.get(h) == REPLY
    assert cls == "proprietary"
    row = index.get(c, h)
    assert (row["kind"], row["label"], row["origin"], row["scanned_at"]) == (
        "worker-output", "proprietary", "local:inference", None)
    lab = mirror(c, h)
    assert lab.repo_class is RepoClass.PROPRIETARY
    assert lab.restricted_findings == ("f-pub", "secret:toy")
    assert lab.derived_from == (pub, pro)


def test_worker_origin_and_bad_origin(c, store, rec):
    pub = indexed(c, store, b"invented input\n", RepoClass.PUBLIC)
    h, _ = rec.record_output(b"invented worker bytes\n", label_inputs=[pub], origin="worker:toy-pc")
    assert index.get(c, h)["origin"] == "worker:toy-pc"
    with pytest.raises(ValueError):
        rec.record_output(b"other invented bytes\n", label_inputs=[pub], origin="inference")
    assert index.get(c, hashlib.sha256(b"other invented bytes\n").hexdigest()) is None


def test_existing_stricter_label_kept_weaker_never_written(c, store, rec):
    pub = indexed(c, store, b"invented public input\n", RepoClass.PUBLIC)
    sen = indexed(c, store, b"invented sensitive input\n", RepoClass.SENSITIVE, ["pii:toy"])
    h, cls = rec.record_output(REPLY, label_inputs=[sen], origin="local:inference")
    assert cls == "sensitive"
    h2, cls2 = rec.record_output(REPLY, label_inputs=[pub], origin="worker:other")
    assert (h2, cls2) == (h, "sensitive")
    row = index.get(c, h)
    assert (row["label"], row["origin"]) == ("sensitive", "local:inference")      # origin kept too
    lab = mirror(c, h)
    assert lab.repo_class is RepoClass.SENSITIVE
    assert lab.restricted_findings == ("pii:toy",)
    assert lab.derived_from == (sen, pub)


def test_existing_weaker_label_is_raised(c, store, rec):
    pub = indexed(c, store, b"invented public input\n", RepoClass.PUBLIC)
    pro = indexed(c, store, b"invented proprietary input\n", RepoClass.PROPRIETARY)
    h, cls = rec.record_output(REPLY, label_inputs=[pub], origin="local:inference")
    assert cls == "public"
    _, cls = rec.record_output(REPLY, label_inputs=[pub, pro], origin="local:inference")
    assert cls == "proprietary"
    assert index.get(c, h)["label"] == "proprietary" and mirror(c, h).repo_class is RepoClass.PROPRIETARY


def test_output_already_indexed_under_other_kind_keeps_it_but_is_raised(c, store, rec):
    h = store.put(REPLY)
    index.record(c, store, h, kind="dataset", label=RepoClass.PUBLIC, origin="local:test")
    per = indexed(c, store, b"invented personal input\n", RepoClass.PERSONAL)
    _, cls = rec.record_output(REPLY, label_inputs=[per], origin="local:inference")
    assert cls == "personal"
    assert (index.get(c, h)["kind"], index.get(c, h)["label"]) == ("dataset", "personal")


def test_orphan_stricter_labels_row_is_respected(c, store, rec):
    h = hashlib.sha256(REPLY).hexdigest()
    # an artifact:<h> labels row with no artifacts row (as after gc deleted the index row)
    c.execute("INSERT INTO artifacts(hash,kind,size,created,label,origin) VALUES(?,'weights',1,1.0,?,'local:cli')",
              (h, "sensitive"))
    LabelStore(c).put(Label("artifact:" + h, RepoClass.SENSITIVE, h, ("old",)))
    c.execute("DELETE FROM artifacts WHERE hash=?", (h,))
    pub = indexed(c, store, b"invented public input\n", RepoClass.PUBLIC)
    _, cls = rec.record_output(REPLY, label_inputs=[pub], origin="local:inference")
    assert cls == "sensitive"
    assert mirror(c, h).restricted_findings == ("old",)


def test_record_inside_open_transaction_and_rollback_on_failure(c, store, rec, monkeypatch):
    pub = indexed(c, store, b"invented public input\n", RepoClass.PUBLIC)
    c.execute("BEGIN")
    h, _ = rec.record_output(REPLY, label_inputs=[pub], origin="local:inference")
    assert c.in_transaction
    c.execute("COMMIT")
    assert index.get(c, h) is not None

    other = b"invented bytes that fail to label\n"
    real_put = LabelStore.put

    def boom(self, label):
        if label.artefact_id == index.label_id(hashlib.sha256(other).hexdigest()) and label.derived_from:
            raise RuntimeError("invented failure")
        return real_put(self, label)
    monkeypatch.setattr(LabelStore, "put", boom)
    with pytest.raises(RuntimeError):
        rec.record_output(other, label_inputs=[pub], origin="local:inference")
    oh = hashlib.sha256(other).hexdigest()
    assert index.get(c, oh) is None and mirror(c, oh) is None and not c.in_transaction


def test_job_label_parents_flow(c, store, rec):
    prompt = store.put(b"invented prompt text\n")
    index.record(c, store, prompt, kind="dataset", label=RepoClass.PERSONAL, origin="local:test")
    model = store.put(b"invented gguf bytes\n")
    spec = JobSpec(workload="score", model_ref="sha256:" + model, inputs=(prompt,),
                   params={"options": ["yes", "no"]}, requires={}, limits={}, determinism="exact")
    sh = job_spec_hash(spec)
    parents = label_parents(spec, sh)
    with pytest.raises(InferenceRefused) as e:                 # spec and model not labelled yet
        rec.check_parents(parents)
    assert e.value.code == "unlabelled_input"
    from hera.inference import encode_job_spec
    assert store.put(encode_job_spec(spec)) == sh
    index.record(c, store, sh, kind="config", label=RepoClass.PERSONAL, origin="local:inference")
    with pytest.raises(InferenceRefused):                      # the model is still unlabelled
        rec.check_parents(parents)
    index.record(c, store, model, kind="weights", label=RepoClass.PUBLIC, origin="local:test")
    assert rec.check_parents(parents) == "personal"
    h, cls = rec.record_output(b'{"abstained":true}', label_inputs=parents, origin="local:inference")
    assert cls == "personal" and mirror(c, h).derived_from == parents
