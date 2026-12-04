"""T20 local training and evaluation with invented artifacts."""
import ast
import dataclasses
import os
from pathlib import Path

import pytest

from hera import sandbox
from hera.artifacts import index
from hera.artifacts.store import LocalArtifactStore
from hera.dacp import labels, records, tensorfile
from hera.privacy.gateway import Gateway
from hera.privacy.grants import GrantStore
from hera.privacy.labels import LabelStore
from hera.privacy.scanners import BLOCKING, default_scanners
from test_dacp_trainer import a_tensors, examples, zero_state
from test_dacp_worker import service, spec, result
from test_worker_server import call, offer


def local_cfg():
    from hera.dacp import localrun

    return localrun.LocalConfig("fake", None, None, allow_unsandboxed=sandbox.detect_mechanism() == "none")


@pytest.fixture
def world(conn, tmp_path):
    store = LocalArtifactStore(tmp_path / "objects")
    gateway = Gateway(conn, LabelStore(conn), GrantStore(conn), {}, scanners=default_scanners(), blocking=BLOCKING)
    a = labels.put_tensors(conn, store, gateway, a_tensors(), kind="config", parents=[])
    state = labels.put_tensors(conn, store, gateway, zero_state(), kind="checkpoint", parents=[])
    sets = labels.record_public(conn, store, tensorfile.encode_tokens({
        "probe": examples(2), "canary": examples(2), "regress": examples(2), "heldout": examples(2)
    }), kind="dataset", parents=[])
    job = dataclasses.replace(records.example_job(), n_tensors=2, n_params=12, a_file=a, eval_sets=sets)
    job_hash, job = labels.put_record(conn, store, gateway, job, kind="config", parents=[])
    return conn, store, gateway, job_hash, job, state


def test_evaluate_returns_scores_for_each_candidate(world, tmp_path):
    from hera.dacp import localrun
    conn, store, gateway, job_hash, job, state = world
    cfg = local_cfg()
    h, report = localrun.evaluate(conn, store, gateway, job_hash, job, [state, state], ["probe"],
                                  cfg, work_root=tmp_path)
    assert report.job == job_hash and len(report.scores) == 2
    assert records.decode(store.get(h), kind="dacp/eval-report") == report
    assert index.label_of(conn, h).value == "public"


def test_report_for_another_job_is_refused(world, tmp_path, monkeypatch):
    from hera.dacp import localrun
    conn, store, gateway, job_hash, job, state = world
    cfg = local_cfg()
    monkeypatch.setattr(localrun, "run_entry", lambda *a, **kw: {
        "exit": 0, "timed_out": False, "files": {"out/eval-report.json": records.encode(
            records.EvalReport(job="a" * 64, request="b" * 64, backend="fake", scores=()))}})
    with pytest.raises(localrun.LocalRunError):
        localrun.evaluate(conn, store, gateway, job_hash, job, [state], ["probe"], cfg, work_root=tmp_path)


def test_nonzero_exit_raises_local_run_error(world, tmp_path, monkeypatch):
    from hera.dacp import localrun
    conn, store, gateway, job_hash, job, state = world
    cfg = local_cfg()
    monkeypatch.setattr(localrun, "run_entry", lambda *a, **kw: {"exit": 2, "timed_out": False, "files": {}})
    with pytest.raises(localrun.LocalRunError):
        localrun.evaluate(conn, store, gateway, job_hash, job, [state], ["probe"], cfg, work_root=tmp_path)


def test_recompute_slot_matches_fake_trainer(tmp_path):
    from hera.dacp import localrun
    svc = service(tmp_path)
    spec_hash = spec(svc, tmp_path)
    from hera.inference import parse_job_spec
    tree = parse_job_spec(svc.store.get(spec_hash)).inputs[0]
    assert call(svc, offer(spec=spec_hash))[0].status == "accepted"
    reply = result(svc)
    expected = svc.store.get(reply.outputs[3].hash)
    cfg = local_cfg()
    assert localrun.recompute_slot(None, svc.store, None, tree, cfg, work_root=tmp_path) == expected


def test_workdir_is_removed_after_chmod(world, tmp_path, monkeypatch):
    from hera.dacp import localrun
    _, store, _, _, _, _ = world
    src = tmp_path / "input"
    src.mkdir()
    tree = store.put_tree(src)
    work = tmp_path / "work"
    work.mkdir()
    def run(*args, cwd, **kwargs):
        os.chmod(cwd, 0)
        raise RuntimeError("interrupted")
    monkeypatch.setattr(sandbox, "run", run)
    with pytest.raises(RuntimeError):
        localrun.run_entry(store, "train", tree, localrun.LocalConfig("fake", None, None),
                           work_root=work)
    assert list(work.iterdir()) == []


def test_localrun_does_not_import_worker():
    from hera.dacp import localrun
    tree = ast.parse(open(localrun.__file__, encoding="utf8").read())
    assert all(not (isinstance(n, ast.ImportFrom) and n.module and "worker" in n.module)
               for n in ast.walk(tree))


@pytest.mark.parametrize("problem", ["symlink", "too_many", "oversized"])
def test_output_collection_rejects_unsafe_files(world, tmp_path, monkeypatch, problem):
    from hera.dacp import localrun
    _, store, _, _, _, _ = world
    src = tmp_path / "input"
    src.mkdir()
    tree = store.put_tree(src)
    def run(*args, cwd, **kwargs):
        out = os.path.join(cwd, "out")
        os.mkdir(out)
        if problem == "symlink":
            os.symlink(str(tmp_path / "outside"), os.path.join(out, "link"))
        elif problem == "too_many":
            for n in range(17):
                open(os.path.join(out, str(n)), "wb").close()
        else:
            with open(os.path.join(out, "large"), "wb") as f:
                f.truncate(64 * 1024 * 1024 + 1)
        return type("Result", (), {"returncode": 0, "timed_out": False})()
    monkeypatch.setattr(sandbox, "run", run)
    with pytest.raises(localrun.LocalRunError):
        localrun.run_entry(store, "train", tree, localrun.LocalConfig("fake", None, None), work_root=tmp_path)


def test_trainer_uses_safe_python_path(world, tmp_path, monkeypatch):
    from hera.dacp import localrun
    _, store, _, _, _, _ = world
    src = tmp_path / "input"
    src.mkdir()
    tree = store.put_tree(src)
    seen = []
    def run(*args, **kwargs):
        seen.append(kwargs["env"])
        return type("Result", (), {"returncode": 0, "timed_out": False})()
    monkeypatch.setattr(sandbox, "run", run)
    localrun.run_entry(store, "train", tree, localrun.LocalConfig("fake", None, None), work_root=tmp_path)
    assert seen == [{"PYTHONSAFEPATH": "1"}]


@pytest.mark.parametrize("options", [{"backend": "unknown"}, {"wall_s": 0}, {"wall_s": 86401},
                                     {"wall_s": True}, {"allow_unsandboxed": 1}])
def test_local_config_rejects_invalid_values(options):
    from hera.dacp import localrun

    with pytest.raises(ValueError):
        localrun.LocalConfig(**(dict(backend="fake", gpu=None, model_dir=None) | options))


@pytest.mark.parametrize("indexed", [True, False])
def test_evaluation_rejects_a_different_manifest(world, tmp_path, indexed):
    from hera.dacp import localrun

    conn, store, gateway, job_hash, job, state = world
    wrong = dataclasses.replace(job, steps_h=job.steps_h + 1)
    cfg = localrun.LocalConfig("fake", None, None, True)
    with pytest.raises(localrun.LocalRunError, match="manifest"):
        if indexed:
            localrun.evaluate(conn, store, gateway, job_hash, wrong, [state], ["probe"], cfg, work_root=tmp_path)
        else:
            localrun.measure_unindexed(store, gateway, job_hash, wrong, [state], ["probe"], cfg, work_root=tmp_path)


@pytest.mark.parametrize("field", ["a_file", "eval_sets"])
def test_evaluation_checks_referenced_input_labels(world, tmp_path, field):
    from hera.dacp import localrun

    conn, store, gateway, job_hash, job, state = world
    index.record(conn, store, getattr(job, field), kind="config", label="personal", origin="local:test")
    with pytest.raises(labels.LabelRefused):
        localrun.evaluate(conn, store, gateway, job_hash, job, [state], ["probe"],
                          localrun.LocalConfig("fake", None, None, True), work_root=tmp_path)


def test_output_collection_requires_single_link(tmp_path):
    from hera.dacp import localrun

    out = tmp_path / "out"
    out.mkdir()
    (out / "a").write_bytes(b"fixture")
    (out / "b").hardlink_to(out / "a")
    with pytest.raises(localrun.LocalRunError):
        localrun._outputs(tmp_path)


def test_tokenization_keeps_canonical_model_dir_and_checks_entry(world, tmp_path, monkeypatch):
    from hera.dacp import localrun

    _, store, _, _, _, _ = world
    source = tmp_path / "input"
    source.mkdir()
    tree = store.put_tree(source)
    model = tmp_path / "model"
    model.mkdir()
    cfg = localrun.LocalConfig("torch", None, str(source / ".." / "model"))
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs["read_only"]))
        return type("Result", (), {"returncode": 0, "timed_out": False})()

    monkeypatch.setattr(sandbox, "run", run)
    with pytest.raises(ValueError, match="entry"):
        localrun.run_entry(store, "other", tree, cfg, work_root=tmp_path)
    localrun.run_entry(store, "tokenize", tree, cfg, work_root=tmp_path)
    assert len(calls) == 1
    assert calls[0][0][-2:] == ["--model-dir", str(model)] and str(model) in calls[0][1]


def test_layout_output_limit_is_applied_in_the_runner(world, tmp_path, monkeypatch):
    from hera.dacp import localrun

    _, store, _, _, _, _ = world
    source = tmp_path / "input"
    source.mkdir()
    tree = store.put_tree(source)

    def run(*args, cwd, **kwargs):
        out = Path(cwd, "out")
        out.mkdir()
        (out / "layout.json").write_bytes(b" " * 65_537)
        return type("Result", (), {"returncode": 0, "timed_out": False})()

    monkeypatch.setattr(sandbox, "run", run)
    cfg = localrun.LocalConfig("fake", None, None)
    with pytest.raises(localrun.LocalRunError, match="oversized"):
        localrun.run_entry(store, "preflight", tree, cfg, work_root=tmp_path, emit_layout=True)
