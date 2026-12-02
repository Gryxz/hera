"""Coordinator entry points for DACP jobs."""
from __future__ import annotations

import math
import sqlite3
from dataclasses import fields, replace
from hashlib import sha256
from typing import Mapping, Sequence

from hera import paths
from hera.artifacts import index, manifest as trees
from hera.artifacts.store import ArtifactCorrupt, ArtifactNotFound
from hera.dhca import dispatch, reliability, scheduler
from hera.experiments import read as experiment_read
from hera.experiments import records as experiment_records
from hera.experiments import store as experiments
from hera.inference import encode_job_spec, train_spec

from . import aggregate, checkpoints, gate, labels, localrun, records, rounds, seeds, tensorfile, verify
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
        self._genesis_regress_e6: int | None = None
        self.work_root = paths.work_dir() / "dacp" / self.manifest.job_id

    def _put(self, data, kind, parents):
        digest = labels.record_public(self.conn, self.store, data, kind=kind, parents=parents)
        labels.scan(self.conn, self.store, self.gateway, digest)
        return digest

    def _train_inputs(self, spec, spec_hash):
        return {"job.json": self.job_hash, "a.hdt": self.manifest.a_file, "round.json": spec_hash,
                "state.hdt": spec.state, "shard.tok": spec.shard}

    def _tree_bytes(self, inputs):
        return trees.encode_manifest([{"path": path, "sha256": digest,
                                      "size": index.get(self.conn, digest)["size"]}
                                     for path, digest in inputs.items()])

    def _tree_job(self, worker, entry, wall_s, inputs, expected):
        members = tuple(dict.fromkeys(inputs.values()))
        labels.require_public(self.conn, members)
        if self._base.intersection(members):
            raise ValueError("base weights must stay on each machine")
        for digest in members:
            row = index.get(self.conn, digest)
            if row["origin"].startswith("worker:"):
                raise ValueError("worker outputs cannot be sent as training inputs")
            if row["scanned_at"] is None:
                labels.scan(self.conn, self.store, self.gateway, digest)
        parents = [index.label_id(digest) for digest in members]
        data = self._tree_bytes(inputs)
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
                                              self._train_inputs(stored, spec_hash), expected)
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

    def _slot_row(self, round_no: int, lineage: int, slot: rounds.Slot):
        row = self.conn.execute("SELECT * FROM dacp_slots WHERE job_id=? AND lineage=? AND round=? AND slot=? "
                                "AND attempt=?", (self.manifest.job_id, lineage, round_no, slot.slot,
                                                   slot.attempt)).fetchone()
        if row is None:
            raise ValueError("the slot was not stored")
        return row

    def _tensor(self, digest):
        return tensorfile.decode(self.store.get(digest))[0]

    def _local_eval(self, hashes, sets, cfg):
        return localrun.evaluate(self.conn, self.store, self.gateway, self.job_hash, self.manifest,
                                 hashes, sets, cfg, work_root=self.work_root)

    def _contribution(self, row):
        # Content-addressed data has a single origin. An identical delta from a second worker
        # retains the first origin, so use the second worker's receipt as contribution evidence.
        output = None
        for digest in (row["delta_hash"], row["receipt_hash"]):
            info = index.get(self.conn, digest) if digest else None
            if info is not None and info["origin"] == f"worker:{row['worker_id']}":
                output = digest
                break
        lease = scheduler.load_lease(self.conn, row["lease_job_id"])
        now = self.wall()
        experiment_records.add_contribution(self.conn, self.job["experiment_id"], worker_id=row["worker_id"],
                                            role="train-shard", input_hash=row["round_spec"], output_hash=output,
                                            lease_id=row["lease_job_id"], started=now, finished=now)
        return lease

    def _fault(self, slot, lease):
        if lease is not None:
            reliability.record_outcome(self.conn, task_id=self.task_id, job_id=slot.lease_job_id,
                                       epoch=lease.epoch, worker_id=slot.worker_id, attempt=lease.attempt_no,
                                       outcome=reliability.FAULT, at=self.wall())

    def _screen_slots(self, current, head_hash, head, theta):
        layout = tuple((name, shape) for name, (shape, _) in theta.items())
        expected = tensorfile.expected_size(layout, 0)
        screened = {}
        for slot in current.slots:
            if slot.state is not rounds.SlotState.DELIVERED:
                continue
            row = self._slot_row(current.round, head.lineage, slot)
            lease = self._contribution(row)
            delta = self.store.get(row["delta_hash"])
            receipt = self.store.get(row["receipt_hash"])
            spec = records.decode(self.store.get(row["round_spec"]), kind="dacp/round")
            verdict = verify.screen(delta, receipt, round_spec_hash=row["round_spec"], round_spec=spec,
                                    manifest=self.manifest, layout_=layout, expected_size=expected)
            event = rounds.RoundEvent(rounds.REv.SCREEN, self.clock_ms(), slot.slot,
                                     status="ok" if verdict.ok else "reject", reason=verdict.reason)
            current, _ = self._step(current, event, head_hash, head.lineage, norm_e6=verdict.norm_e6,
                                    verdict="screened" if verdict.ok else "rejected")
            if verdict.ok:
                screened[slot.slot] = (tensorfile.decode(delta)[0],
                                       records.decode(receipt, kind="dacp/receipt"), row["delta_hash"], lease)
            else:
                self._fault(slot, lease)
        return current, screened

    def _probe_slots(self, current, head_hash, head, theta, screened, cfg):
        if not screened:
            return current, None
        candidate_hashes = [head.state]
        for delta, _, delta_hash, _ in screened.values():
            candidate = aggregate.sub(theta, aggregate.scale(delta, -1.0))
            parent_ids = [index.label_id(h) for h in (head.state, delta_hash)]
            candidate_hashes.append(labels.put_tensors(self.conn, self.store, self.gateway, candidate,
                                                        kind="checkpoint", parents=parent_ids, scan=False))
        report_hash, report = self._local_eval(candidate_hashes, ("probe", "canary"), cfg)
        for number, score in zip(screened, report.scores[1:]):
            verdict = verify.probe_verdict(score, report.scores[0], self.manifest)
            slot = current.slots[number]
            event = rounds.RoundEvent(rounds.REv.PROBE, self.clock_ms(), number,
                                     status="ok" if verdict.ok else "reject", reason=verdict.reason)
            current, _ = self._step(current, event, head_hash, head.lineage, probe_loss_e6=score.probe_loss_e6,
                                    canary_loss_e6=score.canary_loss_e6, would_reject=not verdict.ok,
                                    verdict="accepted" if verdict.ok or not self.manifest.enforce else "rejected")
            if not verdict.ok and self.manifest.enforce:
                self._fault(slot, screened[number][3])
        return current, report_hash

    def _wire_bytes(self):
        sent = self.conn.execute("SELECT COALESCE(SUM(bytes), 0) FROM transmissions "
                                 "WHERE task_id=? AND decision='sent'", (self.task_id,)).fetchone()[0]
        received = self.conn.execute(
            "SELECT COALESCE(SUM(s.delta_bytes), 0) + COALESCE(SUM(a.size), 0) FROM dacp_slots s "
            "LEFT JOIN artifacts a ON a.hash=s.receipt_hash WHERE s.job_id=?", (self.manifest.job_id,)).fetchone()[0]
        return sent + received

    def _spot_check(self, current, head_hash, head, screened, cfg):
        job = self.manifest
        if not job.spot_num:
            return current
        number = seeds.spot_draw(bytes.fromhex(self.job["spot_key"]), job.job_id, current.round,
                                 rounds.accepted(current), job.spot_num, job.spot_den)
        if number is None:
            return current
        slot = current.slots[number]
        row = self._slot_row(current.round, head.lineage, slot)
        spec = records.decode(self.store.get(row["round_spec"]), kind="dacp/round")
        tree = sha256(self._tree_bytes(self._train_inputs(spec, row["round_spec"]))).hexdigest()
        try:
            data = localrun.recompute_slot(self.conn, self.store, self.gateway, tree, cfg, work_root=self.work_root)
            evaluator_delta = tensorfile.decode(data)[0]
        except (ArtifactCorrupt, ArtifactNotFound, localrun.LocalRunError, tensorfile.TensorFileError):
            dstore.insert_spot_check(self.conn, job.job_id, head.lineage, current.round, number, None, 0, "unavailable")
            return current
        parents = [index.label_id(h) for h in (row["round_spec"], spec.state)]
        digest = labels.record_public(self.conn, self.store, data, kind="checkpoint", parents=parents)
        delta, receipt, _, lease = screened[number]
        verdict, difference = verify.spot_verdict(delta, evaluator_delta, job)
        dstore.insert_spot_check(self.conn, job.job_id, head.lineage, current.round, number, digest,
                                 difference, "ok" if verdict.ok else "mismatch")
        event = rounds.RoundEvent(rounds.REv.SPOT, self.clock_ms(), number,
                                 status="ok" if verdict.ok else "reject", reason=verdict.reason)
        if verdict.ok:
            return self._step(current, event, head_hash, head.lineage)[0]
        if not job.enforce:
            return self._step(current, event, head_hash, head.lineage, would_reject=True)[0]
        self._fault(slot, lease)
        rejected = replace(slot, state=rounds.SlotState.REJECTED, reason="spot")
        dstore.upsert_slot(self.conn, job.job_id, head.lineage, current.round, rejected, verdict="rejected")
        # The local trainer has no yield control and completes every configured step.
        screened[number] = (evaluator_delta, replace(receipt, steps_done=job.steps_h, yielded=False), digest, None)
        return self._step(current, event, head_hash, head.lineage, round_spec=row["round_spec"],
                          delta_hash=digest, verdict="accepted")[0]

    def _finish_aggregate(self, current, head_hash, head, theta, screened, cfg):
        job = self.manifest
        accepted = rounds.accepted(current)
        deltas = {slot: screened[slot][0] for slot in accepted}
        prior = self.conn.execute("SELECT state FROM dacp_rounds WHERE job_id=? AND lineage=? AND round<? "
                                  "ORDER BY round DESC LIMIT 1", (job.job_id, head.lineage, current.round)).fetchone()
        reset = prior is not None and prior[0] == rounds.RoundState.ROLLED_BACK.value
        velocity = (tensorfile.zeros_like(tuple((name, shape) for name, (shape, _) in theta.items()))
                    if reset else self._tensor(head.momentum))
        state, velocity, metrics = aggregate.aggregate_round(theta, velocity, deltas, job)
        delta_hashes = {slot: screened[slot][2] for slot in accepted}
        parent_ids = [index.label_id(h) for h in (head.state, *delta_hashes.values())]
        state_hash = labels.put_tensors(self.conn, self.store, self.gateway, state,
                                        kind="checkpoint", parents=parent_ids, scan=False)
        for number, cosine in zip(accepted, metrics["cos_e6"]):
            dstore.upsert_slot(self.conn, job.job_id, head.lineage, current.round, current.slots[number], cos_e6=cosine)
        sets = ("probe", "canary", "regress")
        if (job.eval_every and current.round % job.eval_every == 0) or current.round == job.rounds_max:
            sets += ("heldout",)
        report_hash, report = self._local_eval([head.state, state_hash], sets, cfg)
        if self._genesis_regress_e6 is None:
            _, genesis = self._local_eval([job.genesis_state], ("regress",), cfg)
            self._genesis_regress_e6 = genesis.scores[0].regress_loss_e6
        old_score, score = report.scores
        verdict = gate.round_gate(score, old_score, self._genesis_regress_e6, aggregate.to_e6(aggregate.norm(state)), job)
        event = rounds.RoundEvent(rounds.REv.GATE, self.clock_ms(),
                                 status="ok" if verdict.ok else "reject", reason=verdict.reason)
        result = rounds.step(current, event, deadline_ms=job.round_deadline_ms,
                             min_accept=job.min_accept, enforce=job.enforce)
        rejected = tuple(slot.slot for slot in result.round.slots if slot.state is rounds.SlotState.REJECTED)
        wire_bytes = self._wire_bytes()
        heldout = (score.heldout_correct, score.heldout_n) if "heldout" in sets else None
        if result.round.state is rounds.RoundState.COMMITTED:
            committed = checkpoints.commit(
                self.conn, self.store, self.gateway, job=job, predecessor_hash=head_hash, theta=state,
                velocity=velocity, deltas_by_slot=deltas, rejected_slots=rejected,
                eval_report_hash=report_hash, probe_loss_e6=score.probe_loss_e6, heldout=heldout,
                steps_total=head.steps_total + sum(screened[n][1].steps_done for n in accepted),
                wire_bytes_total=wire_bytes, lineage=head.lineage, coordinator_id=job.coordinator_id,
                momentum_reset=reset, at=self.wall(), delta_hashes=delta_hashes)
            checkpoints.move_head_pin(self.conn, job.job_id, committed, at=self.wall())
            experiments.link(self.conn, self.job["experiment_id"], "output", "checkpoint", committed)
            experiments.append(self.conn, self.job["experiment_id"], "checkpoint",
                               {"round": current.round, "hash": committed})
        if not verdict.ok:
            self._round_note(current.round, "rolled_back" if job.enforce else "would_roll_back", verdict.reason)
        metrics = {"probe_loss_e6": score.probe_loss_e6, "accepted": len(accepted), "rejected": len(rejected),
                   "wire_bytes": wire_bytes}
        if heldout is not None:
            metrics["heldout_correct"] = heldout[0]
        for name, value in metrics.items():
            experiments.append(self.conn, self.job["experiment_id"], "metric",
                               {"step": current.round, "name": name, "value": value})
        return result.round, report_hash, verdict.reason

    def _round_note(self, number, event, reason):
        experiments.append(self.conn, self.job["experiment_id"], "note",
                           {"round": number, "event": event, "reason": reason})

    def finish_round(self, round_: rounds.Round, local_cfg: localrun.LocalConfig) -> rounds.Round:
        """Screen, evaluate and commit a trained round or leave the existing head pinned."""
        if round_.state is not rounds.RoundState.SCREENING:
            raise ValueError("a round must be ready for screening")
        with dstore._atomic(self.conn):
            head_hash = dstore.canonical_head(self.conn, self.manifest.job_id)
            head = checkpoints.load(self.store, head_hash)
            theta = self._tensor(head.state)
            current, screened = self._screen_slots(round_, head_hash, head, theta)
            current, eval1 = self._probe_slots(current, head_hash, head, theta, screened, local_cfg)
            current = self._spot_check(current, head_hash, head, screened, local_cfg)
            event = rounds.RoundEvent(rounds.REv.EVAL1_DONE, self.clock_ms())
            current = rounds.step(current, event, deadline_ms=self.manifest.round_deadline_ms,
                                  min_accept=self.manifest.min_accept, enforce=self.manifest.enforce).round
            eval2 = None
            reason = ""
            if current.state is rounds.RoundState.ABANDONED:
                reason = "too few accepted slots"
                self._round_note(current.round, "abandoned", reason)
            else:
                current, eval2, reason = self._finish_aggregate(current, head_hash, head, theta, screened, local_cfg)
            dstore.upsert_round(self.conn, self.manifest.job_id, head.lineage, current, base_checkpoint=head_hash,
                                at=self.wall(), reason=reason, eval1_report=eval1, eval2_report=eval2)
        return current
