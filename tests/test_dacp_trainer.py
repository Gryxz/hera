"""T12: trainer entry points and the fake backend. In-process, no sandbox, invented data."""
import array
import dataclasses
import hashlib
import importlib.util
import json
import subprocess
import sys

import pytest

from hera.dacp import records, tensorfile
from hera.dacp.trainer import core, fake_backend

STEPS_H = 10


def sha(b):
    return hashlib.sha256(b).hexdigest()


def zero_state():
    return {"l0.q_proj.b": ((2, 4), array.array("f", [0.0] * 8)),
            "l0.v_proj.b": ((1, 4), array.array("f", [0.0] * 4))}


def a_tensors():
    return {"l0.q_proj.a": ((4, 4), array.array("f", [0.1] * 16)),
            "l0.v_proj.a": ((4, 4), array.array("f", [0.2] * 16))}


def examples(n, base=0):
    return tuple(tensorfile.Example(base + i, i % 2, (1, 2, 3 + i)) for i in range(n))


def build(tmp_path, *, steps_h=STEPS_H, min_steps=5, n_examples=8, **job_over):
    a_b = tensorfile.encode(a_tensors())
    state_b = tensorfile.encode(zero_state())
    job = dataclasses.replace(records.example_job(), n_tensors=2, n_params=12, a_file=sha(a_b), steps_h=steps_h,
                              min_steps=min_steps, batch=2, **job_over)
    job_b = records.encode(job)
    shard_b = tensorfile.encode_tokens({"train": examples(n_examples)})
    rs = records.RoundSpec(job=sha(job_b), base_checkpoint="0" * 64, state=sha(state_b), shard=sha(shard_b),
                           round=3, slot=1, attempt=0, steps_h=steps_h, shard_examples=n_examples, salt=0)
    files = {"job.json": job_b, "round.json": records.encode(rs), "state.hdt": state_b, "a.hdt": a_b,
             "shard.tok": shard_b}
    for name, data in files.items():
        (tmp_path / name).write_bytes(data)
    return job, rs, files


def test_train_writes_delta_and_receipt(tmp_path):
    job, rs, files = build(tmp_path)
    assert core.run("train", "fake", str(tmp_path), None, None) == 0
    delta_b = (tmp_path / "out/delta.hdt").read_bytes()
    delta, salt = tensorfile.decode(delta_b)
    assert salt == 0 and set(delta) == set(zero_state())
    r = records.decode((tmp_path / "out/receipt.json").read_bytes(), kind="dacp/receipt")
    assert r.job == sha(files["job.json"]) and r.round_spec == sha(files["round.json"])
    assert r.state == rs.state and r.delta == sha(delta_b)
    assert (r.round, r.slot, r.backend, r.trainer_version) == (3, 1, "fake", "1")
    assert r.steps_done == job.steps_h and r.yielded is False
    assert r.examples == STEPS_H * 2 and r.tok_count == sum(len(examples(8)[i % 8].tokens) for i in range(20))


def test_fake_training_moves_toward_the_target(tmp_path):
    job, _, _ = build(tmp_path)
    assert core.run("train", "fake", str(tmp_path), None, None) == 0
    delta, _ = tensorfile.decode((tmp_path / "out/delta.hdt").read_bytes())
    state = zero_state()
    new = {n: (state[n][0], array.array("f", [x + d for x, d in zip(state[n][1], delta[n][1])])) for n in state}
    before, after = fake_backend.loss_e6(job, state), fake_backend.loss_e6(job, new)
    assert after < before
    assert abs(after - round(before * 0.875 ** (2 * job.steps_h))) <= 2


def test_yield_stops_early(tmp_path):
    job, _, _ = build(tmp_path)
    ctl = tmp_path / "ctl"
    ctl.mkdir()
    (ctl / "yield").write_bytes(b"")
    assert core.run("train", "fake", str(tmp_path), None, str(ctl)) == 0
    r = records.decode((tmp_path / "out/receipt.json").read_bytes(), kind="dacp/receipt")
    assert r.steps_done == job.min_steps and r.yielded is True
    (ctl / "yield").unlink()
    (ctl / "throttle").write_bytes(b"")
    assert core.control_reader(str(ctl))() == "throttle" and core.control_reader(None)() == ""


def test_bad_inputs_exit_2(tmp_path):
    job, rs, files = build(tmp_path)
    bad = dataclasses.replace(rs, state="1" * 64)
    (tmp_path / "round.json").write_bytes(records.encode(bad))
    assert core.run("train", "fake", str(tmp_path), None, None) == 2
    (tmp_path / "round.json").write_bytes(files["round.json"])
    (tmp_path / "a.hdt").unlink()
    assert core.run("train", "fake", str(tmp_path), None, None) == 2
    (tmp_path / "a.hdt").write_bytes(files["a.hdt"])
    (tmp_path / "job.json").write_bytes(files["job.json"] + b" ")
    assert core.run("train", "fake", str(tmp_path), None, None) == 2
    (tmp_path / "job.json").write_bytes(files["job.json"])
    assert core.run("train", "fake", str(tmp_path), None, None) == 0
    # shard of the wrong size, state layout against the manifest
    (tmp_path / "round.json").write_bytes(records.encode(dataclasses.replace(rs, shard_examples=7)))
    assert core.run("train", "fake", str(tmp_path), None, None) == 2
    assert core.run("nonsense", "fake", str(tmp_path), None, None) == 2
    assert core.run("train", "no-such-backend", str(tmp_path), None, None) == 2


def test_layout_checks(tmp_path):
    job, _, _ = build(tmp_path)
    good = tensorfile.layout(tensorfile.encode(zero_state()))
    assert core.layout_for(job, good) == good
    with pytest.raises(Exception):
        core.layout_for(dataclasses.replace(job, n_params=13), good)
    with pytest.raises(Exception):
        core.layout_for(job, (("l0.q_proj.a", (2, 4)), ("l0.v_proj.b", (1, 4))))


@pytest.mark.parametrize(("entry", "backend", "dependency"), [
    ("train", "mlx", "mlx_lm"),
    ("preflight", "torch", "torch"),
])
def test_unavailable_backend_exits_3(tmp_path, entry, backend, dependency):
    if importlib.util.find_spec(dependency) is not None:
        pytest.skip(f"{dependency} is installed here")
    build(tmp_path)
    assert core.run(entry, backend, str(tmp_path), None, None) == 3


def test_eval_report_shape(tmp_path):
    job, _, files = build(tmp_path)
    (tmp_path / "cand").mkdir()
    state = zero_state()
    for i in range(3):
        c = {n: (s, array.array("f", [0.1 * i] * len(v))) for n, (s, v) in state.items()}
        (tmp_path / f"cand/{i}.hdt").write_bytes(tensorfile.encode(c))
    req = records.EvalRequest(job=sha(files["job.json"]), n_candidates=3,
                              sets=("probe", "canary", "regress", "heldout"), salt=0)
    (tmp_path / "eval.json").write_bytes(records.encode(req))
    sets_b = tensorfile.encode_tokens({"probe": examples(5), "canary": examples(2), "regress": examples(2),
                                       "heldout": examples(4)})
    (tmp_path / "sets.tok").write_bytes(sets_b)
    assert core.run("eval", "fake", str(tmp_path), None, None) == 0
    rep = records.decode((tmp_path / "out/eval-report.json").read_bytes(), kind="dacp/eval-report")
    assert len(rep.scores) == 3 and rep.backend == "fake"
    assert rep.request == sha(records.encode(req))
    assert all(s.probe_n == 5 and s.heldout_n == 4 and len(s.heldout_pass) == 4 for s in rep.scores)
    assert rep.scores[0].probe_loss_e6 == fake_backend.loss_e6(job, zero_state())
    # without heldout in the request the heldout fields are 0 and empty
    req2 = dataclasses.replace(req, sets=("probe",), n_candidates=1)
    (tmp_path / "eval.json").write_bytes(records.encode(req2))
    assert core.run("eval", "fake", str(tmp_path), None, None) == 0
    rep = records.decode((tmp_path / "out/eval-report.json").read_bytes(), kind="dacp/eval-report")
    assert rep.scores[0].heldout_n == 0 and rep.scores[0].heldout_pass == ()


def test_preflight_writes_a_report(tmp_path):
    job, _, _ = build(tmp_path)
    assert core.run("preflight", "fake", str(tmp_path), None, None) == 0
    rep = records.decode((tmp_path / "out/preflight.json").read_bytes(), kind="dacp/preflight")
    assert rep.device_ok and rep.base_model == job.base_model and rep.vocab_probe == sha(b"fake")


def test_tokenize_round_trip(tmp_path):
    build(tmp_path, seq_cap=4)
    rows = [{"id": 0, "set": "train", "text": "abcdef", "label": 1}, {"id": 1, "set": "train", "text": "xy", "label": 0},
            {"id": 0, "set": "probe", "text": "hi", "label": 1}, {"id": 1, "set": "probe", "text": "yo", "label": 0},
            {"id": 2, "set": "probe", "text": "z", "label": 1}]
    (tmp_path / "texts.jsonl").write_bytes(b"".join(json.dumps(r).encode() + b"\n" for r in rows))
    assert core.run("tokenize", "fake", str(tmp_path), None, None) == 0
    sets, _ = tensorfile.decode_tokens((tmp_path / "out/tokens.tok").read_bytes())
    assert [len(sets["train"]), len(sets["probe"])] == [2, 3]
    assert sets["train"][0].tokens == tuple(b + 1 for b in b"cdef")          # the last 4 tokens are kept
    assert [e.label for e in sets["probe"]] == [1, 0, 1] and sets["probe"][2].tokens == (ord("z") + 1,)
    (tmp_path / "texts.jsonl").write_bytes(b'{"id": 0}\n')
    assert core.run("tokenize", "fake", str(tmp_path), None, None) == 2


def test_two_runs_are_byte_identical(tmp_path):
    outs = []
    for name in ("one", "two"):
        d = tmp_path / name
        d.mkdir()
        build(d)
        assert core.run("train", "fake", str(d), None, None) == 0
        outs.append((d / "out/delta.hdt").read_bytes())
    assert outs[0] == outs[1]


def test_main_module_runs_the_same_code(tmp_path):
    build(tmp_path)
    import pathlib
    src = str(pathlib.Path(core.__file__).parents[3])
    r = subprocess.run([sys.executable, "-m", "hera.dacp.trainer", "--entry", "train", "--backend", "fake"],
                       cwd=tmp_path, env={"PYTHONPATH": src, "PATH": "/usr/bin"}, capture_output=True)
    assert r.returncode == 0, r.stderr
    assert (tmp_path / "out/receipt.json").exists()


def test_round_steps_must_equal_the_job_steps(tmp_path):
    # M1 fixes H per job (design 7.4): a round spec naming another step count is bad input, never trained on
    job, rs, files = build(tmp_path)
    (tmp_path / "round.json").write_bytes(records.encode(dataclasses.replace(rs, steps_h=STEPS_H - 1)))
    assert core.run("train", "fake", str(tmp_path), None, None) == 2
    assert not (tmp_path / "out").exists()


def test_emit_layout_writes_sorted_validated_layout(tmp_path):
    request = {"layer_from": 2, "layer_to": 10, "targets": ["q_proj"]}
    (tmp_path / "layout-request.json").write_text(json.dumps(request))
    assert core.run("preflight", "fake", str(tmp_path), None, None, emit_layout=True) == 0
    out = tmp_path / "out"
    assert [p.name for p in out.iterdir()] == ["layout.json"]
    layout = json.loads((out / "layout.json").read_text())
    assert layout[:2] == [["l10.q_proj", 4, 2], ["l2.q_proj", 4, 2]] and len(layout) == 9


@pytest.mark.parametrize("raw", [
    b"{}",
    b'{"layer_from":-1,"layer_to":0,"targets":["q_proj"]}',
    b'{"layer_from":0,"layer_to":0,"targets":["q_proj","q_proj"]}',
    b'{"layer_from":0,"layer_to":0,"targets":["v_proj","q_proj"]}',
    b'{"layer_from":0,"layer_to":0,"targets":["q_proj"]}' + b" " * 4096,
])
def test_emit_layout_rejects_bad_request(tmp_path, raw):
    (tmp_path / "layout-request.json").write_bytes(raw)
    assert core.run("preflight", "fake", str(tmp_path), None, None, emit_layout=True) == 2
    assert not (tmp_path / "out").exists()


def test_emit_layout_only_with_preflight_entry(tmp_path):
    assert core.run("train", "fake", str(tmp_path), None, None, emit_layout=True) == 2


@pytest.mark.parametrize("layout", [[["l1.q_proj", 4, 2]], [["l0.q_proj", True, 2]], [["l0.q_proj", 4, 0]]])
def test_backend_layout_with_wrong_names_or_dims_is_backend_error(tmp_path, monkeypatch, layout):
    (tmp_path / "layout-request.json").write_text('{"layer_from":0,"layer_to":0,"targets":["q_proj"]}')
    monkeypatch.setattr(fake_backend.Backend, "layout", lambda *args: layout, raising=False)
    assert core.run("preflight", "fake", str(tmp_path), None, None, emit_layout=True) == 4
    assert not (tmp_path / "out").exists()


def test_preflight_extra_key_still_fails_closed(tmp_path, monkeypatch):
    build(tmp_path)
    preflight = fake_backend.Backend.preflight
    monkeypatch.setattr(fake_backend.Backend, "preflight",
                        lambda *args: dict(preflight(*args), layout=[["l0.q_proj", 4, 2]]))
    assert core.run("preflight", "fake", str(tmp_path), None, None) == 4
