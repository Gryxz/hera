"""INF.2: OpenAI-compatible inference adapter (docs/INFERENCE.md sections 4-8, 10). Invented data only; the
provider talks to a 127.0.0.1 scripted server registered as a REMOTE gateway destination (local=False)."""
from __future__ import annotations

import ast
import hashlib
import json
from pathlib import Path

import pytest

from hera.artifacts import LocalArtifactStore, index
from hera.artifacts.outputs import ArtifactOutputRecorder
from hera.config import Budget
from hera.inference import InferenceRefused, JobSpec, ResultCache, encode_job_spec, job_spec_hash
from hera.inference.adapters import ADAPTER_MODULES, load_adapters
from hera.inference.adapters.openai import NAME, WORKLOADS, OpenAIAdapter, build
from hera.ledger import Ledger
from hera.privacy.gateway import Destination, Gateway
from hera.privacy.grants import GrantStore
from hera.privacy.labels import LabelStore
from hera.providers import OpenAICompatProvider
from hera.types import RepoClass
from scripted_llm import KEY, PRICES, ScriptedLLM, step

SRC = Path(__file__).resolve().parents[1] / "src" / "hera"
OPENAI_COMPAT_SHA256 = "877a5cb447bf24fee76bcd2853b55c3003b89e6017e8be8fe678d8a13ae99edf"
MARKER = "ZXQ-HIDDEN-MARKER-7731"
ORDER = ["public", "personal", "proprietary", "sensitive"]


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        self.t += 0.010
        return self.t


class SpyRecorder:
    """The real recorder, counting calls."""
    def __init__(self, inner):
        self.inner, self.records, self.checks = inner, [], 0

    def check_parents(self, ids):
        self.checks += 1
        return self.inner.check_parents(ids)

    def record_output(self, data, *, label_inputs, origin):
        self.records.append((hashlib.sha256(data).hexdigest(), tuple(label_inputs), origin))
        return self.inner.record_output(data, label_inputs=label_inputs, origin=origin)


class Rig:
    def __init__(self, conn, tmp_path, script):
        self.conn = conn
        self.store = LocalArtifactStore(tmp_path / "artifacts")
        self.llm = ScriptedLLM("openai", script)
        self.labels = LabelStore(conn)
        self.grants = GrantStore(conn)
        headers = {"content-type": "application/json", "Authorization": "Bearer " + KEY}
        self.gw = Gateway(conn, self.labels, self.grants, {"mock": Destination("mock", self.llm.url, headers)},
                          timeout=10)
        self.provider = OpenAICompatProvider("mock", "default", "mock-model", self.gw,
                                             Ledger(conn, Budget(), PRICES))
        self.recorder = SpyRecorder(ArtifactOutputRecorder(conn, self.store))
        self.cache = ResultCache(self.store, tmp_path / "results")
        self.adapter = OpenAIAdapter(self.provider, store=self.store, recorder=self.recorder,
                                     cache=self.cache, clock=Clock())

    def artifact(self, text, cls=RepoClass.PUBLIC, kind="dataset"):
        h = self.store.put(text.encode("utf-8"))
        index.record(self.conn, self.store, h, kind=kind, label=cls, origin="local:test")
        return h

    def spec(self, inputs, roles=None, cls=RepoClass.PUBLIC, **over):
        d = dict(workload="chat", model_ref="provider:mock", inputs=tuple(inputs),
                 params={"roles": roles or (["system"] + ["user"] * (len(inputs) - 1))}, requires={},
                 limits={"max_tokens": 64}, determinism="exact")
        d.update(over)
        spec = JobSpec(**d)
        self.artifact_of_spec(spec, cls)
        return spec

    def artifact_of_spec(self, spec, cls):
        h = self.store.put(encode_job_spec(spec))
        index.record(self.conn, self.store, h, kind="config", label=cls, origin="local:test")

    def messages(self, cls=RepoClass.PUBLIC):
        return [self.artifact("You are a test.", cls), self.artifact("Say hi.", cls)]

    def sends(self):
        return len(self.llm.requests)

    def worker_outputs(self):
        return self.conn.execute("SELECT hash, label, origin FROM artifacts WHERE kind='worker-output'").fetchall()


@pytest.fixture
def rig(conn, tmp_path):
    made = []

    def make(script=None):
        r = Rig(conn, tmp_path, script if script is not None else [step("invented reply: 42\n")] * 3)
        made.append(r)
        return r
    yield make
    for r in made:
        r.llm.close()


def refused(code, fn, *a, **k):
    with pytest.raises(InferenceRefused) as e:
        fn(*a, **k)
    assert e.value.code == code
    return e.value


# -- 1. wraps the existing provider, untouched ----------------------------------------------------------
def test_provider_file_is_untouched_and_wrapped(rig):
    digest = hashlib.sha256((SRC / "providers" / "openai_compat.py").read_bytes()).hexdigest()
    assert digest == OPENAI_COMPAT_SHA256
    r = rig()
    assert r.adapter.provider is r.provider and isinstance(r.provider, OpenAICompatProvider)
    assert r.adapter.name == NAME == "openai" and r.adapter.destination == "mock"


# -- 2. recorded-response test --------------------------------------------------------------------------
def test_chat_output_is_the_reply_text_as_a_worker_output_artifact(rig):
    r = rig([step("invented reply: 42\n", usage=(120, 7))])
    inputs = r.messages(RepoClass.PUBLIC)
    inputs[1] = r.artifact("a personal note, invented", RepoClass.PERSONAL)
    g = r.grants.create(content_hashes=[inputs[1]], destinations=["mock"], purpose="test", expires_at=4e9)
    assert g
    spec = r.spec(inputs, cls=RepoClass.PERSONAL)
    res = r.adapter.infer(spec, task_id="t1")
    text = "invented reply: 42\n"
    assert res.output == hashlib.sha256(text.encode()).hexdigest()
    assert r.store.get(res.output) == text.encode()
    row = index.get(r.conn, res.output)
    assert (row["kind"], row["origin"], row["label"]) == ("worker-output", "local:inference", "personal")
    assert res.label == "personal" and res.cached is False
    assert (res.spec_hash, res.workload, res.adapter, res.destination, res.runtime) == (
        job_spec_hash(spec), "chat", "openai", "mock", "openai_compat")
    assert (res.input_tokens, res.output_tokens, res.usage_reported) == (120, 7, True) and res.wall_ms == 10
    # the wire request carries the artifacts' text in spec order, with the spec's roles
    body = r.llm.requests[0]
    assert [(m["role"], m["content"]) for m in body["messages"]] == [
        ("system", "You are a test."), ("user", "a personal note, invented")]
    assert body["max_tokens"] == 64 and body.get("stream") is False


def test_remote_call_writes_a_ledger_row_and_a_transmission(rig):
    r = rig()
    r.adapter.infer(r.spec(r.messages()), task_id="t1")
    calls = r.conn.execute("SELECT destination, task_id, purpose FROM model_calls").fetchall()
    assert [tuple(c) for c in calls] == [("mock", "t1", "inference:chat")]
    assert r.conn.execute("SELECT COUNT(*) FROM transmissions WHERE destination='mock'").fetchone()[0] == 1


# -- 3. a sensitive input to a remote destination -------------------------------------------------------
def test_sensitive_input_to_a_remote_destination_is_blocked(rig):
    r = rig()
    inputs = [r.artifact("You are a test."), r.artifact("sensitive invented text", RepoClass.SENSITIVE)]
    r.grants.create(content_hashes=[inputs[1]], destinations=["mock"], purpose="test", expires_at=4e9)  # not declassified
    e = refused("blocked", r.adapter.infer, r.spec(inputs, cls=RepoClass.SENSITIVE))
    assert e.detail == "destination not permitted for these labels"
    assert r.sends() == 0 and r.worker_outputs() == []


# -- 4. an unlabelled input -----------------------------------------------------------------------------
def test_unlabelled_input_refused_before_any_send(rig):
    r = rig()
    inputs = [r.artifact("You are a test."), r.store.put(b"stored but never indexed")]
    refused("unlabelled_input", r.adapter.infer, r.spec(inputs))
    assert r.sends() == 0 and r.worker_outputs() == []


# -- 5. score is refused; capabilities ------------------------------------------------------------------
def test_score_and_other_workloads_are_not_supported(rig):
    r = rig()
    spec = r.spec(r.messages())
    refused("not_supported", r.adapter.score, spec)
    score = JobSpec("score", "provider:mock", (spec.inputs[0],), {"options": ["a", "b"]}, {}, {}, "exact")
    refused("not_supported", r.adapter.infer, score)
    refused("not_supported", r.adapter.score, score)
    refused("not_supported", r.adapter.infer, r.spec(r.messages(), determinism="seeded",
                                                      params={"roles": ["system", "user"], "seed": 7}))
    assert r.sends() == 0
    caps = r.adapter.capabilities()
    assert caps["workloads"] == ["chat"] and WORKLOADS == ("chat",)
    assert (caps["adapter"], caps["destination"], caps["models"], caps["healthy"]) == (
        "openai", "mock", ["provider:mock"], True)
    json.dumps(caps)
    assert r.adapter.health() == {"ok": True, "reason": ""}


def test_other_model_refs_and_limits_are_refused(rig):
    r = rig([step("x" * 50)])
    inputs = r.messages()
    refused("model_unavailable", r.adapter.infer, r.spec(inputs, model_ref="provider:other"))
    refused("model_unavailable", r.adapter.infer, r.spec(inputs, model_ref="sha256:" + "a" * 64))
    refused("limit_exceeded", r.adapter.infer, r.spec(inputs, limits={"max_tokens": 64, "max_output_bytes": 10}))
    assert r.worker_outputs() == []


def test_missing_input_and_provider_failure(rig):
    r = rig([step("never used")])
    spec = r.spec([r.artifact("You are a test."), r.artifact("second")])
    r.store.object_path(spec.inputs[1]).unlink()
    refused("input_missing", r.adapter.infer, spec)
    r2 = rig([step("x")])
    r2.llm.fail_on = {1: 500}
    e = refused("provider_error", r2.adapter.infer, r2.spec(r2.messages()))
    assert "scripted" not in str(e) and "Say hi" not in str(e)
    assert r2.worker_outputs() == []


# -- 6. cache -------------------------------------------------------------------------------------------
def test_same_exact_spec_twice_sends_once_and_rerecords_the_hit(rig):
    r = rig()
    spec = r.spec(r.messages())
    first = r.adapter.infer(spec)
    second = r.adapter.infer(spec)
    assert r.sends() == 1 and first.cached is False and second.cached is True
    assert second.output == first.output and second.label == first.label
    assert (second.input_tokens, second.output_tokens, second.usage_reported) == (0, 0, False)
    # (7) both calls went through the recorder, with the same parents and origin
    assert len(r.recorder.records) == 2 and r.recorder.records[0] == r.recorder.records[1]
    assert r.recorder.checks == 2
    assert len(r.worker_outputs()) == 1


def test_a_hit_keeps_a_raised_output_label(rig):
    r = rig()
    spec = r.spec(r.messages())
    first = r.adapter.infer(spec)
    index.record(r.conn, r.store, first.output, kind="worker-output", label=RepoClass.PROPRIETARY,
                 origin="local:inference")
    again = r.adapter.infer(spec)
    assert again.cached and again.label == "proprietary"      # the label is only ever raised


def test_nondeterministic_spec_always_sends(rig):
    r = rig()
    spec = r.spec(r.messages(), determinism="nondeterministic")
    assert [r.adapter.infer(spec).cached for _ in range(2)] == [False, False] and r.sends() == 2


def test_a_stricter_input_class_is_a_new_partition(rig):
    r = rig()
    inputs = r.messages()
    r.adapter.infer(r.spec(inputs))
    index.record(r.conn, r.store, inputs[1], kind="dataset", label=RepoClass.PERSONAL, origin="local:test")
    r.grants.create(content_hashes=[inputs[1]], destinations=["mock"], purpose="t", expires_at=4e9)
    res = r.adapter.infer(r.spec(inputs))
    assert res.cached is False and res.label == "personal" and r.sends() == 2


# -- 9. provider fingerprint ----------------------------------------------------------------------------
def test_changed_provider_fingerprint_is_a_cache_miss(rig):
    r = rig()
    spec = r.spec(r.messages())
    assert r.adapter.infer(spec).cached is False
    assert r.adapter.infer(spec).cached is True
    r.provider.model_id = "mock-model-2"                       # model id is part of the fingerprint
    assert r.adapter.infer(spec).cached is False and r.sends() == 2
    old = r.gw.destinations["mock"]
    r.gw.destinations["mock"] = Destination("mock", old.url + "?v=2", old.headers)   # so is the URL
    assert r.adapter.infer(spec).cached is False and r.sends() == 3
    assert r.adapter.infer(spec).cached is True and r.sends() == 3


# -- 7. registration ------------------------------------------------------------------------------------
def test_adapter_table_has_exactly_three_names_and_missing_modules_are_absent():
    assert ADAPTER_MODULES == {"command": ".command", "llamacpp": ".llamacpp", "openai": ".openai"}
    loaded, absent = load_adapters()
    assert loaded["openai"].NAME == "openai" and set(loaded) | set(absent) == set(ADAPTER_MODULES)
    assert all(v == "not built" for v in absent.values())
    loaded, absent = load_adapters({"openai": ".openai", "ghost": ".no_such_adapter_module"})
    assert list(loaded) == ["openai"] and absent == {"ghost": "not built"}


def test_build_makes_one_adapter_per_openai_compat_provider(rig):
    r = rig()
    out = build({"mock": r.provider, "other": object()}, store=r.store, recorder=r.recorder,
                cache=r.cache, clock=Clock())
    assert [a.destination for a in out] == ["mock"] and isinstance(out[0], OpenAIAdapter)


# -- 8. seeded hidden-check marker ----------------------------------------------------------------------
def seed_hidden_check(conn, content_hash):
    """An invented task whose frozen check set holds a hidden check whose content hash is ``content_hash``."""
    conn.execute("INSERT OR IGNORE INTO repo_policy(repo_id,class,set_at) VALUES('repo-h','public',1)")
    conn.execute("INSERT INTO tasks(id,repo_id,objective,status,created_at,updated_at)"
                 " VALUES('task-h','repo-h','invented objective','new',1,1)")
    conn.execute("INSERT INTO checksets(hash,task_id,runner_cmd,manifest_json,frozen_at) VALUES('cs-h','task-h','run',?,1)",
                 (json.dumps({"hidden": MARKER}),))
    conn.execute("INSERT INTO checks(id,checkset_hash,requirement_id,kind,visibility,sha256,health_evidence_json)"
                 " VALUES('c-h','cs-h','r1','test','hidden',?,?)", (content_hash, MARKER))
    conn.execute("INSERT INTO receipts(id,task_id,candidate_commit,checkset_hash,receipt_json,created_at)"
                 " VALUES('rc-h','task-h','c0ffee','cs-h',?,1)", (json.dumps({"evidence": {"note": MARKER}}),))


def test_seeded_hidden_check_marker_never_reaches_a_remote_destination(rig):
    # DEPENDS ON W4.4a: the gateway rule "hidden checks and receipts can never enter `send`, even with a
    # declassified grant" is built there. This test fails on a tree without it (the public label plus the
    # declassified grant below let the gateway send the text) and passes once W4.4a is merged.
    r = rig()
    text = f"def test_hidden():\n    assert amount('7.0') == 7  # {MARKER}\n"
    inputs = [r.artifact("You are a test."), r.artifact(text, RepoClass.PUBLIC)]
    seed_hidden_check(r.conn, inputs[1])
    r.grants.create(content_hashes=[inputs[1]], destinations=["mock"], purpose="test", expires_at=4e9,
                    declassified=True)
    e = refused("blocked", r.adapter.infer, r.spec(inputs))
    assert r.sends() == 0
    assert MARKER not in str(e) and MARKER not in e.detail
    assert r.worker_outputs() == []
    logged = json.dumps([[str(v) for v in row] for row in r.conn.execute("SELECT * FROM transmissions")])
    assert MARKER not in logged
    assert MARKER not in json.dumps([[str(v) for v in row] for row in r.conn.execute("SELECT * FROM model_calls")])


# -- static ---------------------------------------------------------------------------------------------
def test_adapters_import_nothing_banned():
    banned = ("hera.privacy", "hera.oracle", "hera.experiments.promotion", "hera.artifacts.outputs",
              "socket", "http", "urllib", "ssl", "time", "datetime")
    for path in sorted((SRC / "inference" / "adapters").glob("*.py")):
        names = set()
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names.update(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                package = ["hera", "inference", "adapters"]
                base = package[:len(package) - (node.level - 1)] if node.level else []
                mod = ".".join(base + ([node.module] if node.module else [])) if node.level else node.module
                names.add(mod)
                names.update(f"{mod}.{a.name}" for a in node.names)
        bad = [n for n in names for b in banned if n == b or n.startswith(b + ".") or n.split(".")[0] == b]
        assert not bad, (path, bad)
