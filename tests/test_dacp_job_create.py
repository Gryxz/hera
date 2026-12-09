"""T21 job creation: public inputs, a scanned manifest and one genesis checkpoint."""
import dataclasses
import json

import pytest

from hera.artifacts import gc, index
from hera.artifacts.store import LocalArtifactStore
from hera.dacp import checkpoints, labels, records, seeds, store as dstore, tensorfile
from hera.dacp.labels import LabelRefused
from hera.experiments import store as experiment_store
from hera.privacy.gateway import Gateway
from hera.privacy.grants import GrantStore
from hera.privacy.labels import LabelStore
from hera.privacy.scanners import BLOCKING, default_scanners

COMMIT = "ab" * 20
JOB_ID = "123e4567-e89b-42d3-a456-426614174000"
COORDINATOR = "coord-a"
WORKER = "worker-a"
MIRROR = "mirror-a"
SPOT_KEY = "5" * 64
SEED = "0" * 62 + "01"
B_LAYOUT = (("l0.q_proj.b", (4, 2)), ("l0.v_proj.b", (4, 2)))
A_LAYOUT = (("l0.q_proj.a", (2, 4)), ("l0.v_proj.a", (2, 4)))

_DERIVED = {"job_id", "coordinator_id", "seed", "base_model", "train_set", "eval_sets", "heldout_list",
            "a_file", "genesis_state", "n_tensors", "n_params", "salt"}


class World:
    def __init__(self, conn, tmp_path):
        self.conn = conn
        self.objects = LocalArtifactStore(tmp_path / "objects")
        self.gateway = Gateway(conn, LabelStore(conn), GrantStore(conn), {}, scanners=default_scanners(),
                               blocking=BLOCKING, resolver=lambda _host, _port: ["10.0.0.5"],
                               clock=lambda: 1_796_000_000.0)
        self.inputs = {}
        self.inputs["base_model"] = self.artifact("base model", kind="weights")
        self.inputs["train_set"] = self.artifact(
            "train set", kind="dataset",
            data=tensorfile.encode_tokens({
                "train": [tensorfile.Example(i, i % 2, (1, 2)) for i in range(40)]}))
        self.inputs["eval_sets"] = self.artifact(
            "eval sets", kind="dataset",
            data=tensorfile.encode_tokens({
                name: [tensorfile.Example(i, i % 2, (1, 2))]
                for i, name in enumerate(("probe", "canary", "regress"))} |
                {"heldout": [tensorfile.Example(i, i % 2, (1, 2)) for i in range(2)]}))
        self.heldout_tasks = ["task-a", "task-b"]
        self.inputs["heldout_list"] = self.artifact(
            "heldout list", kind="dataset",
            data=json.dumps({"format": "hera-heldout/1", "tasks": self.heldout_tasks},
                            sort_keys=True, separators=(",", ":")).encode())
        self.worker(WORKER)
        self.worker(MIRROR)

    def artifact(self, name, *, kind, data=None):
        content = data if data is not None else f"invented {name}\n".encode()
        return labels.record_public(self.conn, self.objects, content, kind=kind, parents=())

    def worker(self, worker_id):
        self.conn.execute(
            "INSERT INTO workers(worker_id,name,endpoint_url,cert_fingerprint,allowed_labels_json,enabled,added_by,added_at) "
            "VALUES(?,?,?,?,?,1,?,?)",
            (worker_id, worker_id, f"https://{worker_id}.example.test:8443", "a" * 64, '["public"]',
             "human:test", 1.0))

    def params(self, **overrides):
        values = dataclasses.asdict(records.example_job())
        params = {key: value for key, value in values.items() if key not in _DERIVED}
        params.update(created_ms=1_796_000_000_123, **overrides)
        return params

    def create(self, *, params=None, **overrides):
        from hera.dacp.coordinator import create_job

        args = dict(base_model=self.inputs["base_model"], train_set=self.inputs["train_set"],
                    eval_sets=self.inputs["eval_sets"], heldout_list=self.inputs["heldout_list"],
                    b_layout=B_LAYOUT, a_layout=A_LAYOUT, params=self.params() if params is None else params,
                    coordinator_id=COORDINATOR, participants=[WORKER], mirrors=[MIRROR],
                    target="adapter:toy", code_commit=COMMIT, seed_hex=SEED, job_id=JOB_ID,
                    spot_key_hex=SPOT_KEY, at=1_796_000_000.0)
        args.update(overrides)
        return create_job(self.conn, self.objects, self.gateway, **args)


@pytest.fixture
def world(conn, tmp_path):
    return World(conn, tmp_path)


def test_create_job_happy_path(world):
    manifest_hash = world.create()
    manifest = records.decode(world.objects.get(manifest_hash), kind="dacp/job")
    assert manifest.job_id == JOB_ID and manifest.created_ms == 1_796_000_000_123
    assert manifest.n_tensors == len(B_LAYOUT)
    assert manifest.n_params == 16
    zero, _ = tensorfile.decode(world.objects.get(manifest.genesis_state))
    assert all(value == 0 for tensor in zero.values() for value in tensor[1])
    expected_a = seeds.make_a(bytes.fromhex(SEED), A_LAYOUT)
    actual_a, _ = tensorfile.decode(world.objects.get(manifest.a_file))
    assert {k: (s, list(v)) for k, (s, v) in actual_a.items()} == {
        k: (s, list(v)) for k, (s, v) in expected_a.items()}

    exp = world.conn.execute("SELECT id FROM experiments WHERE kind='diloco'").fetchone()[0]
    job = dstore.get_job(world.conn, JOB_ID)
    assert job["manifest_hash"] == manifest_hash and job["experiment_id"] == exp
    assert job["status"] == "created" and job["task_id"] == "dacp-" + JOB_ID
    assert job["participants"] == [WORKER] and job["mirrors"] == [MIRROR]
    genesis = dstore.canonical_head(world.conn, JOB_ID)
    assert genesis == dstore.checkpoints(world.conn, JOB_ID)[0]["checkpoint_hash"]
    assert checkpoints.load(world.objects, genesis).state == manifest.genesis_state
    assert any(pin[0] == f"dacp:{JOB_ID}:head" for pin in index.pins(world.conn, genesis))
    assert experiment_store.links(world.conn, exp, "output") == []


@pytest.mark.parametrize("input_name", ["base_model", "train_set", "eval_sets", "heldout_list"])
def test_non_public_input_is_refused_before_job_or_experiment_rows(world, input_name):
    original = world.inputs[input_name]
    row = index.get(world.conn, original)
    before = world.conn.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0]
    index.record(world.conn, world.objects, original, kind=row["kind"], label="personal", origin="local:test")
    with pytest.raises(LabelRefused):
        world.create()
    assert world.conn.execute("SELECT COUNT(*) FROM dacp_jobs").fetchone()[0] == 0
    assert world.conn.execute("SELECT COUNT(*) FROM experiments").fetchone()[0] == 0
    assert world.conn.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0] == before


def test_unindexed_input_is_refused_before_job_or_experiment_rows(world):
    with pytest.raises(LabelRefused):
        world.create(base_model="f" * 64)
    assert world.conn.execute("SELECT COUNT(*) FROM dacp_jobs").fetchone()[0] == 0
    assert world.conn.execute("SELECT COUNT(*) FROM experiments").fetchone()[0] == 0


def test_too_few_examples_missing_eval_set_and_heldout_length_mismatch(world):
    with pytest.raises(ValueError, match="enough examples"):
        world.create(params=world.params(steps_h=11))
    assert world.conn.execute("SELECT COUNT(*) FROM dacp_jobs").fetchone()[0] == 0
    with pytest.raises(ValueError, match="eval sets"):
        world.create(eval_sets=world.artifact(
            "missing eval set", kind="dataset",
            data=tensorfile.encode_tokens({"probe": [tensorfile.Example(0, 0, (1,))]})))
    assert world.conn.execute("SELECT COUNT(*) FROM dacp_jobs").fetchone()[0] == 0
    world.inputs["heldout_list"] = world.artifact(
        "mismatched heldout list", kind="dataset",
        data=json.dumps({"format": "hera-heldout/1", "tasks": ["task-a"]},
                        sort_keys=True, separators=(",", ":")).encode())
    with pytest.raises(ValueError, match="held-out list length"):
        world.create()
    assert world.conn.execute("SELECT COUNT(*) FROM dacp_jobs").fetchone()[0] == 0


def test_unknown_param_key_raises_before_job_or_experiment_rows(world):
    with pytest.raises(ValueError, match="unknown job parameter"):
        world.create(params=world.params(unexpected_field=1))
    assert world.conn.execute("SELECT COUNT(*) FROM dacp_jobs").fetchone()[0] == 0
    assert world.conn.execute("SELECT COUNT(*) FROM experiments").fetchone()[0] == 0


def test_missing_created_ms_is_refused(world):
    params = world.params()
    del params["created_ms"]
    with pytest.raises(ValueError, match="missing job parameter"):
        world.create(params=params)
    assert world.conn.execute("SELECT COUNT(*) FROM dacp_jobs").fetchone()[0] == 0


@pytest.mark.parametrize("worker_role", ["participants", "mirrors"])
def test_workers_must_be_registered(world, worker_role):
    with pytest.raises(ValueError, match="registered worker"):
        world.create(**{worker_role: ["unregistered"]})
    assert world.conn.execute("SELECT COUNT(*) FROM dacp_jobs").fetchone()[0] == 0


def test_mirror_and_participant_overlap_is_refused(world):
    with pytest.raises(ValueError, match="both a participant and a mirror"):
        world.create(participants=[WORKER], mirrors=[WORKER])
    assert world.conn.execute("SELECT COUNT(*) FROM dacp_jobs").fetchone()[0] == 0


def test_manifest_is_scanned_and_clean_with_many_label_ids(world):
    ids = tuple(10000 + n for n in range(14))
    manifest_hash = world.create(params=world.params(label_ids=ids))
    row = index.get(world.conn, manifest_hash)
    assert row["scanned_at"] is not None
    assert LabelStore(world.conn).get(index.label_id(manifest_hash)).restricted_findings == ()
    decoded = records.decode(world.objects.get(manifest_hash), kind="dacp/job")
    assert decoded.label_ids == ids


def test_late_genesis_failure_rolls_back_database_writes(world, monkeypatch):
    before = world.conn.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0]

    def fail_genesis(*_args, **_kwargs):
        raise ValueError("injected genesis failure")

    monkeypatch.setattr(checkpoints, "genesis", fail_genesis)
    with pytest.raises(ValueError, match="injected genesis failure"):
        world.create()
    assert world.conn.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0] == before
    assert world.conn.execute("SELECT COUNT(*) FROM experiments").fetchone()[0] == 0
    assert world.conn.execute("SELECT COUNT(*) FROM dacp_jobs").fetchone()[0] == 0


def test_job_inputs_survive_gc_past_grace(world):
    manifest = records.decode(world.objects.get(world.create()), kind="dacp/job")
    inputs = {manifest.base_model, manifest.train_set, manifest.eval_sets, manifest.heldout_list, manifest.a_file,
              manifest.genesis_state}
    plan = gc.plan(world.conn, world.objects, now=10 ** 10, grace=0)
    assert inputs.isdisjoint(c.ident for c in plan.candidates)
    exp = dstore.get_job(world.conn, JOB_ID)["experiment_id"]
    assert {(row["name"], row["hash"]) for row in experiment_store.links(world.conn, exp, "input")} == {
        ("eval-sets", manifest.eval_sets), ("lora-a", manifest.a_file)}
