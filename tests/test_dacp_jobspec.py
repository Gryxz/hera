"""Job spec workload `train` (ticket T13). Invented data only."""
import json

import pytest

from hera import inference as I
from hera.inference import (InferenceRefused, JobSpec, encode_job_spec, job_spec_hash, parse_job_spec, train_spec)
from hera.inference.adapters.command import CommandAdapter

MODEL = "ab" * 32
TREE = "cd" * 32


def spec(**over):
    kw = dict(base_model=MODEL, tree=TREE, entry="train", backend="fake", wall_s=120)
    kw.update(over)
    return train_spec(**kw)


def raw(**over):
    d = dict(workload="train", model_ref="sha256:" + MODEL, inputs=(TREE,),
             params={"entry": "train", "backend": "fake"}, requires={}, limits={"wall_s": 120},
             determinism="nondeterministic")
    d.update(over)
    return JobSpec(**d)


def refused(code, fn, *a, **k):
    with pytest.raises(InferenceRefused) as e:
        fn(*a, **k)
    assert e.value.code == code
    return e.value


def test_constants():
    assert I.WORKLOADS == ("command", "chat", "score", "embed", "train")
    assert I.TRAIN_ENTRIES == ("train", "eval", "preflight", "tokenize")
    assert I.TRAIN_BACKENDS == ("mlx", "torch", "fake")
    assert I.SPEC_VERSION == 2


def test_train_spec_round_trips():
    for entry in I.TRAIN_ENTRIES:
        for backend in I.TRAIN_BACKENDS:
            s = spec(entry=entry, backend=backend)
            data = encode_job_spec(s)
            assert parse_job_spec(data) == s
            assert encode_job_spec(parse_job_spec(data)) == data
            assert job_spec_hash(s) == job_spec_hash(parse_job_spec(data))
    o = json.loads(encode_job_spec(spec()))
    assert o == {"v": 2, "workload": "train", "model_ref": "sha256:" + MODEL, "inputs": [TREE],
                 "params": {"backend": "fake", "entry": "train"}, "requires": {}, "limits": {"wall_s": 120},
                 "determinism": "nondeterministic"}
    encode_job_spec(raw(limits={"wall_s": 5, "max_output_bytes": 1000}))


def test_train_spec_refusals():
    cases = {
        "provider model_ref": raw(model_ref="provider:toy"),
        "no model_ref": raw(model_ref=None),
        "short hash": raw(model_ref="sha256:" + "ab" * 31),
        "missing wall_s": raw(limits={}),
        "missing wall_s, other limit": raw(limits={"max_output_bytes": 10}),
        "unknown entry": raw(params={"entry": "fit", "backend": "fake"}),
        "unknown backend": raw(params={"entry": "train", "backend": "cuda"}),
        "two inputs": raw(inputs=(TREE, MODEL)),
        "exact": raw(determinism="exact"),
        "seeded": raw(determinism="seeded", params={"entry": "train", "backend": "fake", "seed": 1}),
        "extra param": raw(params={"entry": "train", "backend": "fake", "argv": ["x"]}),
        "env param": raw(params={"entry": "train", "backend": "fake", "env": {}}),
        "missing param": raw(params={"entry": "train"}),
        "cpu_s limit": raw(limits={"wall_s": 5, "cpu_s": 5}),
        "memory limit": raw(limits={"wall_s": 5, "memory_mb": 5}),
        "entry not a string": raw(params={"entry": ["train"], "backend": "fake"}),
    }
    for name, s in cases.items():
        refused("bad_spec", encode_job_spec, s)
        assert name
    refused("bad_spec", encode_job_spec, spec(base_model="sha256:" + MODEL))   # a prefix would be doubled


def test_train_cannot_carry_argv_or_env():
    for key in ("argv", "env"):
        refused("bad_spec", encode_job_spec, raw(params={"entry": "train", "backend": "fake", key: []}))
    data = json.loads(encode_job_spec(spec()))
    data["params"]["argv"] = ["python"]
    refused("bad_spec", parse_job_spec, json.dumps(data, sort_keys=True, separators=(",", ":")).encode())


def test_existing_workloads_unchanged():
    from test_inference_router import SPECS
    assert set(SPECS) == {"command", "chat", "score", "embed", "train"}
    for name in ("command", "chat", "score", "embed"):
        s = SPECS[name]()
        data = encode_job_spec(s)
        assert parse_job_spec(data) == s
    # the same bytes as before the change for a command spec (the doc example of tests/test_inference_router.py)
    h1 = "0123456789abcdef" * 4
    doc = (b'{"determinism":"exact","inputs":["' + h1.encode() + b'"],"limits":{"max_output_bytes":2000000,'
           b'"wall_s":300},"model_ref":null,"params":{"argv":["python","-m","pytest","-q"],"env":{}},'
           b'"requires":{},"v":2,"workload":"command"}')
    assert encode_job_spec(parse_job_spec(doc)) == doc
    refused("unknown_workload", parse_job_spec, doc.replace(b'"workload":"command"', b'"workload":"rerank"'))


def test_command_adapter_still_refuses_train():
    adapter = CommandAdapter.__new__(CommandAdapter)
    e = refused("not_supported", adapter.infer, spec())
    assert "command" in e.detail
