"""INF.4: command adapter over a WorkerRuntime + the job-spec cache (docs/INFERENCE.md sections 5, 6, 10).
Invented data only. This machine may have no sandbox: runs that need one pass ``mechanism="none"`` with
``allow_unsandboxed=True`` explicitly, as tests/test_worker_runtime.py does."""
from __future__ import annotations

import ast
import hashlib
import json
from pathlib import Path

import pytest

from hera import sandbox
from hera.artifacts import LocalArtifactStore, index
from hera.artifacts.outputs import ArtifactOutputRecorder
from hera.inference import InferenceRefused, JobSpec, ResultCache, encode_job_spec, job_spec_hash
from hera.inference.adapters import ADAPTER_MODULES, load_adapters
from hera.inference.adapters.command import NAME, WORKLOADS, CommandAdapter, build
from hera.types import RepoClass
from hera.worker.runtime import LocalWorkerRuntime

SRC = Path(__file__).resolve().parents[1] / "src" / "hera"
PROG = "import sys; print(open('in.txt').read().strip().upper()); open('out.txt','w').write('done'); sys.stderr.write('warn')"


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        self.t += 0.010
        return self.t


class SpyRecorder:
    def __init__(self, inner):
        self.inner, self.records, self.checks = inner, [], 0

    def check_parents(self, ids):
        self.checks += 1
        return self.inner.check_parents(ids)

    def record_output(self, data, *, label_inputs, origin):
        self.records.append((hashlib.sha256(data).hexdigest(), tuple(label_inputs), origin))
        return self.inner.record_output(data, label_inputs=label_inputs, origin=origin)


class SpyRuntime:
    """Wraps the real runtime; remembers every call."""
    def __init__(self, inner):
        self.inner, self.calls = inner, []
        self.mechanism, self.allow_unsandboxed = inner.mechanism, inner.allow_unsandboxed

    def run(self, argv, *, cwd_artifact, limits):
        self.calls.append((list(argv), cwd_artifact, dict(limits)))
        return self.inner.run(argv, cwd_artifact=cwd_artifact, limits=limits)


class Rig:
    def __init__(self, conn, tmp_path, **rt):
        self.conn, self.tmp = conn, tmp_path
        self.store = LocalArtifactStore(tmp_path / "artifacts")
        rt.setdefault("mechanism", "none")
        rt.setdefault("allow_unsandboxed", True)
        self.runtime = SpyRuntime(LocalWorkerRuntime(self.store, workspace_root=tmp_path / "ws", **rt))
        self.recorder = SpyRecorder(ArtifactOutputRecorder(conn, self.store))
        self.cache = ResultCache(self.store, tmp_path / "results")
        self.adapter = CommandAdapter(self.runtime, store=self.store, recorder=self.recorder,
                                      cache=self.cache, clock=Clock())
        self.started = []

    def tree(self, text="hello invented\n", cls=RepoClass.PUBLIC, name="t"):
        src = self.tmp / ("in-" + name)
        src.mkdir(exist_ok=True)
        (src / "in.txt").write_text(text)
        h = self.store.put_tree(src)
        index.record(self.conn, self.store, h, kind="manifest", label=cls, origin="local:test")
        return h

    def spec(self, tree, cls=RepoClass.PUBLIC, **over):
        d = dict(workload="command", model_ref=None, inputs=(tree,),
                 params={"argv": ["{python}", "-c", PROG], "env": {}}, requires={},
                 limits={"wall_s": 20}, determinism="exact")
        d.update(over)
        spec = JobSpec(**d)
        h = self.store.put(encode_job_spec(spec))
        index.record(self.conn, self.store, h, kind="config", label=cls, origin="local:test")
        return spec

    def infer(self, spec):
        with sandbox.before_each_job(lambda: self.started.append(1)):
            return self.adapter.infer(spec)

    def outputs(self):
        return {r["hash"]: (r["label"], r["origin"]) for r in
                self.conn.execute("SELECT hash, label, origin FROM artifacts WHERE kind='worker-output'")}


@pytest.fixture
def rig(conn, tmp_path):
    return lambda **rt: Rig(conn, tmp_path, **rt)


def refused(code, fn, *a, **k):
    with pytest.raises(InferenceRefused) as e:
        fn(*a, **k)
    assert e.value.code == code
    return e.value


# -- 1. runs over the injected WorkerRuntime ------------------------------------------------------------
def test_runs_over_the_runtime_with_argv_cwd_and_limits_from_the_spec(rig):
    r = rig()
    tree = r.tree()
    spec = r.spec(tree, limits={"wall_s": 20, "cpu_s": 10, "memory_mb": 512, "max_output_bytes": 100_000})
    res = r.infer(spec)
    assert r.runtime.calls == [(["{python}", "-c", PROG], tree,
                                {"wall_s": 20, "cpu_s": 10, "memory_mb": 512, "max_output_bytes": 100_000})]
    assert len(r.started) == 1
    assert (res.adapter, res.workload, res.destination, res.cached) == ("command", "command", "local", False)
    assert res.spec_hash == job_spec_hash(spec) and (res.input_tokens, res.output_tokens) == (0, 0)
    rec = json.loads(r.store.get(res.output))
    assert r.store.get(rec["stdout"]) == b"HELLO INVENTED\n" and r.store.get(rec["stderr"]) == b"warn"
    assert rec["exit"] == 0 and rec["timed_out"] is False and rec["truncated"] is False


def test_adapter_surface(rig):
    r = rig()
    assert NAME == "command" and WORKLOADS == ("command",) and ADAPTER_MODULES["command"] == ".command"
    loaded, absent = load_adapters()
    assert "command" in loaded and "command" not in absent
    cap = r.adapter.capabilities()
    assert cap["workloads"] == ["command"] and cap["destination"] == "local" and cap["healthy"] is True
    assert cap["models"] == []
    assert [a.name for a in build(r.runtime, store=r.store, recorder=r.recorder, cache=r.cache,
                                  clock=Clock())] == ["command"]


# -- 2. refusals ----------------------------------------------------------------------------------------
def test_input_not_matching_its_hash_is_refused_and_nothing_runs(rig):
    r = rig()
    tree = r.tree()
    path = r.store.object_path(tree)
    path.chmod(0o600)
    path.write_bytes(path.read_bytes() + b" ")
    refused("hash_mismatch", r.infer, r.spec(tree))
    assert r.started == [] and r.runtime.calls == [] and r.outputs() == {}


def test_a_corrupt_member_is_refused_by_the_runtime(rig):
    r = rig()
    tree = r.tree()
    member = hashlib.sha256(b"hello invented\n").hexdigest()
    path = r.store.object_path(member)
    path.chmod(0o600)
    path.write_bytes(b"tampered\n")
    refused("hash_mismatch", r.infer, r.spec(tree))
    assert r.started == [] and r.outputs() == {}


def test_missing_input_is_refused(rig):
    r = rig()
    tree = r.tree()
    spec = r.spec(tree)
    r.store.object_path(tree).unlink()
    refused("input_missing", r.infer, spec)
    assert r.started == []


def test_no_sandbox_refuses_and_nothing_runs(rig):
    r = rig(mechanism="none", allow_unsandboxed=False)
    assert r.adapter.capabilities()["healthy"] is False
    spec = r.spec(r.tree())
    refused("no_sandbox", r.infer, spec)
    assert r.started == [] and r.outputs() == {}
    assert r.cache.lookup("public", job_spec_hash(spec)) is None


def test_unlabelled_input_is_refused_before_anything_runs(rig, conn):
    r = rig()
    src = r.tmp / "raw"
    src.mkdir()
    (src / "in.txt").write_text("x")
    tree = r.store.put_tree(src)                    # never indexed: no labels row
    spec = JobSpec(workload="command", model_ref=None, inputs=(tree,),
                   params={"argv": ["{python}", "-c", "pass"], "env": {}}, requires={}, limits={},
                   determinism="exact")
    h = r.store.put(encode_job_spec(spec))
    index.record(conn, r.store, h, kind="config", label=RepoClass.PUBLIC, origin="local:test")
    refused("unlabelled_input", r.infer, spec)
    assert r.started == [] and r.runtime.calls == []


def test_other_workloads_env_and_score_are_not_supported(rig):
    r = rig()
    tree = r.tree()
    chat = JobSpec(workload="chat", model_ref="provider:x", inputs=(tree,), params={"roles": ["user"]},
                   requires={}, limits={"max_tokens": 8}, determinism="exact")
    refused("not_supported", r.infer, chat)
    refused("not_supported", r.adapter.score, chat)
    refused("not_supported", r.infer, r.spec(tree, params={"argv": ["{python}", "-c", "pass"],
                                                           "env": {"A": "b"}}))
    assert r.started == []


def test_timeout_and_failures_are_refused_and_never_cached(rig):
    r = rig()
    tree = r.tree()
    spec = r.spec(tree, params={"argv": ["{python}", "-c", "import time; time.sleep(30)"], "env": {}},
                  limits={"wall_s": 1})
    refused("limit_exceeded", r.infer, spec)
    assert r.cache.lookup("public", job_spec_hash(spec)) is None and r.outputs() == {}
    bad = r.spec(tree, params={"argv": ["no-such-program-zz", "x"], "env": {}})
    refused("provider_error", r.infer, bad)
    assert r.outputs() == {}


def test_output_over_the_limit_is_refused_and_nothing_stored(rig):
    r = rig()
    spec = r.spec(r.tree(), limits={"wall_s": 20, "max_output_bytes": 4})
    refused("limit_exceeded", r.infer, spec)
    assert r.outputs() == {}


# -- 3. same spec hash: cached, zero executions ---------------------------------------------------------
def test_same_spec_hash_returns_the_cached_output_with_zero_executions(rig):
    r = rig()
    spec = r.spec(r.tree())
    first = r.infer(spec)
    assert len(r.started) == 1 and len(r.runtime.calls) == 1
    second = r.infer(spec)
    assert len(r.started) == 1 and len(r.runtime.calls) == 1            # nothing ran
    assert second.cached is True and second.output == first.output and second.label == first.label
    assert r.cache.lookup("public", first.spec_hash) == first.output


def test_nonzero_exit_is_a_result_and_is_cached(rig):
    r = rig()
    spec = r.spec(r.tree(), params={"argv": ["{python}", "-c", "import sys; sys.exit(3)"], "env": {}})
    first = r.infer(spec)
    assert json.loads(r.store.get(first.output))["exit"] == 3
    assert r.infer(spec).cached is True and len(r.runtime.calls) == 1


def test_nondeterministic_spec_always_runs_and_never_writes(rig):
    r = rig()
    spec = r.spec(r.tree(), determinism="nondeterministic")
    r.infer(spec)
    r.infer(spec)
    assert len(r.runtime.calls) == 2
    assert r.cache.lookup("public", job_spec_hash(spec)) is None


# -- 4. changed input / stricter class re-run -----------------------------------------------------------
def test_changed_input_hash_runs_again(rig):
    r = rig()
    a, b = r.tree("first\n", name="a"), r.tree("second\n", name="b")
    ra, rb = r.infer(r.spec(a)), r.infer(r.spec(b))
    assert ra.spec_hash != rb.spec_hash and ra.output != rb.output
    assert len(r.runtime.calls) == 2 and rb.cached is False


def test_a_stricter_input_class_is_a_new_partition_and_runs_again(rig, conn):
    r = rig()
    tree = r.tree()
    spec = r.spec(tree)
    first = r.infer(spec)
    index.record(conn, r.store, tree, kind="manifest", label=RepoClass.PERSONAL, origin="local:test")
    again = r.infer(spec)
    assert again.cached is False and len(r.runtime.calls) == 2
    assert again.label == "personal" and first.label == "public"
    assert r.cache.lookup("personal", first.spec_hash) == again.output
    assert r.cache.lookup("public", first.spec_hash) == first.output


# -- 5. a cache hit is re-recorded through the OutputRecorder -------------------------------------------
def test_a_cache_hit_is_re_recorded_through_the_recorder(rig):
    r = rig()
    spec = r.spec(r.tree())
    first = r.infer(spec)
    n_first = len(r.recorder.records)
    second = r.infer(spec)
    assert len(r.runtime.calls) == 1
    new = r.recorder.records[n_first:]
    rec = json.loads(r.store.get(first.output))
    expected = {rec["stdout"], rec["stderr"], rec["tree"], first.output}
    assert expected <= {h for h, _, _ in new}                          # the record and its parts, again
    assert all(origin == "local:inference" for _, _, origin in new)
    assert all(parents[0] == "artifact:" + first.spec_hash for _, parents, _ in new)
    assert second.cached is True


def test_a_cache_hit_raises_the_label_when_a_parent_got_stricter_without_changing_the_partition(rig, conn):
    r = rig()
    tree = r.tree()
    spec = r.spec(tree)
    first = r.infer(spec)
    # the spec artifact is a label parent too: raise it; the cache class moves, so seed the old entry
    r.cache.write("personal", first.spec_hash, None, first.output)
    index.record(conn, r.store, first.spec_hash, kind="config", label=RepoClass.PERSONAL, origin="local:test")
    res = r.infer(spec)
    assert res.cached is True and len(r.runtime.calls) == 1 and res.label == "personal"
    assert r.outputs()[first.output][0] == "personal"
    rec = json.loads(r.store.get(first.output))
    assert r.outputs()[rec["stdout"]][0] == "personal"


# -- 6. output record and labels ------------------------------------------------------------------------
def test_output_json_is_canonical_and_every_part_is_a_worker_output_with_the_strictest_label(rig, conn):
    r = rig()
    tree = r.tree(cls=RepoClass.PROPRIETARY)
    res = r.infer(r.spec(tree, cls=RepoClass.PERSONAL))
    raw = r.store.get(res.output)
    rec = json.loads(raw)
    assert raw == json.dumps(rec, sort_keys=True, separators=(",", ":")).encode()
    assert set(rec) == {"exit", "stderr", "stdout", "timed_out", "tree", "truncated"}
    assert res.label == "proprietary"
    outs = r.outputs()
    members = [e["sha256"] for e in __import__("hera.artifacts.manifest", fromlist=["x"]).load_tree(r.store, rec["tree"])]
    for h in [res.output, rec["stdout"], rec["stderr"], rec["tree"], *members]:
        assert outs[h] == ("proprietary", "local:inference")
        assert index.label_of(conn, h) == RepoClass.PROPRIETARY
    assert hashlib.sha256(b"done").hexdigest() in members


# -- 7. hygiene -----------------------------------------------------------------------------------------
def test_the_adapter_imports_no_privacy_oracle_network_or_recorder_module():
    tree = ast.parse((SRC / "inference" / "adapters" / "command.py").read_text())
    mods = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            mods |= {a.name for a in n.names}
        elif isinstance(n, ast.ImportFrom):
            mods.add(("." * n.level) + (n.module or ""))
            mods |= {("." * n.level) + (n.module or "") + "." + a.name for a in n.names}
    bad = ("privacy", "oracle", "outputs", "http", "socket", "urllib", "requests", "providers", "experiments")
    assert not [m for m in mods if any(b in m.replace(".", " ").split() for b in bad)], mods
