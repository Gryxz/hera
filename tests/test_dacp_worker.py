"""T15 worker training with invented artifacts and the fake backend."""
import dataclasses
import json
import os
import sys

import pytest

from hera import sandbox
from hera.dacp import records, tensorfile
from hera.dhca import protocol as P
from hera.inference import JobSpec, encode_job_spec, train_spec
from hera.worker import server as S
from test_dacp_trainer import build
from test_worker_server import (JOB_A, NONCE, PRINT, WID, call, config, job, make_service, offer,
                                wait_finished, certs)  # noqa: F401

MODEL = "ab" * 32


def service(tmp_path, **kw):
    base = make_service(tmp_path)
    model_root = tmp_path / "models"
    control = tmp_path / "control"
    model_root.mkdir(exist_ok=True)
    (model_root / MODEL).mkdir(exist_ok=True)
    args = dict(worker_id=WID, store=base.store, runtime=base.runtime, slot=base.slot,
                max_wall_s=base.max_wall_s, max_blob_bytes=base.max_blob_bytes, probe=base._probe,
                train_enabled=True, train_backends=("fake",), models_root=str(model_root),
                control_dir=str(control))
    args.update(kw)
    return S.WorkerService(**args)


def spec(svc, tmp_path, *, entry="train", backend="fake", model=MODEL, wall=60, requires=None):
    src = tmp_path / "input-train"
    src.mkdir(exist_ok=True)
    build(src)
    tree = svc.store.put_tree(src)
    s = train_spec(base_model=model, tree=tree, entry=entry, backend=backend, wall_s=wall)
    if requires is not None:
        s = dataclasses.replace(s, requires=requires)
    return svc.store.put(encode_job_spec(s))


def result(svc):
    assert wait_finished(svc).status == "done"
    out, _ = call(svc, P.ResultRequest(job_id=JOB_A, epoch=1, lease_nonce=NONCE))
    return out


def test_command_job_keeps_its_three_output_slots(tmp_path):
    svc = service(tmp_path)
    h = job(svc.store, tmp_path, PRINT)
    assert call(svc, offer(spec=h))[0].status == "accepted"
    out = result(svc)
    assert out.status == "ok" and out.exit_code == 0 and len(out.outputs) == 3
    record = json.loads(svc.store.get(out.outputs[0].hash))
    assert [item.hash for item in out.outputs[1:]] == [record["stdout"], record["stderr"]]


@pytest.mark.parametrize("entry, count, expected", [
    ("train", 5, ("dacp/receipt",)),
    ("preflight", 4, ("dacp/preflight",)),
])
def test_fake_job_lists_all_output_slots(tmp_path, entry, count, expected):
    svc = service(tmp_path)
    h = spec(svc, tmp_path, entry=entry)
    assert call(svc, offer(spec=h))[0].status == "accepted"
    out = result(svc)
    assert out.status == "ok" and out.exit_code == 0 and len(out.outputs) == count
    assert out.outputs[1].hash == out.outputs[2].hash
    assert P.decode(P.encode(out)) == out
    payloads = []
    for item in out.outputs:
        if item.size == 0:
            payloads.append(b"")
            continue
        reply, data = call(svc, P.BlobGetRequest(hash=item.hash, offset=0, length=P.SLICE_BYTES))
        assert reply.status == "ok" and len(data) == item.size
        payloads.append(data)
    if entry == "train":
        tensorfile.decode(payloads[3])
    records.decode(payloads[-1], kind=expected[0])


@pytest.mark.parametrize("change", ["disabled", "backend", "requires", "wall"])
def test_refused_train_constraints(tmp_path, change):
    svc = make_service(tmp_path) if change == "disabled" else service(
        tmp_path, train_backends=("torch",) if change == "backend" else ("fake",))
    h = spec(svc, tmp_path, wall=1801 if change == "wall" else 60,
             requires={"gpu_count": 1} if change == "requires" else None)
    reply, _ = call(svc, offer(spec=h))
    assert (reply.status, reply.reason) == ("refused", "unsupported")


def test_model_materialization_and_worker_argv(tmp_path, monkeypatch):
    svc = service(tmp_path, train_backends=("torch",))
    h = spec(svc, tmp_path, backend="torch", model="cd" * 32)
    assert svc._plan(h) == "unsupported"
    src = tmp_path / "model-source"
    src.mkdir()
    (src / "a").write_bytes(b"a")
    (src / "b").write_bytes(b"b")
    model = svc.store.put_tree(src)
    h = spec(svc, tmp_path, backend="torch", model=model)
    calls = []
    original = svc.store.materialize
    def counted(*args, **kwargs):
        calls.append(args)
        return original(*args, **kwargs)
    monkeypatch.setattr(svc.store, "materialize", counted)
    plan = svc._plan(h)
    assert not isinstance(plan, str)
    assert svc._plan(h) == plan and len(calls) == 1
    argv, _, _, limits, read_only, gpu = plan
    assert argv[1:6] == ["-m", "hera.dacp.trainer", "--entry", "train", "--backend"]
    assert argv[6] == "torch" and argv[-2:] == ["--control-dir", str(tmp_path / "control")]
    assert limits.memory_mb is None and str(tmp_path / "models" / model) in read_only
    assert gpu is None


def test_model_plan_ignores_stale_staging_directory(tmp_path):
    svc = service(tmp_path, train_backends=("torch",))
    source = tmp_path / "model-source"
    source.mkdir()
    (source / "weights").write_bytes(b"invented model bytes")
    model = svc.store.put_tree(source)
    models = tmp_path / "models"
    (models / f"{model}.tmp").mkdir()
    (models / f"{model}.tmp" / "partial").write_bytes(b"old incomplete copy")
    h = spec(svc, tmp_path, backend="torch", model=model)
    plan = svc._plan(h)
    assert not isinstance(plan, str)
    assert plan[0] == [sys.executable, "-m", "hera.dacp.trainer", "--entry", "train", "--backend", "torch",
                       "--model-dir", str(models / model), "--control-dir", str(tmp_path / "control")]
    assert (models / model / "weights").read_bytes() == b"invented model bytes"
    assert set(path.name for path in models.iterdir()) == {MODEL, model, f"{model}.tmp"}


def test_control_directory_and_flags_have_owner_only_permissions(tmp_path):
    prior = os.umask(0o022)
    try:
        svc = service(tmp_path)
        svc.set_control("yield")
    finally:
        os.umask(prior)
    assert (tmp_path / "control").stat().st_mode & 0o777 == 0o700
    flag = tmp_path / "control" / "yield"
    assert flag.stat().st_mode & 0o777 == 0o600
    svc.set_control("yield")
    assert service(tmp_path).control_dir == svc.control_dir and not flag.exists()


def test_config_normalizes_backend_list_and_refuses_non_boolean(tmp_path, certs):
    valid = dict(train_enabled=True, train_backends=["fake"], models_root="models", control_dir="control")
    assert config(tmp_path, certs, **valid).train_backends == ("fake",)
    with pytest.raises(ValueError, match="boolean"):
        config(tmp_path, certs, **(valid | {"train_enabled": 1}))


def test_ineligible_and_control_flags(tmp_path):
    svc = service(tmp_path, eligible=lambda: False)
    h = spec(svc, tmp_path)
    assert call(svc, offer(spec=h))[0].status == "busy"
    control = tmp_path / "control"
    svc.set_control("yield")
    assert (control / "yield").exists() and not (control / "throttle").exists()
    svc.set_control("throttle")
    assert (control / "throttle").exists() and not (control / "yield").exists()
    svc.set_control("")
    assert not (control / "yield").exists() and not (control / "throttle").exists()


def test_config_validation(tmp_path, certs):
    valid = dict(train_enabled=True, train_backends=["fake"], models_root="models", control_dir="control")
    assert config(tmp_path, certs, **valid).train_enabled
    for change in (dict(mode="mirror"), dict(mode="serve"), dict(train_backends=[]),
                   dict(models_root=""), dict(control_dir=""), dict(train_gpu="metal"),
                   dict(train_backends=["invalid"])):
        with pytest.raises(ValueError):
            config(tmp_path, certs, **(valid | change))
    for change in (dict(train_backends=["fake"]), dict(models_root="models"),
                   dict(control_dir="control"), dict(train_gpu="wsl-cuda")):
        with pytest.raises(ValueError):
            config(tmp_path, certs, **change)


def test_trainer_cannot_import_from_the_job_workspace(tmp_path, monkeypatch):
    svc = service(tmp_path)
    seen = []
    run = sandbox.run

    def capture(*args, **kwargs):
        seen.append(kwargs.get("env"))
        return run(*args, **kwargs)

    monkeypatch.setattr(sandbox, "run", capture)
    h = spec(svc, tmp_path, entry="preflight")
    assert call(svc, offer(spec=h))[0].status == "accepted"
    assert result(svc).exit_code == 0
    assert seen == [{"PYTHONSAFEPATH": "1"}]
