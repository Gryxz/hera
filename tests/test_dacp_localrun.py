import dataclasses
import os

import pytest

from hera import sandbox
from hera.dacp import coordinator, labels, localrun, records
from hera.dhca import protocol as P
from test_dacp_job_create import job_args  # noqa: F401 (fixture)
from test_dacp_labels import env  # noqa: F401 (fixture)
from test_dacp_trainer import build
from test_dacp_worker import offer_training, worker
from test_worker_server import JOB_A, NONCE, call, wait_finished


def local_cfg():
    return localrun.LocalConfig("fake", None, None, allow_unsandboxed=sandbox.detect_mechanism() == "none")


def test_local_eval_returns_a_scanned_request_and_scores(env, job_args, tmp_path):  # noqa: F811
    conn, store, _ = env
    job_hash = coordinator.create_job(*env, **job_args)
    manifest = records.decode(store.get(job_hash), kind="dacp/job")
    digest, report = localrun.evaluate(*env, job_hash, manifest, [manifest.genesis_state] * 2,
                                       ["probe", "heldout"], local_cfg(), work_root=tmp_path / "work")
    assert records.decode(store.get(digest), kind="dacp/eval-report") == report
    assert report.job == job_hash and len(report.scores) == 2
    assert all(score.probe_n == 2 and score.heldout_n == 2 for score in report.scores)
    labels.require_public(conn, [digest, report.request])
    assert list((tmp_path / "work").iterdir()) == []


def test_evaluate_refuses_a_report_for_a_different_job(env, job_args, tmp_path, monkeypatch):  # noqa: F811
    _, store, _ = env
    job_hash = coordinator.create_job(*env, **job_args)
    manifest = records.decode(store.get(job_hash), kind="dacp/job")
    run = localrun.run_entry

    def different_job(*args, **kwargs):
        result = run(*args, **kwargs)
        path = "out/eval-report.json"
        report = records.decode(result["files"][path], kind="dacp/eval-report")
        result["files"][path] = records.encode(dataclasses.replace(report, job="a" * 64))
        return result

    monkeypatch.setattr(localrun, "run_entry", different_job)
    with pytest.raises(localrun.LocalRunError, match="job"):
        localrun.evaluate(*env, job_hash, manifest, [manifest.genesis_state], ["probe"], local_cfg(),
                          work_root=tmp_path / "work")


def test_recompute_refuses_nonzero_and_removes_workdir(env, tmp_path):  # noqa: F811
    _, store, _ = env
    empty = tmp_path / "input"
    empty.mkdir()
    with pytest.raises(localrun.LocalRunError, match="exit"):
        localrun.recompute_slot(*env, store.put_tree(empty), local_cfg(), work_root=tmp_path / "work")
    assert list((tmp_path / "work").iterdir()) == []


def test_run_entry_removes_read_protected_workdir(env, tmp_path, monkeypatch):  # noqa: F811
    _, store, _ = env
    empty = tmp_path / "input"
    empty.mkdir()

    def refuse(*args, cwd, **kwargs):
        os.mkdir(os.path.join(cwd, "locked"), 0)
        return sandbox.RunResult(2, b"", b"", False, False, 0.0, "none")

    monkeypatch.setattr(sandbox, "run", refuse)
    result = localrun.run_entry(store, "train", store.put_tree(empty), local_cfg(), work_root=tmp_path / "work")
    assert result == {"exit": 2, "timed_out": False, "files": {}}
    assert list((tmp_path / "work").iterdir()) == []


def test_local_recomputation_matches_worker_delta(tmp_path):
    svc = worker(tmp_path)
    request = offer_training(svc, tmp_path)
    assert call(svc, request)[0].status == "accepted"
    assert wait_finished(svc).status == "done"
    result, _ = call(svc, P.ResultRequest(job_id=JOB_A, epoch=1, lease_nonce=NONCE))
    inputs = tmp_path / "inputs"
    build(inputs, steps_h=2, min_steps=1)
    delta = localrun.recompute_slot(None, svc.store, None, svc.store.put_tree(inputs), local_cfg(),
                                    work_root=tmp_path / "work")
    assert delta == svc.store.get(result.outputs[3].hash)


def test_local_config_checks_gpu_modes():
    with pytest.raises(ValueError):
        localrun.LocalConfig("fake", "unrecognised-gpu", None)
