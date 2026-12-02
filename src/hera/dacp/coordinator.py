"""Create DACP jobs from locally installed, public artifacts (ticket T21)."""
from __future__ import annotations

from dataclasses import fields
from typing import Mapping, Sequence

from hera.artifacts import index
from hera.dacp import checkpoints, labels, records, seeds, store as dstore, tensorfile
from hera.experiments import read as experiment_read
from hera.experiments import store as experiment_store


_DERIVED_FIELDS = {
    "job_id", "coordinator_id", "seed", "base_model", "train_set", "eval_sets", "heldout_list",
    "a_file", "genesis_state", "n_tensors", "n_params", "salt",
}


def _manifest_params(params: Mapping[str, object]) -> dict:
    if not isinstance(params, Mapping):
        raise ValueError("params must be a mapping")
    allowed = {field.name for field in fields(records.JobManifest)} - _DERIVED_FIELDS
    unknown = set(params) - allowed
    if unknown:
        raise ValueError(f"unknown job parameter: {', '.join(sorted(map(str, unknown)))}")
    missing = allowed - set(params)
    if missing:
        raise ValueError(f"missing job parameter: {', '.join(sorted(missing))}")
    return dict(params)


def _workers(conn, participants: Sequence[str], mirrors: Sequence[str]) -> None:
    participant_ids, mirror_ids = set(participants), set(mirrors)
    if participant_ids & mirror_ids:
        raise ValueError("a worker cannot be both a participant and a mirror")
    registered = {row[0] for row in conn.execute("SELECT worker_id FROM workers")}
    missing = (participant_ids | mirror_ids) - registered
    if missing:
        raise ValueError(f"participant or mirror is not a registered worker: {', '.join(sorted(missing))}")


def create_job(conn, store, gateway, *, base_model: str, train_set: str, eval_sets: str, heldout_list: str,
               b_layout: Sequence[tuple[str, tuple[int, int]]],
               a_layout: Sequence[tuple[str, tuple[int, int]]], params: Mapping[str, object],
               coordinator_id: str, participants: Sequence[str], mirrors: Sequence[str], target: str,
               code_commit: str, seed_hex: str, job_id: str, spot_key_hex: str, at: float) -> str:
    """Validate the inputs and atomically write the manifest, experiment, job and genesis checkpoint."""
    supplied = _manifest_params(params)
    with dstore._atomic(conn):
        labels.require_public(conn, [base_model, train_set, eval_sets, heldout_list])
        _workers(conn, participants, mirrors)

        try:
            train_tokens, _ = tensorfile.decode_tokens(store.get(train_set))
            eval_tokens, _ = tensorfile.decode_tokens(store.get(eval_sets))
        except (OSError, tensorfile.TensorFileError) as exc:
            raise ValueError(f"cannot decode token file: {exc}") from None
        train = train_tokens.get("train")
        steps_h, batch = supplied["steps_h"], supplied["batch"]
        if type(steps_h) is not int or type(batch) is not int:
            raise ValueError("steps_h and batch must be integers")
        if train is None or len(train) < steps_h * batch:
            raise ValueError("train set does not have enough examples for one slot")
        if not {"probe", "canary", "regress", "heldout"} <= set(eval_tokens):
            raise ValueError("eval sets must include probe, canary, regress and heldout")

        heldout = experiment_read.heldout_tasks(store, heldout_list)
        if len(heldout) != len(eval_tokens["heldout"]):
            raise ValueError("held-out list length differs from the heldout eval set")

        parents = [index.label_id(content_hash)
                   for content_hash in (base_model, train_set, eval_sets, heldout_list)]
        a_file = labels.put_tensors(conn, store, gateway, seeds.make_a(bytes.fromhex(seed_hex), a_layout),
                                    kind="config", parents=parents)
        genesis_state = labels.put_tensors(conn, store, gateway, tensorfile.zeros_like(b_layout),
                                           kind="checkpoint", parents=parents)
        manifest = records.JobManifest(
            **supplied, job_id=job_id, coordinator_id=coordinator_id, seed=seed_hex,
            base_model=base_model, train_set=train_set, eval_sets=eval_sets, heldout_list=heldout_list,
            a_file=a_file, genesis_state=genesis_state, n_tensors=len(b_layout),
            n_params=sum(shape[0] * shape[1] for _name, shape in b_layout), salt=0)
        manifest_hash, manifest = labels.put_record(
            conn, store, gateway, manifest, kind="config",
            parents=[*parents, index.label_id(a_file), index.label_id(genesis_state)])
        genesis = checkpoints.genesis(conn, store, gateway, manifest_hash, manifest, b_layout, at=at)
        experiment_id = experiment_store.create(
            conn, kind="diloco", target=target, code_commit=code_commit, config_hash=manifest_hash,
            base_model_hash=base_model, dataset_hash=train_set, heldout_hash=heldout_list)
        dstore.insert_job(conn, job_id=job_id, manifest_hash=manifest_hash, experiment_id=experiment_id,
                          task_id="dacp-" + job_id, spot_key=spot_key_hex, participants=participants,
                          mirrors=mirrors, status="created", at=at)
        checkpoints.move_head_pin(conn, job_id, genesis, at=at)
    return manifest_hash
