"""Trainer entry points (design 3.1): the program a worker (or the coordinator's own sandbox) runs.

Exit codes: 0 ok, 2 bad input, 3 backend unavailable, 4 backend error. `run` never raises. It reads only inside
`cwd`, `model_dir` and `control_dir` and opens no connection. Third-party code lives only in the backends, which
are imported lazily.
"""
from __future__ import annotations

import hashlib
import importlib
import json
import os
import time
from typing import Callable

from hera.dacp import aggregate, records, tensorfile

BACKENDS = {"fake": "hera.dacp.trainer.fake_backend", "mlx": "hera.dacp.trainer.mlx_backend",
            "torch": "hera.dacp.trainer.torch_backend"}
ENTRIES = ("train", "eval", "preflight", "tokenize")
TRAINER_VERSION = "1"
MAX_TEXT_LINES = 2_000_000
MAX_TEXT_LINE_BYTES = 65_536

OK, BAD_INPUT, UNAVAILABLE, BACKEND_ERROR = 0, 2, 3, 4


class _BadInput(Exception):
    pass


class _Unavailable(Exception):
    pass


def load_backend(name: str):
    mod = BACKENDS.get(name)
    if mod is None:
        raise _BadInput("unknown backend")
    try:
        return importlib.import_module(mod).Backend()
    except ImportError:
        raise _Unavailable(name) from None


def control_reader(control_dir) -> Callable[[], str]:
    if control_dir is None:
        return lambda: ""

    def read() -> str:
        if os.path.exists(os.path.join(control_dir, "yield")):
            return "yield"
        if os.path.exists(os.path.join(control_dir, "throttle")):
            return "throttle"
        return ""
    return read


def layout_for(job, state_layout):
    """Check the state's layout against the manifest (the widths are not in the manifest, so the layout always
    comes from `state.hdt`) and return it."""
    layout = tuple((n, tuple(s)) for n, s in state_layout)
    total = 0
    for name, shape in layout:
        if not name.endswith(".b"):
            raise _BadInput("state tensor name does not end in .b")
        n = 1
        for d in shape:
            n *= d
        total += n
    if len(layout) != job.n_tensors or total != job.n_params:
        raise _BadInput("state layout differs from the job manifest")
    return layout


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read(cwd: str, rel: str, *, limit: int = tensorfile.MAX_BYTES) -> bytes:
    path = os.path.join(cwd, rel)
    try:
        if os.path.islink(path) or not os.path.isfile(path):
            raise _BadInput(f"missing or unusable input {rel}")
        if os.path.getsize(path) > limit:
            raise _BadInput(f"input {rel} is too large")
        with open(path, "rb") as f:
            data = f.read(limit + 1)
        if len(data) > limit:
            raise _BadInput(f"input {rel} is too large")
        return data
    except OSError:
        raise _BadInput(f"cannot read {rel}") from None


def _write(cwd: str, rel: str, data: bytes) -> None:
    path = os.path.join(cwd, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)


def _decode(data: bytes, kind: str):
    try:
        return records.decode(data, kind=kind)
    except records.RecordError as e:
        raise _BadInput(str(e)) from None


def _tensors(data: bytes):
    try:
        return tensorfile.decode(data)[0]
    except tensorfile.TensorFileError as e:
        raise _BadInput(str(e)) from None


def _tokens(data: bytes):
    try:
        return tensorfile.decode_tokens(data)[0]
    except tensorfile.TensorFileError as e:
        raise _BadInput(str(e)) from None


def _entry_train(backend, cwd, model_dir, control):
    job_b, round_b = _read(cwd, "job.json"), _read(cwd, "round.json")
    state_b, a_b, shard_b = _read(cwd, "state.hdt"), _read(cwd, "a.hdt"), _read(cwd, "shard.tok")
    job, rs = _decode(job_b, "dacp/job"), _decode(round_b, "dacp/round")
    if rs.job != _sha(job_b) or rs.state != _sha(state_b) or job.a_file != _sha(a_b):
        raise _BadInput("a hash in round.json or job.json does not match its file")
    if rs.steps_h != job.steps_h:                   # M1 fixes H per job (design 7.4)
        raise _BadInput("round.json names another step count than job.json")
    shard = _tokens(shard_b)
    examples = shard.get("train", ())
    if len(examples) != rs.shard_examples:
        raise _BadInput("shard size differs from round.json")
    try:
        layout_for(job, tensorfile.layout(state_b))
    except tensorfile.TensorFileError as e:
        raise _BadInput(str(e)) from None
    b_before, a = _tensors(state_b), _tensors(a_b)
    t0 = time.monotonic()
    result = _backend_call(lambda: backend.train(model_dir, job, a, b_before, examples, control))
    try:
        delta = tensorfile.encode(aggregate.sub(result["b"], b_before))
        receipt = records.encode(records.TrainReceipt(
            job=_sha(job_b), round_spec=_sha(round_b), state=rs.state, delta=_sha(delta), round=rs.round,
            slot=rs.slot, steps_done=result["steps_done"], examples=result["examples"], tok_count=result["tok_count"],
            loss_first_e6=result["loss_first_e6"], loss_last_e6=result["loss_last_e6"],
            wall_ms=int((time.monotonic() - t0) * 1000), peak_mem_mb=result["peak_mem_mb"],
            backend=backend.name, compute_dtype=result["compute_dtype"], trainer_version=TRAINER_VERSION,
            yielded=result["yielded"]))
    except Exception:
        raise _BackendError() from None
    _write(cwd, "out/delta.hdt", delta)
    _write(cwd, "out/receipt.json", receipt)


class _BackendError(Exception):
    pass


def _backend_call(fn):
    try:
        return fn()
    except _BadInput:
        raise
    except ImportError:
        raise _Unavailable() from None
    except Exception:
        raise _BackendError() from None


def _entry_eval(backend, cwd, model_dir):
    job_b, req_b = _read(cwd, "job.json"), _read(cwd, "eval.json")
    a_b, sets_b = _read(cwd, "a.hdt"), _read(cwd, "sets.tok")
    job, req = _decode(job_b, "dacp/job"), _decode(req_b, "dacp/eval")
    if req.job != _sha(job_b) or job.a_file != _sha(a_b):
        raise _BadInput("a hash in eval.json or job.json does not match its file")
    all_sets = _tokens(sets_b)
    sets = {name: all_sets.get(name, ()) for name in req.sets}
    a = _tensors(a_b)
    candidates = [_tensors(_read(cwd, f"cand/{i}.hdt")) for i in range(req.n_candidates)]
    scores = _backend_call(lambda: backend.evaluate(model_dir, job, a, candidates, sets))
    try:
        report = records.EvalReport(
            job=_sha(job_b), request=_sha(req_b), backend=backend.name,
            scores=tuple(records.CandidateScore(**{**s, "heldout_pass": tuple(s["heldout_pass"])})
                         for s in scores))
        if len(report.scores) != req.n_candidates:
            raise ValueError("wrong number of scores")
        data = records.encode(report)
    except Exception:
        raise _BackendError() from None
    _write(cwd, "out/eval-report.json", data)


def _entry_emit_layout(backend, cwd, model_dir):
    try:
        raw = _read(cwd, "layout-request.json", limit=4096)
        if len(raw) > 4096:
            raise _BadInput("layout request is too large")
        request = json.loads(raw)
        if type(request) is not dict or set(request) != {"layer_from", "layer_to", "targets"}:
            raise _BadInput("invalid layout request")
        if type(request["targets"]) is not list:
            raise _BadInput("invalid layout targets")
        records.layout_names(**request)
    except (ValueError, RecursionError) as error:
        raise _BadInput("invalid layout request") from error
    result = _backend_call(lambda: backend.layout(model_dir, **request))
    layout = records.validate_layout(result, **request)
    data = json.dumps(layout, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    if len(data) > records.LAYOUT_MAX_BYTES:
        raise _BackendError()
    _write(cwd, "out/layout.json", data)


def _entry_preflight(backend, cwd, model_dir):
    job = _decode(_read(cwd, "job.json"), "dacp/job")
    info = _backend_call(lambda: backend.preflight(model_dir, job))
    try:
        data = records.encode(records.PreflightReport(base_model=job.base_model, backend=backend.name, **info))
    except Exception:
        raise _BackendError() from None
    _write(cwd, "out/preflight.json", data)


def _text_rows(raw: bytes, *, dataset_build: bool):
    lines = raw.split(b"\n")
    if lines and lines[-1] == b"":
        lines.pop()
    if len(lines) > MAX_TEXT_LINES:
        raise _BadInput("too many lines")
    rows = []
    allowed_sets = (*tensorfile.SETS, "labels") if dataset_build else tensorfile.SETS
    for line in lines:
        if len(line) > MAX_TEXT_LINE_BYTES:
            raise _BadInput("a line is too long")
        try:
            obj = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            raise _BadInput("a line is not JSON") from None
        if (type(obj) is not dict or set(obj) != {"id", "set", "text", "label"} or type(obj["id"]) is not int
                or type(obj["label"]) is not int or type(obj["text"]) is not str or not obj["text"]
                or obj["set"] not in allowed_sets):
            raise _BadInput("a line has the wrong shape")
        rows.append(obj)
    return rows


def _entry_tokenize(backend, cwd, model_dir, *, dataset_build: bool):
    seq_cap = 0 if dataset_build else _decode(_read(cwd, "job.json"), "dacp/job").seq_cap
    rows = _text_rows(_read(cwd, "texts.jsonl"), dataset_build=dataset_build)
    ids = _backend_call(lambda: backend.tokenize(model_dir, [r["text"] for r in rows]))
    if len(ids) != len(rows):
        raise _BackendError()
    sets: dict[str, list] = {}
    label_ids = []
    for r, toks in zip(rows, ids):
        tokens = tuple(toks)
        if r["set"] == "labels":
            if r["id"] != len(label_ids) or not tokens or type(tokens[0]) is not int or not 0 <= tokens[0] < 2**32:
                raise _BadInput("invalid label token")
            label_ids.append(tokens[0])
        else:
            sets.setdefault(r["set"], []).append(
                tensorfile.Example(r["id"], r["label"], tokens[-seq_cap:] if seq_cap else tokens))
    try:
        data = tensorfile.encode_tokens(sets)
    except tensorfile.TensorFileError as e:
        raise _BadInput(str(e)) from None
    _write(cwd, "out/tokens.tok", data)
    if dataset_build:
        _write(cwd, "out/label-tokens.json", json.dumps(label_ids).encode("ascii"))


def run(entry: str, backend_name: str, cwd: str, model_dir, control_dir, *, dataset_build: bool = False,
        emit_layout: bool = False) -> int:
    try:
        if (entry not in ENTRIES or (dataset_build and entry != "tokenize")
                or (emit_layout and entry != "preflight")):
            return BAD_INPUT
        backend = load_backend(backend_name)
        if emit_layout:
            _entry_emit_layout(backend, cwd, model_dir)
        elif entry == "train":
            _entry_train(backend, cwd, model_dir, control_reader(control_dir))
        elif entry == "eval":
            _entry_eval(backend, cwd, model_dir)
        elif entry == "preflight":
            _entry_preflight(backend, cwd, model_dir)
        else:
            _entry_tokenize(backend, cwd, model_dir, dataset_build=dataset_build)
        return OK
    except _BadInput:
        return BAD_INPUT
    except _Unavailable:
        return UNAVAILABLE
    except Exception:                       # _BackendError and anything unforeseen
        return BACKEND_ERROR
