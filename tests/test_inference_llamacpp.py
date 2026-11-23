"""INF.3: llama.cpp native ``score`` (docs/INFERENCE.md sections 9, 10). Invented data only. Most tests fake the
host at the ``ModelHost.n_probs_completion`` seam; the fake-server tests drive a real ModelHost against
tests/fake_model_server.py (which reports no token probabilities) and against a 127.0.0.1 server defined here
that answers with llama.cpp-style ``completion_probabilities``."""
from __future__ import annotations

import ast
import hashlib
import hmac
import json
import math
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from hera import modelhost
from hera.artifacts import LocalArtifactStore, index
from hera.artifacts.outputs import ArtifactOutputRecorder
from hera.inference import InferenceRefused, JobSpec, ResultCache, encode_job_spec, job_spec_hash
from hera.inference.adapters import load_adapters
from hera.inference.adapters import llamacpp as L
from hera.inference.adapters.llamacpp import LlamaCppAdapter, build
from hera.modelhost import HostBusy, HostError, HostSettings, HostUnavailable, ModelHost
from hera.privacy.gateway import Gateway
from hera.types import RepoClass
from test_modelhost import FAKE, GB20, free_port, requests_seen

SRC = Path(__file__).resolve().parents[1] / "src" / "hera"
KEY = b"invented-coordinator-key-1"
KEY2 = b"invented-coordinator-key-2"
PROMPT = "Which colour is the sky on a clear day? (invented)"
OPTS4 = ["red", "green", "blue", "grey"]
SPEC4_HASH = "95a0eb79d1232beec52d5ee05f9fefed001ff77f8a2c1805d54c985b35b6d5a3"
ORDER4_KEY1 = ("blue", "red", "grey", "green")
ORDER4_KEY2 = ("green", "red", "grey", "blue")
MODEL_REF, MODEL_ID = "provider:local-llm", "fake-9b"
LINE = re.compile(r"^([A-Z])\) (\S+)$", re.M)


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


def letters_of(prompt):
    """letter -> option, read back from the rendered prompt (the fake answers by option, not by letter)."""
    return {m.group(1): m.group(2) for m in LINE.finditer(prompt)}


def openai_shape(cands):
    return {"choices": [{"message": {"content": cands[0][0]}, "logprobs": {"content": [
        {"token": cands[0][0], "logprob": math.log(cands[0][1]),
         "top_logprobs": [{"token": t, "logprob": math.log(p)} for t, p in cands]}]}}]}


def by_option(masses, extra=(), shape=openai_shape):
    """A reply function: each option's mass goes to the letter it was shown under, plus extra tokens."""
    def reply(prompt):
        cands = [(" " + letter if i % 2 else letter, masses[opt])
                 for i, (letter, opt) in enumerate(sorted(letters_of(prompt).items())) if opt in masses]
        return 200, json.dumps(shape(list(cands) + list(extra))).encode()
    return reply


class FakeHost:
    """Stands in for ModelHost at the n_probs_completion seam."""
    def __init__(self, reply):
        self.settings = HostSettings(port=8091)
        self._state = modelhost.EVICTED
        self.reply = reply
        self.calls = []

    def n_probs_completion(self, prompt, **kw):
        self.calls.append((prompt, kw))
        if isinstance(self.reply, BaseException):
            raise self.reply
        return self.reply(prompt)


class Rig:
    def __init__(self, conn, tmp_path, reply, key=KEY, results="results"):
        self.conn = conn
        self.store = LocalArtifactStore(tmp_path / "artifacts")
        self.recorder = SpyRecorder(ArtifactOutputRecorder(conn, self.store))
        self.cache = ResultCache(self.store, tmp_path / results)
        self.host = reply if isinstance(reply, ModelHost) else FakeHost(reply)
        self.adapter = LlamaCppAdapter(self.host, {MODEL_REF: MODEL_ID}, store=self.store, recorder=self.recorder,
                                       cache=self.cache, clock=Clock(), key=key)

    def artifact(self, data, cls=RepoClass.PUBLIC, kind="dataset"):
        h = self.store.put(data.encode("utf-8") if isinstance(data, str) else data)
        index.record(self.conn, self.store, h, kind=kind, label=cls, origin="local:test")
        return h

    def spec(self, options=OPTS4, prompt_cls=RepoClass.PUBLIC, spec_cls=RepoClass.PUBLIC, prompt=PROMPT, **over):
        d = dict(workload="score", model_ref=MODEL_REF, inputs=(self.artifact(prompt, prompt_cls),),
                 params={"options": list(options)}, requires={}, limits={}, determinism="exact")
        d.update(over)
        spec = JobSpec(**d)
        h = self.store.put(encode_job_spec(spec))
        index.record(self.conn, self.store, h, kind="config", label=spec_cls, origin="local:test")
        return spec

    def calls(self):
        return len(self.host.calls)

    def cache_files(self):
        return sorted(p.name for p in (self.cache.root).rglob("*") if p.is_file()) if self.cache.root.exists() else []

    def worker_outputs(self):
        return self.conn.execute("SELECT hash, label, origin FROM artifacts WHERE kind='worker-output'").fetchall()


@pytest.fixture
def rig(conn, tmp_path):
    def make(reply=None, **kw):
        return Rig(conn, tmp_path, reply if reply is not None else by_option(
            {"red": 0.5, "green": 0.3, "blue": 0.1, "grey": 0.05}), **kw)
    return make


def refused(code, fn, *a, **k):
    with pytest.raises(InferenceRefused) as e:
        fn(*a, **k)
    assert e.value.code == code
    return e.value


@pytest.fixture
def no_gateway(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("score must never use the gateway")
    monkeypatch.setattr(Gateway, "send", boom)
    monkeypatch.setattr(Gateway, "_post", boom)


# -- 1. only n_probs_completion; no gateway; destination local ------------------------------------------
def test_only_the_n_probs_helper_is_called_and_the_destination_is_local(rig, no_gateway):
    r = rig()
    res = r.adapter.score(r.spec())
    assert r.calls() == 1 and r.adapter.destination == "local" and res.adapter == "llamacpp"
    prompt, kw = r.host.calls[0]
    assert kw == {"n_probs": 20, "max_tokens": 1, "model": MODEL_ID, "enable_thinking": False}
    assert prompt == (PROMPT + "\nA) blue\nB) red\nC) grey\nD) green\nAnswer with one letter only. Answer:")


# -- 2. hand-computed case with extra non-option tokens ---------------------------------------------------
def test_hand_computed_ppm_with_extra_tokens_sums_to_a_million_in_caller_order(rig):
    # masses 0.5 / 0.3 / 0.1 over the options, 0.05 + 0.04 on tokens that are not option letters;
    # renormalised over the options only: 5/9, 3/9, 1/9 -> floors 555555, 333333, 111111 (sum 999,999);
    # the one ppm left goes to the largest fractional part (.56: red)
    extra = [(" the", 0.05), ("D", 0.04), ("Answer", 0.01)]
    r = rig(by_option({"red": 0.5, "green": 0.3, "blue": 0.1}, extra))
    res = r.adapter.score(r.spec(options=["red", "green", "blue"]))
    assert res.ppm == (555556, 333333, 111111) and sum(res.ppm) == 1_000_000
    assert res.options == ("red", "green", "blue") and not res.abstained and res.reason == ""
    out = json.loads(r.store.get(res.output))
    assert out == {"abstained": False, "options": ["red", "green", "blue"], "order": list(res.order),
                   "ppm": [555556, 333333, 111111], "reason": ""}
    assert r.store.get(res.output) == L.score_json(res.options, res.order, res.ppm, "")
    row = index.get(r.conn, res.output)
    assert (row["kind"], row["origin"], row["label"]) == ("worker-output", "local:inference", "public")
    assert res.wall_ms == 10 and res.cached is False and res.spec_hash == job_spec_hash(r.spec(["red", "green", "blue"]))


def test_whitespace_variants_of_a_letter_add_up():
    cands = [("A", 0.2), (" A", 0.2), ("A ", 0.1), ("B", 0.5), ("AB", 0.3)]
    assert L.letter_masses(cands, 2) == [0.5, 0.5]
    assert L.ppm_from_masses([0.5, 0.5]) == (500000, 500000)


def test_ppm_remainder_ties_go_by_presented_order():
    assert L.ppm_from_masses([1, 1, 1]) == (333334, 333333, 333333)
    assert L.ppm_from_masses([2, 1, 1, 2]) == (333333, 166667, 166667, 333333)
    assert L.ppm_from_masses([1] * 7) == (142858,) + (142857,) * 6
    for masses in ([0.7, 0.2, 0.1], [1e-9, 1.0], [0.123, 0.456, 0.789, 0.001]):
        assert sum(L.ppm_from_masses(masses)) == 1_000_000
    with pytest.raises(ValueError):
        L.ppm_from_masses([0.5, 0.0])


# -- 3. abstentions ---------------------------------------------------------------------------------------
@pytest.mark.parametrize("reply, reason", [
    (by_option({"red": 0.5, "green": 0.3, "blue": 0.1}), "option_token_missing"),            # grey's letter absent
    (lambda p: (200, json.dumps({"choices": [{"message": {"content": "A"}}]}).encode()), "no_token_probs"),
    (lambda p: (200, b"not json"), "no_token_probs"),
    (lambda p: (500, b'{"error": {"message": "invented"}}'), "http_error"),
    (HostError("POST /v1/chat/completions failed (ConnectionRefusedError)"), "host_unavailable"),
    (HostBusy("in use"), "host_unavailable"),
    (HostUnavailable("no room"), "host_unavailable"),
])
def test_abstentions_return_no_ppm_and_are_never_cached(rig, reply, reason):
    r = rig(reply)
    spec = r.spec()
    res = r.adapter.score(spec)
    assert (res.abstained, res.ppm, res.reason, res.cached) == (True, None, reason, False)
    assert json.loads(r.store.get(res.output)) == {"abstained": True, "options": OPTS4, "order": list(ORDER4_KEY1),
                                                   "ppm": None, "reason": reason}
    assert index.get(r.conn, res.output)["kind"] == "worker-output"
    assert r.cache_files() == []
    again = r.adapter.score(spec)                                  # not cached: the host is asked again
    assert again.cached is False and again.reason == reason and r.calls() == 2


def test_a_letter_with_zero_mass_is_missing(rig):
    r = rig(by_option({"red": 0.5, "green": 0.0, "blue": 0.1, "grey": 0.1}, shape=SHAPES[1]))
    assert r.adapter.score(r.spec()).reason == "option_token_missing"


# -- 4. keyed order, recorded; ppm independent of the key ------------------------------------------------
def test_fixed_key_and_spec_give_the_fixed_order(rig):
    r = rig()
    spec = r.spec()
    assert job_spec_hash(spec) == SPEC4_HASH
    res = r.adapter.score(spec)
    assert res.order == ORDER4_KEY1 and json.loads(r.store.get(res.output))["order"] == list(ORDER4_KEY1)
    # the formula of section 9 step 1, written out independently
    want = sorted(OPTS4, key=lambda o: hmac.new(KEY, bytes.fromhex(SPEC4_HASH) + b"\0" + o.encode(),
                                                 hashlib.sha256).digest())
    assert tuple(want) == ORDER4_KEY1 == L.presented_order(KEY, SPEC4_HASH, OPTS4)


def test_only_the_key_changes_the_order_not_the_ppm(conn, tmp_path):
    reply = by_option({"red": 0.5, "green": 0.3, "blue": 0.1, "grey": 0.05})
    r1 = Rig(conn, tmp_path, reply, key=KEY, results="r1")
    r2 = Rig(conn, tmp_path, reply, key=KEY2, results="r2")
    a, b = r1.adapter.score(r1.spec()), r2.adapter.score(r2.spec())
    assert (a.order, b.order) == (ORDER4_KEY1, ORDER4_KEY2)
    assert a.ppm == b.ppm and a.options == b.options == tuple(OPTS4)
    assert a.ppm == (526316, 315789, 105263, 52632)                     # 0.5/0.95, 0.3/0.95, ... in caller order
    assert r1.host.calls[0][0] != r2.host.calls[0][0]                   # the letters were shown differently


# -- 5. reply shapes --------------------------------------------------------------------------------------
SHAPES = [
    lambda c: openai_shape(c),
    lambda c: {"content": "A", "completion_probabilities": [{"content": "A", "probs": [
        {"tok_str": t, "prob": p} for t, p in c]}]},
    lambda c: {"content": "A", "completion_probabilities": [{"token": "A", "logprob": -0.2, "top_logprobs": [
        {"token": t, "logprob": math.log(p)} for t, p in c]}]},
    lambda c: {"choices": [{"message": {"content": "A"}, "completion_probabilities": [{"top_probs": [
        {"token": t, "prob": p} for t, p in c]}]}]},
]


@pytest.mark.parametrize("shape", SHAPES)
def test_every_reply_shape_parses(rig, shape):
    r = rig(by_option({"red": 0.5, "green": 0.3, "blue": 0.1}, [("x", 0.1)], shape=shape))
    res = r.adapter.score(r.spec(options=["red", "green", "blue"]))
    assert res.ppm == (555556, 333333, 111111)


def test_logprob_and_prob_keys_both_handled():
    assert L.first_token_masses({"completion_probabilities": [{"probs": [{"tok_str": "A", "prob": 0.25}]}]}) == [
        ("A", 0.25)]
    got = L.first_token_masses({"completion_probabilities": [{"top_logprobs": [{"token": "B", "logprob": -1.0}]}]})
    assert got == [("B", math.exp(-1.0))]
    for bad in ({"tok_str": "A", "prob": "high"}, {"tok_str": "A"}, {"tok_str": "A", "prob": True},
                {"token": "A", "logprob": 0.5}, {"tok_str": "A", "prob": 1.5}, {"prob": 0.5}):
        assert L.first_token_masses({"completion_probabilities": [{"probs": [bad]}]}) is None
    assert L.first_token_masses([1, 2]) is None and L.first_token_masses({}) is None


# -- 6. infer refused; cache hit re-recorded, zero host calls ---------------------------------------------
def test_infer_and_other_workloads_are_not_supported(rig):
    r = rig()
    spec = r.spec()
    refused("not_supported", r.adapter.infer, spec)
    chat = JobSpec("chat", MODEL_REF, spec.inputs, {"roles": ["user"]}, {}, {"max_tokens": 8}, "exact")
    refused("not_supported", r.adapter.score, chat)
    refused("not_supported", r.adapter.infer, chat)
    assert r.calls() == 0 and r.recorder.checks == 0


def test_second_identical_call_is_a_hit_with_zero_host_calls_and_is_rerecorded(rig):
    r = rig()
    spec = r.spec()
    first = r.adapter.score(spec)
    second = r.adapter.score(spec)
    assert r.calls() == 1 and (first.cached, second.cached) == (False, True)
    assert (second.output, second.ppm, second.order, second.label) == (first.output, first.ppm, first.order,
                                                                       first.label)
    assert second.wall_ms == 10
    # the hit went through the recorder again, with the same parents and origin
    assert len(r.recorder.records) == 2 and r.recorder.records[0] == r.recorder.records[1]
    assert r.recorder.checks == 2 and len(r.worker_outputs()) == 1


def test_a_hit_raises_the_output_label_when_a_parent_got_stricter(rig):
    r = rig()
    spec = r.spec()
    first = r.adapter.score(spec)
    index.record(r.conn, r.store, first.output, kind="worker-output", label=RepoClass.PROPRIETARY,
                 origin="local:inference")
    again = r.adapter.score(spec)
    assert again.cached and again.label == "proprietary" and r.calls() == 1


def test_a_corrupted_cached_output_is_refused(rig):
    r = rig()
    spec = r.spec()
    first = r.adapter.score(spec)
    forged = r.store.put(b'{"abstained":false,"options":["x"],"order":["x"],"ppm":[1000000],"reason":""}')
    r.cache.write("public", first.spec_hash, r.adapter._fingerprint(MODEL_ID), forged)
    refused("hash_mismatch", r.adapter.score, spec)


def test_a_changed_host_model_is_a_cache_miss(rig):
    r = rig()
    spec = r.spec()
    r.adapter.score(spec)
    r.adapter.models[MODEL_REF] = "fake-9b-q8"
    assert r.adapter.score(spec).cached is False and r.calls() == 2


# -- 7. labels --------------------------------------------------------------------------------------------
@pytest.mark.parametrize("prompt_cls, spec_cls, want", [
    (RepoClass.PERSONAL, RepoClass.PUBLIC, "personal"),
    (RepoClass.PUBLIC, RepoClass.PROPRIETARY, "proprietary"),
    (RepoClass.SENSITIVE, RepoClass.PERSONAL, "sensitive"),
])
def test_output_label_is_the_strictest_of_prompt_and_spec(rig, prompt_cls, spec_cls, want):
    r = rig()
    res = r.adapter.score(r.spec(prompt_cls=prompt_cls, spec_cls=spec_cls))
    assert res.label == want and index.get(r.conn, res.output)["label"] == want
    assert r.cache_files() and all(p.parent.name == want for p in r.cache.root.rglob("*") if p.is_file())


def test_unlabelled_prompt_is_refused_before_any_call(rig):
    r = rig()
    h = r.store.put(b"stored but never indexed")
    spec = JobSpec("score", MODEL_REF, (h,), {"options": OPTS4}, {}, {}, "exact")
    index.record(r.conn, r.store, r.store.put(encode_job_spec(spec)), kind="config", label=RepoClass.PUBLIC,
                 origin="local:test")
    refused("unlabelled_input", r.adapter.score, spec)
    assert r.calls() == 0 and r.worker_outputs() == []


def test_model_ref_input_problems(rig):
    r = rig()
    refused("model_unavailable", r.adapter.score, r.spec(model_ref="provider:other"))
    refused("model_unavailable", r.adapter.score, r.spec(model_ref="sha256:" + "a" * 64))
    refused("bad_spec", r.adapter.score, r.spec(prompt=b"\xff\xfe not utf-8"))
    spec = r.spec(prompt="a prompt that will go missing (invented)")
    r.store.object_path(spec.inputs[0]).unlink()
    refused("input_missing", r.adapter.score, spec)
    assert r.calls() == 0 and r.worker_outputs() == []


# -- capabilities, health, build, registration ------------------------------------------------------------
def test_capabilities_health_and_build(rig):
    r = rig()
    caps = r.adapter.capabilities()
    assert (caps["adapter"], caps["destination"], caps["workloads"], caps["models"], caps["runtime"],
            caps["healthy"]) == ("llamacpp", "local", ["score"], [MODEL_REF], "llama.cpp", True)
    json.dumps(caps)
    r.host._state = modelhost.FAILED
    assert r.adapter.health()["ok"] is False and r.adapter.capabilities()["healthy"] is False

    class Attached:
        def __init__(self, host, model_id):
            self.host, self.model_id = host, model_id

    class PS(dict):
        host = None
    ps = PS(remote=Attached(None, "remote-model"), **{"local-llm": Attached(r.host, MODEL_ID)})
    assert build(ps, store=r.store, recorder=r.recorder, cache=r.cache, clock=Clock(), key=KEY) == []
    ps.host = r.host
    (a,) = build(ps, store=r.store, recorder=r.recorder, cache=r.cache, clock=Clock(), key=KEY)
    assert a.models == {MODEL_REF: MODEL_ID} and a.host is r.host
    with pytest.raises(ValueError):
        LlamaCppAdapter(r.host, {}, store=r.store, recorder=r.recorder, cache=r.cache, clock=Clock(), key=b"")
    loaded, absent = load_adapters()
    assert loaded["llamacpp"].NAME == "llamacpp" and loaded["llamacpp"].WORKLOADS == ("score",)


def test_pure_functions_read_no_clock(monkeypatch):
    import time

    def boom(*a, **k):
        raise AssertionError("a pure function read the clock")
    monkeypatch.setattr(time, "time", boom)
    monkeypatch.setattr(time, "monotonic", boom)
    order = L.presented_order(KEY, SPEC4_HASH, OPTS4)
    body = json.dumps(openai_shape([("A", 0.4), ("B", 0.3), ("C", 0.2), ("D", 0.1)])).encode()
    ppm, reason = L.score_reply(200, body, OPTS4, order)
    assert reason == "" and sum(ppm) == 1_000_000
    L.score_json(OPTS4, order, ppm, reason)
    L.render_prompt(PROMPT, order)


def test_adapter_imports_no_recorder_authority_or_network():
    banned = ("hera.privacy", "hera.oracle", "hera.experiments.promotion", "hera.artifacts.outputs",
              "socket", "http", "urllib", "ssl", "time", "datetime", "random")
    names = set()
    for node in ast.walk(ast.parse((SRC / "inference" / "adapters" / "llamacpp.py").read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = ["hera", "inference", "adapters"][:3 - (node.level - 1)] if node.level else []
            mod = ".".join(base + ([node.module] if node.module else [])) if node.level else node.module
            names.add(mod)
            names.update(f"{mod}.{a.name}" for a in node.names)
    assert "hera.modelhost" in names                                    # loopback only through modelhost.py
    bad = [n for n in names for b in banned if n == b or n.startswith(b + ".") or n.split(".")[0] == b]
    assert not bad


# -- fake-server tests: a real ModelHost on 127.0.0.1 ----------------------------------------------------
def _spy_connections(monkeypatch):
    seen = []
    real = modelhost.http.client.HTTPConnection

    def conn(host_, port_, **kw):
        seen.append((host_, port_))
        return real(host_, port_, **kw)
    monkeypatch.setattr(modelhost.http.client, "HTTPConnection", conn)
    return seen


def test_fake_model_server_without_n_probs_abstains_through_the_real_host(conn, tmp_path, monkeypatch, no_gateway):
    port, record = free_port(), tmp_path / "fake.jsonl"
    s = HostSettings(command=(sys.executable, "-I", str(FAKE), "--port", "{port}", "--record", str(record)),
                     port=port, startup_timeout_s=20, enable_thinking=True)
    host = ModelHost(s, home=tmp_path / "home", memory=lambda: GB20, owner_check=lambda p, g: ("ours", ""))
    seen = _spy_connections(monkeypatch)
    r = Rig(conn, tmp_path, host)
    try:
        res = r.adapter.score(r.spec())
    finally:
        host.evict("test end")
    # the fake server ignores n_probs: no probabilities, so abstain, never guess from the text
    assert (res.abstained, res.reason, res.ppm, res.cached) == (True, "no_token_probs", None, False)
    assert seen and all(h == "127.0.0.1" and p == port for h, p in seen)
    (req,) = [q for q in requests_seen(record) if q["path"] == "/v1/chat/completions"]
    body = req["body"]
    assert body["n_probs"] == 20 and body["logprobs"] is True and body["max_tokens"] == 1 and body["temperature"] == 0
    assert body["chat_template_kwargs"] == {"enable_thinking": False}        # thinking off, whatever the setting
    assert body["model"] == MODEL_ID and body["messages"][0]["content"].endswith("Answer with one letter only. Answer:")
    assert r.cache_files() == []


class _LlamaHandler(BaseHTTPRequestHandler):
    """Invented llama.cpp-style replies: completion_probabilities for the first token, by option."""
    masses = {"red": 0.5, "green": 0.3, "blue": 0.1, "grey": 0.05}
    bodies: list = []

    def log_message(self, *a):
        pass

    def _send(self, status, obj):
        data = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._send(200, {"object": "list", "data": [{"id": MODEL_ID, "object": "model"}]})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
        type(self).bodies.append(body)
        letters = letters_of(body["messages"][0]["content"])
        probs = [{"tok_str": letter, "prob": self.masses[o]} for letter, o in sorted(letters.items())]
        probs.append({"tok_str": " Answer", "prob": 0.05})
        self._send(200, {"content": "A", "completion_probabilities": [{"content": "A", "probs": probs}]})


@pytest.fixture
def llama_server():
    _LlamaHandler.bodies = []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _LlamaHandler)
    srv.daemon_threads = True
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield srv.server_address[1]
    srv.shutdown()
    srv.server_close()


def test_loopback_llama_server_scores_through_the_real_host(conn, tmp_path, monkeypatch, llama_server, no_gateway):
    s = HostSettings.from_table({"runtime": "external", "port": llama_server, "model_thinks": False})
    host = ModelHost(s, home=tmp_path / "home", memory=lambda: GB20)
    seen = _spy_connections(monkeypatch)
    r = Rig(conn, tmp_path, host)
    spec = r.spec()
    res = r.adapter.score(spec)
    assert (res.abstained, res.reason, res.order) == (False, "", ORDER4_KEY1)
    assert res.ppm == (526316, 315789, 105263, 52632) and sum(res.ppm) == 1_000_000
    assert seen and all(h == "127.0.0.1" and p == llama_server for h, p in seen)
    assert len(_LlamaHandler.bodies) == 1 and _LlamaHandler.bodies[0]["n_probs"] == 20
    again = r.adapter.score(spec)
    assert again.cached is True and again.ppm == res.ppm and len(_LlamaHandler.bodies) == 1


def test_helper_thinking_override_is_validated(tmp_path):
    host = ModelHost(HostSettings(port=free_port()), home=tmp_path / "home", memory=lambda: GB20)
    with pytest.raises(ValueError):
        host.n_probs_completion("x", n_probs=3, enable_thinking="no")
