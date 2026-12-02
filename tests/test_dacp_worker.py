"""T15 worker integration with the fake DACP trainer."""
import dataclasses
import sys

import pytest

from hera import sandbox
from hera.dacp import records, tensorfile
from hera.dhca import protocol as P
from hera.inference import encode_job_spec, train_spec
from hera.worker.server import WorkerConfig, WorkerService
from test_dacp_trainer import build
from test_worker_server import JOB_A, NONCE, SLICE, WID, call, make_service, offer, wait_finished


def worker(tmp_path, **overrides):
    base = make_service(tmp_path)
    settings = dict(train_enabled=True, train_backends=("fake", "torch"),
                    models_root=str(tmp_path / "models"), control_dir=str(tmp_path / "control"))
    settings.update(overrides)
    return WorkerService(worker_id=WID, store=base.store, runtime=base.runtime, slot=base.slot,
                         max_wall_s=60, max_blob_bytes=base.max_blob_bytes, probe=base._probe, **settings)


def offer_training(svc, tmp_path, *, entry="train", backend="fake", model=None, wall=30, requires=None):
    inputs = tmp_path / "inputs"
    inputs.mkdir(exist_ok=True)
    build(inputs, steps_h=2, min_steps=1)
    spec = train_spec(base_model=model or "a" * 64, tree=svc.store.put_tree(inputs),
                      entry=entry, backend=backend, wall_s=wall)
    if requires:
        spec = dataclasses.replace(spec, requires=requires)
    return offer(spec=svc.store.put(encode_job_spec(spec)))


@pytest.mark.parametrize(("entry", "extra"), [("train", 2), ("preflight", 1)])
def test_fake_job_reports_positional_outputs(tmp_path, entry, extra):
    svc = worker(tmp_path)
    assert call(svc, offer_training(svc, tmp_path, entry=entry))[0].status == "accepted"
    assert wait_finished(svc).status == "done"
    result, _ = call(svc, P.ResultRequest(job_id=JOB_A, epoch=1, lease_nonce=NONCE))
    assert result.status == "ok" and result.exit_code == 0
    assert len(result.outputs) == 3 + extra
    assert result.outputs[1].hash == result.outputs[2].hash
    assert result.outputs[1].size == result.outputs[2].size == 0
    downloaded = []
    for item in result.outputs[3:]:
        reply, data = call(svc, P.BlobGetRequest(hash=item.hash, offset=0, length=SLICE))
        assert reply.status == "ok" and len(data) == item.size
        downloaded.append(data)
    if entry == "train":
        assert tensorfile.decode(downloaded[0])[0]
        assert records.decode(downloaded[1], kind="dacp/receipt").steps_done == 2
    else:
        assert records.decode(downloaded[0], kind="dacp/preflight").device_ok


@pytest.mark.parametrize("settings", [{"backend": "mlx"}, {"wall": 61}, {"requires": {"accel": "cuda"}}])
def test_disabled_training_options_are_refused(tmp_path, settings):
    svc = worker(tmp_path)
    reply, _ = call(svc, offer_training(svc, tmp_path, **settings))
    assert (reply.status, reply.reason) == ("refused", "unsupported")


def test_unconfigured_worker_refuses_training(tmp_path):
    svc = make_service(tmp_path)
    reply, _ = call(svc, offer_training(svc, tmp_path))
    assert (reply.status, reply.reason) == ("refused", "unsupported")


def test_ineligible_worker_declines_train_entry(tmp_path):
    svc = worker(tmp_path, eligible=lambda: False)
    assert call(svc, offer_training(svc, tmp_path))[0].status == "busy"
    assert call(svc, offer_training(svc, tmp_path, entry="preflight"))[0].status == "accepted"
    assert wait_finished(svc).status == "done"


def test_worker_builds_local_trainer_argv_and_materializes_model_once(tmp_path, monkeypatch):
    svc = worker(tmp_path)
    assert svc._plan(offer_training(svc, tmp_path, backend="torch").job_spec_hash) == "unsupported"
    source = tmp_path / "weights"
    source.mkdir()
    (source / "shape").write_text("model shape", encoding="utf-8")
    (source / "weights").write_bytes(b"invented weights")
    model = svc.store.put_tree(source)
    request = offer_training(svc, tmp_path, backend="torch", model=model)
    argv, _, _, limits, read_only, gpu = svc._plan(request.job_spec_hash)
    model_dir = tmp_path / "models" / model
    assert argv == [sys.executable, "-I", "-m", "hera.dacp.trainer", "--entry", "train", "--backend", "torch",
                    "--model-dir", str(model_dir), "--control-dir", str(tmp_path / "control")]
    assert str(model_dir) in read_only and gpu is None
    assert isinstance(limits, sandbox.Limits) and limits.wall_s == 30 and limits.max_procs == 512
    assert (model_dir / "weights").read_bytes() == b"invented weights"
    monkeypatch.setattr(svc.store, "materialize", lambda *_: pytest.fail("already installed"))
    assert svc._plan(request.job_spec_hash)[0] == argv


def test_worker_control_flags_are_exclusive_and_reset(tmp_path):
    control = tmp_path / "control"
    control.mkdir()
    (control / "yield").touch()
    svc = worker(tmp_path)
    assert list(control.iterdir()) == []
    for state in ("yield", "throttle", ""):
        svc.set_control(state)
        assert {item.name for item in control.iterdir()} == ({state} if state else set())


@pytest.mark.parametrize("settings", [
    {"train_enabled": 1}, {"train_enabled": True}, {"train_backends": ["fake"]},
    {"train_enabled": True, "train_backends": ["other"], "models_root": "models", "control_dir": "control"},
    {"mode": "mirror", "train_enabled": True, "train_backends": ["fake"], "models_root": "m", "control_dir": "c"},
    {"mode": "serve", "train_enabled": True, "train_backends": ["fake"], "models_root": "m", "control_dir": "c"},
    {"train_enabled": True, "train_backends": ["fake"], "train_gpu": "metal", "models_root": "m", "control_dir": "c"},
])
def test_invalid_training_config_is_refused(settings):
    with pytest.raises(ValueError):
        WorkerConfig(WID, "127.0.0.1", 0, "cert", "key", "ca", "a" * 64, "store", "work", **settings)


def test_training_config_accepts_json_list():
    cfg = WorkerConfig(WID, "127.0.0.1", 0, "cert", "key", "ca", "a" * 64, "store", "work",
                       train_enabled=True, train_backends=["fake"], models_root="models", control_dir="control")
    assert cfg.train_backends == ("fake",)
