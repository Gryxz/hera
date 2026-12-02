"""INF.1: job spec v2, result cache, pure router, protocols (docs/INFERENCE.md sections 2-7, 10). Invented data."""
import ast
import hashlib
import inspect
import json
import random
import subprocess
import sys
from pathlib import Path

import pytest

from hera import inference
from hera.inference import (DETERMINISM, REFUSALS, WORKLOADS, InferenceRefused, JobSpec, ResultCache,
                            cached_or_run, encode_job_spec, job_spec_hash, label_parents, parse_job_spec,
                            provider_fingerprint, train_spec)
from hera.inference.router import PREFERENCE, Route, route, snapshot_hash

SRC = Path(__file__).resolve().parents[1] / "src" / "hera"
H1, H2, H3 = "0123456789abcdef" * 4, "fedcba9876543210" * 4, "a" * 64
DIGEST = "b" * 64


def command_spec(**over):
    d = dict(workload="command", model_ref=None, inputs=(H1,),
             params={"argv": ["python", "-m", "pytest", "-q"], "env": {}},
             requires={}, limits={"max_output_bytes": 2_000_000, "wall_s": 300}, determinism="exact")
    d.update(over)
    return JobSpec(**d)


def chat_spec(**over):
    d = dict(workload="chat", model_ref="provider:toy-remote", inputs=(H1, H2),
             params={"roles": ["system", "user"], "temperature_milli": 0}, requires={},
             limits={"max_tokens": 64}, determinism="exact")
    d.update(over)
    return JobSpec(**d)


def score_spec(**over):
    d = dict(workload="score", model_ref="sha256:" + DIGEST, inputs=(H3,),
             params={"options": ["accept", "reject"]}, requires={}, limits={}, determinism="exact")
    d.update(over)
    return JobSpec(**d)


def embed_spec(**over):
    d = dict(workload="embed", model_ref="provider:toy-embed", inputs=(H1, H2, H3), params={},
             requires={}, limits={"wall_s": 30}, determinism="exact")
    d.update(over)
    return JobSpec(**d)


def train_spec_(**over):
    return train_spec(**{"base_model": DIGEST, "tree": H1, "entry": "train", "backend": "fake", "wall_s": 60, **over})


SPECS = {"command": command_spec, "chat": chat_spec, "score": score_spec, "embed": embed_spec,
         "train": train_spec_}


def obj(spec):
    return json.loads(encode_job_spec(spec))


def dump(o):
    return json.dumps(o, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def refused(code, fn, *a, **k):
    with pytest.raises(InferenceRefused) as e:
        fn(*a, **k)
    assert e.value.code == code
    return e.value


# -- 1. interfaces.py only adds ---------------------------------------------------------------------
# SHA-256 of inspect.getsource() of every protocol that existed before INF.1 (integration 5ccb300).
EXISTING = {
    "ModelProvider": "1df6dd8e669488e70cd927648a8e34ced5b045ffd24c103c036210dc07cea3ee",
    "CapabilityProvider": "4215993a7fd1ba29488a3b5378d64188c54b06e586ff0dbb49ad00f8c4341959",
    "ArtifactStore": "e28483e6497018bb7290fafdfb9c3ec0d585484c8a7e80bb9b0bc08e0ff8bf9e",
    "StreamingArtifactStore": "9787372cb5cdf6657f01c96f4af1aac937fd4481f2f5057117c7712284a199ee",
    "WorkerRuntime": "aadc3adbe1f77e36d929f916b5bdf64708b1b809df590aebe6558ce4b38dcab5",
    "VerificationAdapter": "4165be542ac0c3df6c2dd0b6242068da021a7e25ec11dea389354b026f9e973d",
    "Oracle": "ab67540c3c743f5bb08a080cad4b2259f393b9b2de9fccae5c1a4f47f34dfae3",
    "PrivacyGate": "8117a14ece8cd06c669c34ea9f7f0fd54fd22da2dce43d7af80d3a53cd53a8fa",
    "EgressGateway": "6ee562e545482fc481280027556f5478edef741ec9d6b0fd37e77390e6b5dc1b",
}


def test_existing_protocols_unchanged_and_new_ones_added():
    from hera import interfaces
    for name, digest in EXISTING.items():
        assert hashlib.sha256(inspect.getsource(getattr(interfaces, name)).encode()).hexdigest() == digest, name
    for name, members in {"InferenceBackend": ("health", "capabilities", "infer", "score"),
                          "OutputRecorder": ("check_parents", "record_output")}.items():
        proto = getattr(interfaces, name)
        assert all(callable(getattr(proto, m)) for m in members)


def test_interfaces_gains_no_runtime_import_of_inference():
    code = "import sys, hera.interfaces; print('hera.inference' in sys.modules)"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "False"


# -- 2-5. job spec ----------------------------------------------------------------------------------
def test_workload_enum_is_exact():
    assert WORKLOADS == ("command", "chat", "score", "embed", "train")
    assert DETERMINISM == ("exact", "seeded", "nondeterministic")
    assert set(PREFERENCE) == set(WORKLOADS) - {"train"}     # no inference adapter declares `train`: it is never routed


def test_doc_example_is_canonical():
    doc = (b'{"determinism":"exact","inputs":["' + H1.encode() + b'"],"limits":{"max_output_bytes":2000000,'
           b'"wall_s":300},"model_ref":null,"params":{"argv":["python","-m","pytest","-q"],"env":{}},'
           b'"requires":{},"v":2,"workload":"command"}')
    assert encode_job_spec(parse_job_spec(doc)) == doc == encode_job_spec(command_spec())


@pytest.mark.parametrize("workload", WORKLOADS)
def test_round_trip_and_hash_each_workload(workload):
    spec = SPECS[workload]()
    data = encode_job_spec(spec)
    assert encode_job_spec(parse_job_spec(data)) == data
    assert parse_job_spec(data) == spec
    assert job_spec_hash(spec) == hashlib.sha256(data).hexdigest()
    assert not data.endswith(b"\n") and b" " not in data


@pytest.mark.parametrize("workload", WORKLOADS)
def test_non_canonical_bytes_refused(workload):
    data = encode_job_spec(SPECS[workload]())
    o = json.loads(data)
    spaced = json.dumps(o, sort_keys=True).encode()
    unsorted = json.dumps(dict(reversed(list(o.items()))), separators=(",", ":")).encode()
    upper = data.replace(o["inputs"][0].encode(), o["inputs"][0].upper().encode())
    for bad in (spaced, unsorted, data + b"\n", upper, b"\xef\xbb\xbf" + data):
        assert bad != data
        refused("bad_spec", parse_job_spec, bad)


def test_unicode_strings_are_kept_as_given():
    spec = command_spec(params={"argv": ["echo", "café", "café"], "env": {"LANG": "C.UTF-8"}})
    data = encode_job_spec(spec)
    assert "café".encode() in data and "café".encode() in data
    assert parse_job_spec(data).params["argv"][2] == "café"


def mutated(base, path, value):
    o = obj(base)
    target = o
    for k in path[:-1]:
        target = target[k]
    if value is KeyError:
        del target[path[-1]]
    else:
        target[path[-1]] = value
    return dump(o)


BAD = {
    "float limit": (command_spec, ("limits", "wall_s"), 1.5),
    "float in env": (command_spec, ("params", "env"), {"X": 1.0}),
    "bool for int": (command_spec, ("limits", "wall_s"), True),
    "unknown key": (command_spec, ("labels",), ["public"]),
    "unknown params key": (command_spec, ("params", "shell"), True),
    "missing key": (command_spec, ("requires",), KeyError),
    "v 1": (command_spec, ("v",), 1),
    "v 3": (command_spec, ("v",), 3),
    "257 inputs": (embed_spec, ("inputs",), [H1] * 257),
    "no inputs": (embed_spec, ("inputs",), []),
    "stream in params": (chat_spec, ("params", "stream"), True),
    "stream in env": (command_spec, ("params", "env"), {"stream": "1"}),
    "seeded without seed": (chat_spec, ("determinism",), "seeded"),
    "score not exact": (score_spec, ("determinism",), "seeded"),
    "score nondeterministic": (score_spec, ("determinism",), "nondeterministic"),
    "unknown determinism": (command_spec, ("determinism",), "mostly"),
    "command with model": (command_spec, ("model_ref",), "provider:toy"),
    "free model name": (chat_spec, ("model_ref",), "gpt-toy"),
    "chat without model": (chat_spec, ("model_ref",), None),
    "short digest": (score_spec, ("model_ref",), "sha256:abc"),
    "chat without max_tokens": (chat_spec, ("limits",), {}),
    "limit not for workload": (command_spec, ("limits", "max_tokens"), 5),
    "score with limits": (score_spec, ("limits",), {"wall_s": 5}),
    "zero limit": (command_spec, ("limits", "wall_s"), 0),
    "roles length": (chat_spec, ("params", "roles"), ["user"]),
    "bad role": (chat_spec, ("params", "roles"), ["system", "tool"]),
    "temperature high": (chat_spec, ("params", "temperature_milli"), 2001),
    "one option": (score_spec, ("params", "options"), ["accept"]),
    "27 options": (score_spec, ("params", "options"), [f"o{i}" for i in range(27)]),
    "duplicate options": (score_spec, ("params", "options"), ["a", "a"]),
    "bad option name": (score_spec, ("params", "options"), ["a b", "c"]),
    "two score inputs": (score_spec, ("inputs",), [H1, H2]),
    "two command inputs": (command_spec, ("inputs",), [H1, H2]),
    "empty argv": (command_spec, ("params", "argv"), []),
    "embed params": (embed_spec, ("params",), {"dim": 8}),
    "unknown requires": (command_spec, ("requires", "max_seconds"), 5),
    "negative gpu_count": (command_spec, ("requires", "gpu_count"), -1),
    "requires bool": (command_spec, ("requires", "gpu_count"), False),
    "long string": (command_spec, ("params", "argv"), ["x" * 4097]),
    "input not hex": (embed_spec, ("inputs",), ["g" * 64]),
}


@pytest.mark.parametrize("case", sorted(BAD))
def test_bad_specs_refused(case):
    base, path, value = BAD[case]
    refused("bad_spec", parse_job_spec, mutated(base(), path, value))


def test_bad_spec_refused_by_encode_too():
    refused("bad_spec", encode_job_spec, command_spec(limits={"wall_s": 1.5}))
    refused("bad_spec", encode_job_spec, command_spec(limits={"wall_s": True}))
    refused("bad_spec", encode_job_spec, chat_spec(params={"roles": ["system", "user"], "stream": False}))
    refused("bad_spec", encode_job_spec, chat_spec(determinism="seeded"))
    assert encode_job_spec(chat_spec(determinism="seeded", params={"roles": ["system", "user"], "seed": 7}))
    refused("bad_spec", encode_job_spec, score_spec(determinism="seeded"))


def test_size_limit_65537_bytes():
    o = obj(command_spec())
    o["params"]["argv"] = ["x" * 4000] * 16
    o["params"]["env"] = {"P": ""}
    o["params"]["env"]["P"] = "y" * (65_537 - len(dump(o)))
    assert len(dump(o)) == 65_537
    refused("bad_spec", parse_job_spec, dump(o))
    o["params"]["env"]["P"] = o["params"]["env"]["P"][:-1]
    assert len(dump(o)) == 65_536
    assert encode_job_spec(parse_job_spec(dump(o))) == dump(o)
    refused("bad_spec", encode_job_spec, command_spec(params={"argv": ["x" * 4096] * 16, "env": {}}))


def test_unknown_workload_and_garbage():
    refused("unknown_workload", parse_job_spec, mutated(command_spec(), ("workload",), "rerank"))
    refused("unknown_workload", encode_job_spec, command_spec(workload="rerank"))
    refused("bad_spec", parse_job_spec, mutated(command_spec(), ("workload",), 3))
    for raw in (b"", b"[]", b"not json", b'{"v":2,"v":2}', b"\xff\xfe", b'{"a":NaN}', b'{"a":1e3}'):
        refused("bad_spec", parse_job_spec, raw)


def test_refusal_codes_are_fixed():
    assert len(REFUSALS) == len(set(REFUSALS)) == 15
    with pytest.raises(ValueError):
        InferenceRefused("because")
    e = InferenceRefused("blocked", "gateway: default deny")
    assert e.code == "blocked" and e.detail == "gateway: default deny"


def test_jobspec_mappings_are_read_only():
    spec = command_spec()
    with pytest.raises(TypeError):
        spec.params["argv"] = ["rm"]
    with pytest.raises(TypeError):
        spec.limits["wall_s"] = 1
    assert isinstance(spec.params["argv"], tuple)


def test_label_parents():
    s = score_spec()
    h = job_spec_hash(s)
    assert label_parents(s, h) == ("artifact:" + h, "artifact:" + H3, "artifact:" + DIGEST)
    c = chat_spec(inputs=(H1, H1), params={"roles": ["system", "user"]})
    assert label_parents(c, job_spec_hash(c)) == ("artifact:" + job_spec_hash(c), "artifact:" + H1)


# -- 6-9. router ------------------------------------------------------------------------------------
def cap(adapter, destination, workloads, models=(), healthy=True, **extra):
    d = {"adapter": adapter, "destination": destination, "workloads": sorted(workloads),
         "models": sorted(models), "runtime": extra.pop("runtime", None), "runtime_version": None,
         "slots": None, "accel": extra.pop("accel", None), "gpu_count": extra.pop("gpu_count", None),
         "mem_bytes": extra.pop("mem_bytes", None), "healthy": healthy}
    d.update(extra)
    return d


SNAPSHOT = [
    cap("command", "local", ["command"], runtime="sandbox:bwrap", mem_bytes=16 << 30),
    cap("openai", "provider-b", ["chat"], ["provider:toy-remote"]),
    cap("openai", "provider-a", ["chat"], ["provider:toy-remote"]),
    cap("openai", "local", ["chat"], ["provider:toy-local"]),
    cap("llamacpp", "local", ["score"], ["sha256:" + DIGEST], runtime="llama.cpp", gpu_count=1),
]
ALL = {"local", "provider-a", "provider-b"}


def test_same_inputs_same_route_and_shuffle_invariant():
    spec = chat_spec()
    first = route(spec, SNAPSHOT, ALL)
    assert first == Route("openai", "provider-a", snapshot_hash(SNAPSHOT))
    rng = random.Random(7)
    for _ in range(20):
        shuffled = SNAPSHOT[:]
        rng.shuffle(shuffled)
        assert route(spec, shuffled, set(ALL)) == first
        assert snapshot_hash(shuffled) == first.snapshot_hash
    assert route(command_spec(), SNAPSHOT, ALL) == Route("command", "local", first.snapshot_hash)
    assert route(score_spec(), SNAPSHOT, ALL).adapter == "llamacpp"


def test_snapshot_hash_is_sha256_of_sorted_canonical_json():
    ordered = sorted(SNAPSHOT, key=lambda e: (e["adapter"], e["destination"]))
    canon = json.dumps(ordered, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    assert snapshot_hash(SNAPSHOT) == hashlib.sha256(canon).hexdigest()
    changed = [dict(SNAPSHOT[0], healthy=False)] + SNAPSHOT[1:]
    assert snapshot_hash(changed) != snapshot_hash(SNAPSHOT)


def test_local_preferred_then_destination_name():
    snap = SNAPSHOT + [cap("openai", "local", ["chat"], ["provider:toy-remote"])]
    assert route(chat_spec(), snap, ALL).destination == "local"
    assert route(chat_spec(), SNAPSHOT, {"local", "provider-b"}).destination == "provider-b"


def test_embed_prefers_openai_then_llamacpp():
    snap = [cap("llamacpp", "local", ["embed"], ["provider:toy-embed"]),
            cap("openai", "provider-a", ["embed"], ["provider:toy-embed"])]
    assert route(embed_spec(), snap, ALL).adapter == "openai"
    assert route(embed_spec(), snap, {"local"}) == Route("llamacpp", "local", snapshot_hash(snap))


def test_refusals_each_step():
    refused("unknown_workload", route, command_spec(workload="rerank"), SNAPSHOT, ALL)          # 1
    refused("no_adapter", route, embed_spec(), SNAPSHOT, ALL)                                   # 2
    refused("no_adapter", route, chat_spec(), [], ALL)
    sick = [dict(e, healthy=False) for e in SNAPSHOT] + [dict(SNAPSHOT[1], healthy="yes")]
    refused("unhealthy", route, chat_spec(), sick, ALL)                                         # 3
    refused("not_permitted", route, chat_spec(), SNAPSHOT[1:3], {"local"})                      # 4
    refused("not_permitted", route, command_spec(), SNAPSHOT, set())
    refused("model_unavailable", route, chat_spec(model_ref="provider:absent"), SNAPSHOT, ALL)   # 5
    refused("model_unavailable", route, score_spec(model_ref="sha256:" + "c" * 64), SNAPSHOT, ALL)
    refused("requirement_unmet", route, command_spec(requires={"gpu_count": 1}), SNAPSHOT, ALL)  # 6 null
    refused("requirement_unmet", route, command_spec(requires={"min_mem_bytes": 32 << 30}), SNAPSHOT, ALL)
    refused("requirement_unmet", route, command_spec(requires={"runtime": "sandbox:none"}), SNAPSHOT, ALL)
    refused("requirement_unmet", route, score_spec(requires={"accel": "cuda"}), SNAPSHOT, ALL)
    assert route(command_spec(requires={"min_mem_bytes": 16 << 30, "runtime": "sandbox:bwrap",
                                        "adapter": "command"}), SNAPSHOT, ALL).adapter == "command"
    stray = [cap("llamacpp", "local", ["chat"], ["provider:toy-remote"])]
    refused("no_adapter", route, chat_spec(), stray, ALL)                                       # 7
    refused("bad_spec", route, chat_spec(limits={}), SNAPSHOT, ALL)


def test_refusal_detail_carries_no_payload():
    spec = chat_spec(model_ref="provider:secret-model-name")
    e = refused("model_unavailable", route, spec, SNAPSHOT, ALL)
    assert "secret" not in str(e)


def test_score_never_routes_to_openai_or_remote():
    liar = [cap("openai", "local", ["score", "chat"], ["sha256:" + DIGEST]),
            cap("openai", "provider-a", ["score"], ["sha256:" + DIGEST])]
    refused("no_adapter", route, score_spec(), liar, ALL)
    remote_llama = [cap("llamacpp", "provider-a", ["score"], ["sha256:" + DIGEST])]
    refused("no_adapter", route, score_spec(), remote_llama, ALL)
    assert route(score_spec(), liar + SNAPSHOT, ALL) == Route("llamacpp", "local", snapshot_hash(liar + SNAPSHOT))


def test_destination_outside_permitted_never_chosen():
    rng = random.Random(11)
    dests = sorted(ALL)
    for _ in range(50):
        permitted = {d for d in dests if rng.random() < 0.5}
        try:
            r = route(chat_spec(), SNAPSHOT, permitted)
        except InferenceRefused as e:
            assert e.code in ("not_permitted", "model_unavailable")
            assert not permitted & {"provider-a", "provider-b"}
            continue
        assert r.destination in permitted


def test_route_is_pure_no_clock_or_io(monkeypatch):
    import builtins
    import time
    def boom(*a, **k):
        raise AssertionError("router touched the clock or the file system")
    monkeypatch.setattr(time, "time", boom)
    monkeypatch.setattr(time, "monotonic", boom)
    monkeypatch.setattr(builtins, "open", boom)
    assert route(chat_spec(), SNAPSHOT, ALL).destination == "provider-a"


# -- 9, 13. static import checks --------------------------------------------------------------------
def imports_of(path: Path, text: str | None = None) -> set[str]:
    """Absolute dotted names a module imports (relative imports resolved against its package)."""
    tree = ast.parse(path.read_text(encoding="utf-8") if text is None else text)
    package = list(path.relative_to(SRC.parent).with_suffix("").parts[:-1])
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package[:len(package) - (node.level - 1)]
                mod = ".".join(base + ([node.module] if node.module else []))
            else:
                mod = node.module or ""
            names.add(mod)
            names.update(f"{mod}.{a.name}" for a in node.names)
    return names


def inference_modules():
    files = sorted((SRC / "inference").rglob("*.py"))
    assert SRC / "inference" / "router.py" in files
    return files


def hits(names, banned):
    return sorted(n for n in names for b in banned
                  if n == b or n.startswith(b + ".") or n.split(".")[0] == b)


def test_router_imports_nothing_banned():
    names = imports_of(SRC / "inference" / "router.py")
    assert not hits(names, ("hera.privacy", "hera.oracle", "time", "datetime", "random", "socket",
                            "http", "urllib", "ssl"))


def test_inference_imports_no_authority_network_or_recorder():
    banned = ("hera.privacy", "hera.oracle", "hera.experiments.promotion", "hera.artifacts.outputs",
              "socket", "http", "urllib", "ssl", "time", "datetime")
    for path in inference_modules():
        assert not hits(imports_of(path), banned), path


def test_static_check_catches_planted_imports():
    banned = ("hera.privacy", "hera.oracle", "hera.artifacts.outputs", "time")
    for planted in ("from ..artifacts import outputs\n", "from ..artifacts.outputs import X\n",
                    "import hera.artifacts.outputs\n", "from ..privacy import gate\n",
                    "from .. import privacy\n", "from hera.oracle.model import CheckSet\n",
                    "import time\n"):
        for where in (SRC / "inference" / "router.py", SRC / "inference" / "adapters" / "x.py"):
            if where.name == "x.py" and planted.startswith("from .."):
                planted = "from ." + planted[4:]
            assert hits(imports_of(where, planted), banned), (where, planted)
    assert not hits(imports_of(SRC / "inference" / "router.py", "from . import JobSpec\n"), banned)


def test_inference_package_does_not_load_recorder_or_privacy():
    code = ("import sys, hera.inference, hera.inference.router; "
            "print(sorted(m for m in sys.modules if m.startswith(('hera.privacy', 'hera.oracle', "
            "'hera.artifacts')) ))")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "[]"


# -- 10, 11. result cache ---------------------------------------------------------------------------
class FakeStore:
    def __init__(self, present=()):
        self.present = set(present)

    def has(self, h):
        return h in self.present


OUT = "d" * 64


def test_cache_round_trip(tmp_path):
    cache = ResultCache(FakeStore({OUT}), tmp_path)
    sh = job_spec_hash(command_spec())
    assert cache.lookup("personal", sh) is None
    cache.write("personal", sh, None, OUT)
    assert (tmp_path / "personal" / sh).read_bytes() == OUT.encode()
    assert cache.lookup("personal", sh) == OUT
    assert [p.name for p in (tmp_path / "personal").iterdir()] == [sh]      # temp file renamed away


def test_cache_default_root_under_hera_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERA_HOME", str(tmp_path / "home"))
    cache = ResultCache(FakeStore())
    assert cache.root == tmp_path / "home" / "inference" / "results"


@pytest.mark.parametrize("content", [b"", OUT[:-1].encode(), OUT.upper().encode(), (OUT + "\n").encode(),
                                     b"z" * 64, b"\xff" * 64])
def test_cache_malformed_entry_is_miss(tmp_path, content):
    cache = ResultCache(FakeStore({OUT, OUT.upper()}), tmp_path)
    sh = job_spec_hash(command_spec())
    (tmp_path / "public").mkdir()
    (tmp_path / "public" / sh).write_bytes(content)
    assert cache.lookup("public", sh) is None


def test_cache_entry_whose_object_is_gone_is_miss_and_overwritten(tmp_path):
    store = FakeStore()
    cache = ResultCache(store, tmp_path)
    sh = job_spec_hash(command_spec())
    cache.write("public", sh, None, OUT)
    assert cache.lookup("public", sh) is None
    runs = []
    new = "e" * 64
    store.present.add(new)
    assert cached_or_run(cache, "public", sh, None, "exact", lambda: runs.append(1) or new) == (new, False)
    assert cache.lookup("public", sh) == new and runs == [1]


def test_cached_or_run_hits_skip_run(tmp_path):
    cache = ResultCache(FakeStore({OUT}), tmp_path)
    sh = job_spec_hash(chat_spec())
    runs = []
    run = lambda: runs.append(1) or OUT                                      # noqa: E731
    assert cached_or_run(cache, "personal", sh, None, "exact", run) == (OUT, False)
    assert cached_or_run(cache, "personal", sh, None, "exact", run) == (OUT, True)
    assert cached_or_run(cache, "personal", sh, None, "seeded", run) == (OUT, True)
    assert runs == [1]


def test_nondeterministic_never_reads_or_writes(tmp_path):
    cache = ResultCache(FakeStore({OUT}), tmp_path)
    sh = job_spec_hash(chat_spec(determinism="nondeterministic"))
    runs = []
    for _ in range(2):
        assert cached_or_run(cache, "public", sh, None, "nondeterministic",
                             lambda: runs.append(1) or OUT) == (OUT, False)
    assert runs == [1, 1]
    assert not tmp_path.exists() or not any(tmp_path.rglob("*"))
    cache.write("public", sh, None, OUT)                       # a planted entry is not read either
    assert cached_or_run(cache, "public", sh, None, "nondeterministic", lambda: OUT) == (OUT, False)


def test_no_entry_for_refusal_error_or_abstention(tmp_path):
    cache = ResultCache(FakeStore({OUT}), tmp_path)
    sh = job_spec_hash(score_spec())

    def refuse():
        raise InferenceRefused("blocked", "gateway")

    def fail():
        raise RuntimeError("provider down")
    with pytest.raises(InferenceRefused):
        cached_or_run(cache, "public", sh, None, "exact", refuse)
    with pytest.raises(RuntimeError):
        cached_or_run(cache, "public", sh, None, "exact", fail)
    assert cached_or_run(cache, "public", sh, None, "exact", lambda: (OUT, False)) == (OUT, False)
    assert cache.lookup("public", sh) is None


def test_cache_partitions_by_class(tmp_path):
    cache = ResultCache(FakeStore({OUT}), tmp_path)
    sh = job_spec_hash(command_spec())
    cache.write("public", sh, None, OUT)
    for other in ("personal", "proprietary", "sensitive"):
        assert cache.lookup(other, sh) is None
    runs = []
    assert cached_or_run(cache, "sensitive", sh, None, "exact", lambda: runs.append(1) or OUT) == (OUT, False)
    assert runs == [1]
    with pytest.raises(ValueError):
        cache.lookup("../public", sh)
    with pytest.raises(ValueError):
        cache.lookup("public", "../" + sh)


def test_provider_fingerprint_changes_entry_name(tmp_path):
    cache = ResultCache(FakeStore({OUT}), tmp_path)
    sh = job_spec_hash(chat_spec())
    base = provider_fingerprint("openai_compat", "https://api.example.invalid/v1", "toy-model")
    canon = b'{"kind":"openai_compat","model":"toy-model","url":"https://api.example.invalid/v1"}'
    assert base == hashlib.sha256(canon).hexdigest()
    cache.write("personal", sh, base, OUT)
    assert cache.lookup("personal", sh, base) == OUT
    assert (tmp_path / "personal" / f"{sh}.{base}").exists()
    assert cache.lookup("personal", sh) is None
    for changed in (provider_fingerprint("openai_compat_other", "https://api.example.invalid/v1", "toy-model"),
                    provider_fingerprint("openai_compat", "https://other.example.invalid/v1", "toy-model"),
                    provider_fingerprint("openai_compat", "https://api.example.invalid/v1", "toy-model-2")):
        assert changed != base
        assert cache.lookup("personal", sh, changed) is None


def test_module_exports():
    for name in ("JobSpec", "InferResult", "ScoreResult", "ResultCache", "cached_or_run", "REFUSALS",
                 "SCORE_ABSTAIN"):
        assert name in inference.__all__


def test_train_is_never_routed_whatever_a_snapshot_claims():
    """`train` jobs are placed by hera.dacp on a pinned worker; a snapshot entry that claims the workload (a
    worker's claim) must get the ordinary refusal, not a KeyError on the preference table."""
    spec = train_spec_()
    claims = [{"adapter": "command", "destination": "local", "healthy": True, "workloads": ["train"],
               "models": [spec.model_ref]}]
    for snapshot in ([], claims):
        with pytest.raises(InferenceRefused) as e:
            route(spec, snapshot, {"local"})
        assert e.value.code == "no_adapter"
