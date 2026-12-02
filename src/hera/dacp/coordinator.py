"""Coordinator entry points for DACP jobs."""
from __future__ import annotations

import math
import sqlite3
from dataclasses import fields, replace
from hashlib import sha256
from typing import Mapping, Sequence

from hera.artifacts import index, manifest as trees
from hera.artifacts.store import ArtifactCorrupt, ArtifactNotFound
from hera.dhca import dispatch
from hera.experiments import read as experiment_read
from hera.experiments import store as experiments
from hera.inference import encode_job_spec, train_spec

from . import checkpoints, labels, records, rounds, seeds, tensorfile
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


class RoundDriver:
    """Build coordinator-owned inputs and advance one pinned lease per training slot."""

    def __init__(self, conn, store, gateway, dispatcher, job_hash, *, clock_ms, wall,
                 backend_for: Mapping[str, str]) -> None:
        self.conn, self.store, self.gateway, self.dispatcher = conn, store, gateway, dispatcher
        self.job_hash, self.clock_ms, self.wall = job_hash, clock_ms, wall
        self.backend_for = dict(backend_for)
        self.manifest = records.decode(store.get(job_hash), kind="dacp/job")
        self.job = dstore.get_job(conn, self.manifest.job_id)
        if self.job is None or self.job["manifest_hash"] != job_hash:
            raise ValueError("job manifest does not match an installed DACP job")
        self.task_id = self.job["task_id"]
        if (dispatcher.cfg.max_lease_total_ms != self.manifest.round_deadline_ms
                or dispatcher.cfg.max_attempts != 1):
            raise ValueError("DACP requires a single lease attempt capped by the round deadline")
        self._base = {self.manifest.base_model, *(entry["sha256"] for entry in
                                                trees.load_tree(store, self.manifest.base_model))}
        self._preflights: dict[str, records.PreflightReport | None] = {}

    def _put(self, data, kind, parents):
        digest = labels.record_public(self.conn, self.store, data, kind=kind, parents=parents)
        labels.scan(self.conn, self.store, self.gateway, digest)
        return digest

    def _tree_job(self, worker, entry, wall_s, inputs, expected):
        members = tuple(dict.fromkeys(inputs.values()))
        labels.require_public(self.conn, members)
        if self._base.intersection(members):
            raise ValueError("base weights must stay on each machine")
        entries = []
        for path, digest in inputs.items():
            row = index.get(self.conn, digest)
            if row["origin"].startswith("worker:"):
                raise ValueError("worker outputs cannot be sent as training inputs")
            if row["scanned_at"] is None:
                labels.scan(self.conn, self.store, self.gateway, digest)
            entries.append({"path": path, "sha256": digest, "size": row["size"]})
        parents = [index.label_id(digest) for digest in members]
        data = trees.encode_manifest(entries)
        if sha256(data).hexdigest() in self._base:
            raise ValueError("base weights must stay on each machine")
        tree = self._put(data, "config", parents)
        spec = train_spec(base_model=self.manifest.base_model, tree=tree, entry=entry,
                          backend=self.backend_for[worker], wall_s=wall_s)
        spec_hash = self._put(encode_job_spec(spec), "config", [index.label_id(tree)])
        if spec_hash in self._base:
            raise ValueError("base weights must stay on each machine")
        return dispatch.Job(dispatch.new_job_id(), self.task_id, spec_hash, (*members, tree), worker, expected), tree

    def _output_entries(self, outcome):
        if outcome.state != "ACCEPTED" or not outcome.record or outcome.record.get("exit") != 0:
            return {}
        return {entry["path"]: entry for entry in trees.load_tree(self.store, outcome.record["tree"])}

    def preflight(self, worker_id: str) -> records.PreflightReport | None:
        if worker_id not in self._preflights:
            report = None
            try:
                job, _ = self._tree_job(worker_id, "preflight", 600,
                                        {"job.json": self.job_hash, "a.hdt": self.manifest.a_file}, (-4096,))
                outcome = self.dispatcher.run_job(job)
                entry = self._output_entries(outcome)["out/preflight.json"]
                result = records.decode(self.store.get(entry["sha256"]), kind="dacp/preflight")
                if result.base_model == self.manifest.base_model and result.device_ok:
                    report = result
            except (ArtifactCorrupt, ArtifactNotFound, dispatch.DispatchError, labels.Unsendable, KeyError,
                    OSError, ValueError):
                pass
            self._preflights[worker_id] = report
        return self._preflights[worker_id]

    def build_slot(self, round_no, slot: rounds.Slot, attempt, head: records.CheckpointManifest,
                   head_hash) -> tuple[dispatch.Job, str, str]:
        job = self.manifest
        if head.job != self.job_hash or records.record_hash(head) != head_hash:
            raise ValueError("checkpoint does not belong to this DACP job")
        train = tensorfile.decode_tokens(self.store.get(job.train_set))[0]["train"]
        window = seeds.slot_window(bytes.fromhex(job.seed), len(train), round=round_no, slot=slot.slot,
                                   slots=job.slots, steps_h=job.steps_h, batch=job.batch)
        # HTK1 orders IDs. Local indices preserve the permutation without changing example contents.
        examples = tuple(replace(item, id=i) for i, item in enumerate(tensorfile.select(train, window)))
        parents = [index.label_id(self.job_hash), index.label_id(job.train_set)]
        blocked = labels.blocked_by(self.gateway)
        for salt in range(64):
            data = tensorfile.encode_tokens({"train": examples}, salt=salt)
            if not blocked(data) and not blocked(('"' + sha256(data).hexdigest() + '"').encode("ascii")):
                shard = self._put(data, "dataset", parents)
                break
        else:
            raise labels.Unsendable(sha256(data).hexdigest())
        layout = tensorfile.layout(self.store.get(head.state))
        expected = tensorfile.expected_size(layout, 0), -4096
        salt = 0
        while True:
            spec = records.RoundSpec(job=self.job_hash, base_checkpoint=head_hash, state=head.state, shard=shard,
                                     round=round_no, slot=slot.slot, attempt=attempt, steps_h=job.steps_h,
                                     shard_examples=len(examples), salt=salt)
            spec_hash, stored = labels.put_record(self.conn, self.store, self.gateway, spec, kind="config",
                                                  parents=[index.label_id(h) for h in
                                                           (self.job_hash, head.state, shard)])
            try:
                remote, tree = self._tree_job(slot.worker_id, "train", math.ceil(job.round_deadline_ms / 1000),
                                              {"job.json": self.job_hash, "a.hdt": job.a_file,
                                               "round.json": spec_hash, "state.hdt": head.state, "shard.tok": shard},
                                              expected)
                return remote, spec_hash, tree
            except labels.Unsendable as exc:
                salt = stored.salt + 1
                if salt >= 64:
                    raise exc

    def _step(self, current, event, head_hash, lineage, **fields):
        result = rounds.step(current, event, deadline_ms=self.manifest.round_deadline_ms,
                             min_accept=self.manifest.min_accept, enforce=self.manifest.enforce)
        with dstore._atomic(self.conn):
            dstore.upsert_round(self.conn, self.manifest.job_id, lineage, result.round,
                                base_checkpoint=head_hash, at=self.wall())
            if fields:
                dstore.upsert_slot(self.conn, self.manifest.job_id, lineage, current.round,
                                  result.round.slots[event.slot], **fields)
        return result.round, result.actions

    def _assign(self, current, workers, live, head, head_hash):
        held = {slot.worker_id for slot in current.slots
                if slot.state in (rounds.SlotState.LEASED, rounds.SlotState.DELIVERED)}
        for slot_no in rounds.free_slots(current):
            slot = current.slots[slot_no]
            worker_id = next((wid for wid in workers if wid not in held and wid not in slot.excluded), None)
            if worker_id is None:
                continue
            planned = replace(slot, worker_id=worker_id)
            remote, spec_hash, _ = self.build_slot(current.round, planned, slot.attempt + 1, head, head_hash)
            now = self.clock_ms()
            if now >= current.deadline_ms:
                break
            current, actions = self._step(current, rounds.RoundEvent(rounds.REv.ASSIGN, now, slot_no,
                                                                      worker_id, remote.job_id),
                                          head_hash, head.lineage, round_spec=spec_hash)
            if "dispatch" in actions:
                live[slot_no] = self.dispatcher.start(remote)
            held.add(worker_id)
        return current

    def _collect(self, current, slot, outcome, expected, head, head_hash):
        details = {}
        status = {"EXPIRED": "expired", "BLOCKED": "blocked"}.get(outcome.state, "failed")
        if outcome.state == "ACCEPTED":
            try:
                entries = self._output_entries(outcome)
                delta, receipt = entries["out/delta.hdt"], entries["out/receipt.json"]
                hashes = delta["sha256"], receipt["sha256"]
                if delta["size"] == expected and all(self.store.has(h) and index.get(self.conn, h) for h in hashes):
                    status = "accepted"
                    details = dict(delta_hash=hashes[0], receipt_hash=hashes[1], delta_bytes=expected)
            except (ArtifactCorrupt, ArtifactNotFound, KeyError, OSError, ValueError):
                pass
        event = rounds.RoundEvent(rounds.REv.LEASE_ENDED, self.clock_ms(), slot.slot,
                                 lease_job_id=slot.lease_job_id, status=status)
        current, _ = self._step(current, event, head_hash, head.lineage)
        if details:
            event = rounds.RoundEvent(rounds.REv.DELIVERED, self.clock_ms(), slot.slot)
            current, _ = self._step(current, event, head_hash, head.lineage, **details)
        return current

    def run_training(self, round_no: int) -> rounds.Round:
        head_hash = dstore.canonical_head(self.conn, self.manifest.job_id)
        head = checkpoints.load(self.store, head_hash)
        participants = self.job["participants"]
        workers = [wid for (wid,) in self.conn.execute("SELECT worker_id FROM workers WHERE enabled=1 ORDER BY worker_id")
                   if wid in participants and self.preflight(wid) is not None]
        slots = tuple(rounds.Slot(i, rounds.SlotState.OPEN) for i in range(self.manifest.slots))
        current = rounds.Round(round_no, rounds.RoundState.PLANNED, slots)
        current, _ = self._step(current, rounds.RoundEvent(rounds.REv.START, self.clock_ms()), head_hash, head.lineage)
        live = {}
        while current.state is rounds.RoundState.TRAINING:
            current, _ = self._step(current, rounds.RoundEvent(rounds.REv.TICK, self.clock_ms()), head_hash, head.lineage)
            if current.state is rounds.RoundState.SCREENING:
                for run in live.values():
                    self.dispatcher.censor(run)
                break
            current = self._assign(current, workers, live, head, head_hash)
            waits = []
            completed = False
            for slot_no, run in list(live.items()):
                if self.clock_ms() >= current.deadline_ms:
                    break
                outcome = self.dispatcher.advance(run)
                if self.clock_ms() >= current.deadline_ms:
                    break
                if isinstance(outcome, int):
                    waits.append(outcome)
                else:
                    current = self._collect(current, current.slots[slot_no], outcome, run.job.expect_sizes[0],
                                            head, head_hash)
                    del live[slot_no]
                    completed = True
            if current.state is rounds.RoundState.TRAINING and not completed:
                remaining = current.deadline_ms - self.clock_ms()
                if remaining > 0:
                    self.dispatcher.sleep(min([remaining, *waits]) / 1000)
        return current
