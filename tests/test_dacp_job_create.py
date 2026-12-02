"""T21: create a DACP job with a scanned manifest and a pinned genesis checkpoint."""
import dataclasses
import json

import pytest

from hera.artifacts import index
from hera.dacp import checkpoints, coordinator, labels, records, seeds, tensorfile
from hera.dacp import store as dstore
from hera.experiments import store as experiments
from hera.privacy.labels import LabelStore
from hera.types import RepoClass
from test_dacp_checkpoints import A_LAYOUT, B_LAYOUT, SEED
from test_dacp_labels import env  # noqa: F401 (fixture)


JOB_ID = "123e4567-e89b-42d3-a456-426614174000"
AT = 2_000_000_000.0
EVAL_SETS = ("probe", "canary", "regress", "heldout")


def put(env, data, *, kind="dataset", label=RepoClass.PUBLIC):
    conn, objects, _ = env
    digest = objects.put(data)
    index.record(conn, objects, digest, kind=kind, label=label, origin="local:cli")
    return digest


@pytest.fixture
def job_args(env):  # noqa: F811
    conn, _, _ = env
    for worker in ("worker-a", "mirror-a"):
        conn.execute("INSERT INTO workers VALUES (?, ?, 'https://worker.invalid', ?, '[\"public\"]', 1, "
                     "'human:test', 1)", (worker, worker, "a" * 64))
    examples = [tensorfile.Example(i, 1, (7, 8)) for i in range(2)]
    params = dataclasses.asdict(records.example_job(rank=2, batch=2, steps_h=1, min_steps=1, created_ms=1234,
                                                    label_ids=tuple(range(10001, 10015))))
    for field in ("job_id", "coordinator_id", "seed", "base_model", "train_set", "eval_sets", "heldout_list",
                  "a_file", "genesis_state", "n_tensors", "n_params", "salt"):
        del params[field]
    return dict(base_model=put(env, b"test model", kind="weights"),
                train_set=put(env, tensorfile.encode_tokens({"train": examples})),
                eval_sets=put(env, tensorfile.encode_tokens({name: examples for name in EVAL_SETS})),
                heldout_list=put(env, b'{"format":"hera-heldout/1","tasks":["t1","t2"]}'),
                b_layout=B_LAYOUT, a_layout=A_LAYOUT, params=params, coordinator_id="coord-a",
                participants=("worker-a",), mirrors=("mirror-a",), target="adapter:toy", code_commit="a" * 40,
                seed_hex=SEED, job_id=JOB_ID, spot_key_hex="b" * 64, at=AT)


def test_create_job_pins_scanned_genesis(env, job_args):  # noqa: F811
    conn, objects, gateway = env
    manifest_hash = coordinator.create_job(conn, objects, gateway, **job_args)
    manifest = records.decode(objects.get(manifest_hash), kind="dacp/job")
    assert (manifest.created_ms, manifest.n_tensors, manifest.n_params) == (1234, 2, 16)
    assert tensorfile.decode(objects.get(manifest.a_file))[0] == seeds.make_a(bytes.fromhex(SEED), A_LAYOUT)
    assert tensorfile.decode(objects.get(manifest.genesis_state))[0] == tensorfile.zeros_like(B_LAYOUT)
    artifact = index.get(conn, manifest_hash)
    assert artifact["scanned_at"] is not None
    assert not LabelStore(conn).get(index.label_id(manifest_hash)).restricted_findings

    job = dstore.get_job(conn, JOB_ID)
    assert (job["manifest_hash"], job["task_id"], job["status"]) == (manifest_hash, "dacp-" + JOB_ID, "created")
    assert job["participants"] == ["worker-a"] and job["mirrors"] == ["mirror-a"]
    experiment = experiments.get(conn, job["experiment_id"])
    assert (experiment["kind"], experiment["config_hash"], experiment["heldout_hash"]) == (
        "diloco", manifest_hash, job_args["heldout_list"])
    head = dstore.canonical_head(conn, JOB_ID)
    genesis = checkpoints.load(objects, head)
    assert (genesis.job, genesis.round, genesis.state) == (manifest_hash, 0, manifest.genesis_state)
    assert any(pin[0] == f"dacp:{JOB_ID}:head" for pin in index.pins(conn, head))


@pytest.mark.parametrize("field", ["base_model", "train_set", "eval_sets", "heldout_list"])
def test_create_job_refuses_non_public_input(env, job_args, field):  # noqa: F811
    job_args[field] = put(env, b"private fixture", label=RepoClass.PERSONAL)
    with pytest.raises(labels.LabelRefused):
        coordinator.create_job(*env, **job_args)
    assert dstore.list_jobs(env[0]) == []
    assert env[0].execute("SELECT COUNT(*) FROM experiments").fetchone()[0] == 0


def test_create_job_refuses_unindexed_input(env, job_args):  # noqa: F811
    job_args["base_model"] = env[1].put(b"unindexed fixture")
    with pytest.raises(labels.LabelRefused):
        coordinator.create_job(*env, **job_args)


@pytest.mark.parametrize(("field", "value", "error"), [
    ("train_set", {"train": ()}, "enough examples"),
    ("eval_sets", {"probe": ()}, "evaluation sets"),
    ("heldout_list", {"format": "hera-heldout/1", "tasks": ["t1"]}, "held-out"),
])
def test_create_job_validates_inputs(env, job_args, field, value, error):  # noqa: F811
    data = json.dumps(value).encode() if field == "heldout_list" else tensorfile.encode_tokens(value)
    job_args[field] = put(env, data)
    with pytest.raises(ValueError, match=error):
        coordinator.create_job(*env, **job_args)


@pytest.mark.parametrize(("field", "names", "error"), [
    ("participants", ("unknown",), "unknown"),
    ("mirrors", ("unknown",), "unknown"),
    ("mirrors", ("worker-a",), "both"),
])
def test_create_job_validates_members(env, job_args, field, names, error):  # noqa: F811
    job_args[field] = names
    with pytest.raises(ValueError, match=error):
        coordinator.create_job(*env, **job_args)


def test_create_job_requires_explicit_created_ms(env, job_args):  # noqa: F811
    del job_args["params"]["created_ms"]
    with pytest.raises(ValueError, match="created_ms"):
        coordinator.create_job(*env, **job_args)


def test_create_job_refuses_unknown_param(env, job_args):  # noqa: F811
    job_args["params"]["surprise"] = 1
    with pytest.raises(ValueError, match="surprise"):
        coordinator.create_job(*env, **job_args)


@pytest.mark.parametrize("field", ["a_layout", "b_layout"])
def test_create_job_refuses_duplicate_tensor_names(env, job_args, field):  # noqa: F811
    layout = job_args[field]
    job_args[field] = (*layout, layout[0])
    with pytest.raises(ValueError, match="duplicate tensor name"):
        coordinator.create_job(*env, **job_args)
    assert dstore.list_jobs(env[0]) == []


def test_create_job_rolls_back_checkpoint_if_experiment_is_refused(env, job_args):  # noqa: F811
    job_args["code_commit"] = "invalid"
    with pytest.raises(experiments.LedgerError, match="code_commit"):
        coordinator.create_job(*env, **job_args)
    assert dstore.list_jobs(env[0]) == []
    assert dstore.canonical_head(env[0], JOB_ID) is None


def test_create_job_refuses_a_state_name_the_trainer_cannot_read(env, job_args):  # noqa: F811
    job_args["b_layout"] = (("l0.q_proj.other", (4, 2)),)
    with pytest.raises(ValueError, match="state tensor name"):
        coordinator.create_job(*env, **job_args)
