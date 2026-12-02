"""Coordinator entry points for DACP jobs."""
from __future__ import annotations

import math
import sqlite3
from dataclasses import fields, replace
from typing import Mapping, Sequence

from hera.artifacts import index
from hera.experiments import read as experiment_read
from hera.experiments import store as experiments

from . import checkpoints, labels, records, seeds, tensorfile
from . import store as dstore


def create_job(conn: sqlite3.Connection, store, gateway, *, base_model: str, train_set: str,
               eval_sets: str, heldout_list: str, b_layout: Sequence[tuple[str, tuple[int, int]]],
               a_layout: Sequence[tuple[str, tuple[int, int]]], params: Mapping[str, object],
               coordinator_id: str, participants: Sequence[str], mirrors: Sequence[str], target: str,
               code_commit: str, seed_hex: str, job_id: str, spot_key_hex: str, at: float) -> str:
    """Store a public-input job and pin its genesis checkpoint. The caller supplies creation times and keys."""
    inputs = (base_model, train_set, eval_sets, heldout_list)
    with dstore._atomic(conn):
        labels.require_public(conn, inputs)
        if not math.isfinite(at):
            raise ValueError("at must be finite")
        workers = set(participants) | set(mirrors)
        if set(participants) & set(mirrors):
            raise ValueError("a worker cannot be both a participant and a mirror")
        for worker in sorted(workers):
            if conn.execute("SELECT 1 FROM workers WHERE worker_id=?", (worker,)).fetchone() is None:
                raise ValueError(f"unknown worker: {worker}")
        for layout in (a_layout, b_layout):
            if len({name for name, _ in layout}) != len(layout):
                raise ValueError("duplicate tensor name in layout")
            if tensorfile.expected_size(tuple(sorted(layout)), salt=0) > tensorfile.MAX_BYTES:
                raise ValueError("tensor layout exceeds the file size limit")
        if any(not name.endswith(".b") for name, _ in b_layout):
            raise ValueError("state tensor name must end in .b")

        derived = dict(job_id=job_id, coordinator_id=coordinator_id, seed=seed_hex, base_model=base_model,
                       train_set=train_set, eval_sets=eval_sets, heldout_list=heldout_list,
                       a_file=base_model, genesis_state=base_model, n_tensors=len(b_layout),
                       n_params=sum(rows * cols for _, (rows, cols) in b_layout), salt=0)
        required = {field.name for field in fields(records.JobManifest)} - derived.keys()
        if unknown := params.keys() - required:
            raise ValueError("unknown manifest parameters: " + ", ".join(sorted(map(str, unknown))))
        if missing := required - params.keys():
            raise ValueError("missing manifest parameters: " + ", ".join(sorted(missing)))
        manifest = records.JobManifest(**derived, **params)

        training, _ = tensorfile.decode_tokens(store.get(train_set))
        if len(training.get("train", ())) < manifest.steps_h * manifest.batch:
            raise ValueError("not enough examples in the train set for one slot")
        evaluation, _ = tensorfile.decode_tokens(store.get(eval_sets))
        if {"probe", "canary", "regress", "heldout"} - evaluation.keys():
            raise ValueError("missing required evaluation sets")
        if len(experiment_read.heldout_tasks(store, heldout_list)) != len(evaluation["heldout"]):
            raise ValueError("held-out list length does not match the evaluation set")

        parents = [index.label_id(digest) for digest in inputs]
        a = labels.put_tensors(conn, store, gateway, seeds.make_a(bytes.fromhex(seed_hex), a_layout),
                               kind="config", parents=parents)
        zero = labels.put_tensors(conn, store, gateway, tensorfile.zeros_like(b_layout),
                                  kind="checkpoint", parents=parents)
        manifest = replace(manifest, a_file=a, genesis_state=zero)
        manifest_hash, manifest = labels.put_record(conn, store, gateway, manifest, kind="config",
                                                     parents=[*parents, index.label_id(a), index.label_id(zero)])
        head = checkpoints.genesis(conn, store, gateway, manifest_hash, manifest, b_layout, at=at)
        experiment_id = experiments.create(conn, kind="diloco", target=target, code_commit=code_commit,
                                           config_hash=manifest_hash, base_model_hash=base_model,
                                           dataset_hash=train_set, heldout_hash=heldout_list)
        dstore.insert_job(conn, job_id=job_id, manifest_hash=manifest_hash, experiment_id=experiment_id,
                          task_id="dacp-" + job_id, spot_key=spot_key_hex, participants=participants,
                          mirrors=mirrors, status="created", at=at)
        checkpoints.move_head_pin(conn, job_id, head, at=at)
    return manifest_hash
