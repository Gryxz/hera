"""Create DACP jobs and dispatch rounds using public artifacts only."""
from __future__ import annotations

import hashlib
import json
import tempfile
from dataclasses import fields, replace
from pathlib import Path
from typing import Mapping, Sequence

from hera.artifacts import index, manifest as trees
from hera.artifacts.store import ArtifactCorrupt
from hera.dacp import checkpoints, labels, records, rounds, seeds, store as dstore, tensorfile
from hera.dhca.dispatch import DispatchError, Job, JobOutcome, new_job_id
from hera.dhca.transfer import TransferError, _LINEAGE_LIMIT
from hera.inference import encode_job_spec, train_spec
from hera.types import Label, RepoClass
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


class RoundDriver:
    """Plan and collect training through the dispatcher, with no local fallback."""

    def __init__(self, conn, store, gateway, dispatcher, job_hash: str, *, clock_ms, wall,
                 backend_for: Mapping[str, str]):
        self.conn, self.store, self.gateway, self.dispatcher = conn, store, gateway, dispatcher
        self.job_hash, self.clock_ms, self.wall = job_hash, clock_ms, wall
        self.backend_for = dict(backend_for)
        self.manifest = records.decode(store.get(job_hash), kind="dacp/job")
        self.job_id = self.manifest.job_id
        job = dstore.get_job(conn, self.job_id)
        if job is None or job["manifest_hash"] != job_hash:
            raise ValueError("the manifest does not name a registered DACP job")
        self.task_id = job["task_id"]
        if (dispatcher.cfg.max_lease_total_ms != self.manifest.round_deadline_ms
                or dispatcher.cfg.max_attempts != 1):
            raise ValueError("the DACP dispatcher needs the round deadline and one lease attempt")
        model = self.manifest.base_model
        self._base_objects = {model, *(e["sha256"] for e in trees.load_tree(store, model))}
        self._preflight: dict[str, records.PreflightReport] = {}
        self._train = None

    def _public_local_label(self, h: str) -> Label:
        row = index.get(self.conn, h)
        label = self.gateway.labels.get(index.label_id(h))
        if (row is None or row["label"] != RepoClass.PUBLIC.value or label is None
                or label.repo_class is not RepoClass.PUBLIC or label.content_hash != h):
            raise labels.LabelRefused("training inputs need a current public label")
        if row["origin"].startswith("worker:"):
            raise labels.LabelRefused("worker outputs are never forwarded in training inputs")
        if label.restricted_findings:
            raise labels.Unsendable(h)
        return label

    def _check_job_provenance(self) -> None:
        # Genesis inputs must not come from a worker, even if a coordinator re-encoded them.
        # Verified checkpoint state produced by the coordinator follows the separate aggregate path.
        m = self.manifest
        pending = [self.job_hash, m.base_model, m.train_set, m.eval_sets, m.heldout_list, m.a_file, m.genesis_state]
        seen: set[str] = set()
        while pending:
            h = pending.pop()
            if h in seen:
                continue
            seen.add(h)
            if len(seen) > _LINEAGE_LIMIT:
                raise labels.LabelRefused("training input lineage is too long to verify")
            for parent in self._public_local_label(h).derived_from:
                if not isinstance(parent, str):
                    raise labels.LabelRefused("training input lineage cannot be verified")
                if parent.startswith("dacp-import:human:"):
                    continue
                if not parent.startswith("artifact:"):
                    raise labels.LabelRefused("training input lineage cannot be verified")
                pending.append(parent.removeprefix("artifact:"))

    def _check_outbound(self, hashes: Sequence[str]) -> None:
        if self._base_objects.intersection(hashes):
            raise labels.LabelRefused("the base model and its members must already be installed on the worker")
        for h in hashes:
            self._public_local_label(h)

    def _tree(self, files: Mapping[str, str]) -> str:
        members = tuple(dict.fromkeys(files.values()))
        self._check_outbound(members)
        for h in members:
            row = index.get(self.conn, h)
            if row["scanned_at"] is None:
                labels.scan(self.conn, self.store, self.gateway, h)
        with tempfile.TemporaryDirectory(prefix="hera-dacp-round-") as tmp:
            for path, h in files.items():
                (Path(tmp) / path).write_bytes(self.store.get(h))
            raw = self.store.get(self.store.put_tree(tmp))
        h = labels.record_public(self.conn, self.store, raw, kind="config",
                                 parents=tuple(map(index.label_id, members)))
        self._check_outbound((h,))
        labels.scan(self.conn, self.store, self.gateway, h)
        return h

    def _train_job(self, worker_id: str, *, entry: str, files: Mapping[str, str], tree_hash: str,
                   wall_s: int, expect_sizes: tuple[int, ...]) -> Job:
        spec = train_spec(base_model=self.manifest.base_model, tree=tree_hash, entry=entry,
                          backend=self.backend_for[worker_id], wall_s=wall_s)
        spec_hash = labels.record_public(self.conn, self.store, encode_job_spec(spec), kind="config",
                                         parents=(index.label_id(tree_hash), index.label_id(self.job_hash)))
        self._check_outbound((spec_hash,))
        labels.scan(self.conn, self.store, self.gateway, spec_hash)
        uploads = tuple(dict.fromkeys((*files.values(), tree_hash)))
        return Job(new_job_id(), self.task_id, spec_hash, uploads=uploads,
                   pin_worker=worker_id, expect_sizes=expect_sizes)

    def _outputs(self, outcome: JobOutcome) -> dict[str, dict]:
        record = outcome.record
        if outcome.state != "ACCEPTED" or not record or record["exit"] != 0 or record["timed_out"]:
            return {}
        return {entry["path"]: entry for entry in trees.load_tree(self.store, record["tree"])}

    def preflight(self, worker_id: str) -> records.PreflightReport | None:
        try:
            self._check_job_provenance()
            if worker_id in self._preflight:
                return self._preflight[worker_id]
            files = {"job.json": self.job_hash, "a.hdt": self.manifest.a_file}
            job = self._train_job(worker_id, entry="preflight", files=files, tree_hash=self._tree(files),
                                  wall_s=600, expect_sizes=(-4096,))
            outcome = self.dispatcher.run_job(job)
            output = self._outputs(outcome).get("out/preflight.json")
            if output is None or output["size"] > 4096:
                return None
            row = index.get(self.conn, output["sha256"])
            if row is None or row["size"] != output["size"]:
                return None
            report = records.decode(self.store.get(output["sha256"]), kind="dacp/preflight")
        except (ArtifactCorrupt, DispatchError, KeyError, OSError, TransferError, ValueError, labels.Unsendable):
            return None
        if report.base_model != self.manifest.base_model or not report.device_ok:
            return None
        self._preflight[worker_id] = report
        return report

    def _shard(self, round_no: int, slot_no: int) -> tuple[str, int]:
        m = self.manifest
        if self._train is None:
            self._train = tensorfile.decode_tokens(self.store.get(m.train_set))[0]["train"]
        positions = seeds.slot_window(bytes.fromhex(m.seed), len(self._train), round=round_no, slot=slot_no,
                                      slots=m.slots, steps_h=m.steps_h, batch=m.batch)
        # HTK1 stores examples in ascending id order. The seed selects exactly which examples are in the shard.
        shard = {"train": tensorfile.select(self._train, sorted(positions))}
        blocked = labels.blocked_by(self.gateway)
        for salt in range(4096):
            data = tensorfile.encode_tokens(shard, salt=salt)
            digest = hashlib.sha256(data).hexdigest()
            if not blocked(json.dumps(digest).encode("ascii")):
                h = labels.record_public(self.conn, self.store, data, kind="dataset",
                                         parents=(index.label_id(self.job_hash), index.label_id(m.train_set)))
                return h, len(positions)
        raise labels.Unsendable(digest)

    def build_slot(self, round_no: int, slot: rounds.Slot, attempt: int,
                   head: records.CheckpointManifest, head_hash: str) -> tuple[Job, str, str]:
        m = self.manifest
        if head.job != self.job_hash or records.record_hash(head) != head_hash:
            raise ValueError("the base checkpoint does not belong to the job or match its hash")
        if self.conn.execute(
                "SELECT 1 FROM dacp_checkpoints WHERE checkpoint_hash=? AND job_id=? AND state_hash=? AND verified=1",
                (head_hash, self.job_id, head.state)).fetchone() is None:
            raise ValueError("the training state must come from a verified checkpoint")
        self._check_job_provenance()
        self._check_outbound((self.job_hash, m.a_file, head.state))
        labels.require_public(self.conn, (head_hash, m.train_set))
        shard, examples = self._shard(round_no, slot.slot)
        spec = records.RoundSpec(job=self.job_hash, base_checkpoint=head_hash, state=head.state, shard=shard,
                                  round=round_no, slot=slot.slot, attempt=attempt, steps_h=m.steps_h,
                                  shard_examples=examples, salt=0)
        parents = tuple(map(index.label_id, (self.job_hash, head_hash, head.state, shard)))
        expected_size = tensorfile.expected_size(tensorfile.layout(self.store.get(head.state)), 0)
        start_salt = 0
        for _ in range(64):
            spec_hash, spec = labels.put_record(self.conn, self.store, self.gateway, spec, kind="config",
                                                parents=parents, start_salt=start_salt)
            files = {"job.json": self.job_hash, "round.json": spec_hash, "state.hdt": head.state,
                     "a.hdt": m.a_file, "shard.tok": shard}
            try:
                tree_hash = self._tree(files)
            except labels.Unsendable as exc:
                if exc.content_hash in files.values():
                    raise                         # changing the round record cannot clean another member
                start_salt = spec.salt + 1
                if start_salt == 4096:
                    raise
                last_refusal = exc
                continue
            job = self._train_job(slot.worker_id, entry="train", files=files, tree_hash=tree_hash,
                                  wall_s=(m.round_deadline_ms + 999) // 1000,
                                  expect_sizes=(expected_size, -4096))
            return job, spec_hash, tree_hash
        raise last_refusal

    def _delivered(self, outcome: JobOutcome, expected_size: int) -> dict:
        try:
            outputs = self._outputs(outcome)
            delta, receipt = outputs["out/delta.hdt"], outputs["out/receipt.json"]
            if delta["size"] != expected_size or receipt["size"] > 4096:
                return {}
            for entry in (delta, receipt):
                h = entry["sha256"]
                row = index.get(self.conn, h)
                if row is None or row["size"] != entry["size"] or not self.store.has(h):
                    return {}
        except (ArtifactCorrupt, KeyError, OSError, ValueError):
            return {}
        return {"delta_hash": delta["sha256"], "receipt_hash": receipt["sha256"], "delta_bytes": delta["size"]}

    def _failed_lease_status(self, result: JobOutcome) -> str:
        if result.state == "BLOCKED":
            return "blocked"
        # The dispatcher's one-attempt lease reaches FAILED after EXPIRED, but the expiry remains in its log.
        expired = self.conn.execute(
            "SELECT 1 FROM task_events WHERE task_id=? AND kind='lease_expired' "
            "AND json_extract(detail_json, '$.job_id')=? AND json_extract(detail_json, '$.epoch')=?",
            (self.task_id, result.job_id, result.epoch)).fetchone()
        return "expired" if expired else "failed"

    def run_training(self, round_no: int) -> rounds.Round:
        m = self.manifest
        head_hash = dstore.canonical_head(self.conn, self.job_id)
        if head_hash is None:
            raise ValueError("the job has no verified checkpoint")
        head = checkpoints.load(self.store, head_hash)
        lineage = self.conn.execute("SELECT lineage FROM dacp_checkpoints WHERE checkpoint_hash=?",
                                    (head_hash,)).fetchone()[0]
        if dstore.load_round(self.conn, self.job_id, lineage, round_no) is not None:
            raise ValueError("this DACP round already exists")
        participants = set(dstore.get_job(self.conn, self.job_id)["participants"])
        workers = [r[0] for r in self.conn.execute("SELECT worker_id FROM workers WHERE enabled=1 ORDER BY worker_id")
                   if r[0] in participants and self.preflight(r[0]) is not None]

        round_ = rounds.Round(round_no, rounds.RoundState.PLANNED,
                              tuple(rounds.Slot(i, rounds.SlotState.OPEN) for i in range(m.slots)))
        active = {}

        def save() -> None:
            dstore.upsert_round(self.conn, self.job_id, lineage, round_, base_checkpoint=head_hash, at=self.wall())

        def feed(kind, **kwargs) -> tuple[str, ...]:
            nonlocal round_
            event = rounds.RoundEvent(kind, self.clock_ms(), **kwargs)
            step = rounds.step(round_, event, deadline_ms=m.round_deadline_ms,
                               min_accept=m.min_accept, enforce=m.enforce)
            round_ = step.round
            return step.actions

        save()
        feed(rounds.REv.START)
        save()
        try:
            while round_.state is rounds.RoundState.TRAINING:
                if self.clock_ms() >= round_.deadline_ms:
                    feed(rounds.REv.TICK)
                    save()
                    break
                held = {s.worker_id for s in round_.slots
                        if s.state in (rounds.SlotState.LEASED, rounds.SlotState.DELIVERED)}
                for slot in round_.slots:
                    if slot.state is not rounds.SlotState.OPEN or self.clock_ms() >= round_.deadline_ms:
                        continue
                    worker = next((w for w in workers if w not in held and w not in slot.excluded), None)
                    if worker is None:
                        continue
                    job, spec, _ = self.build_slot(round_no, replace(slot, worker_id=worker), slot.attempt,
                                                   head, head_hash)
                    if self.clock_ms() >= round_.deadline_ms:
                        break
                    actions = feed(rounds.REv.ASSIGN, slot=slot.slot, worker_id=worker, lease_job_id=job.job_id)
                    with dstore._atomic(self.conn):
                        save()
                        dstore.upsert_slot(self.conn, self.job_id, lineage, round_no, round_.slots[slot.slot],
                                           round_spec=spec)
                    if "dispatch" in actions:
                        active[slot.slot] = (job, self.dispatcher.start(job))
                    held.add(worker)

                next_step = round_.deadline_ms
                progressed = False
                for slot_no, (job, run) in sorted(active.items()):
                    if self.clock_ms() >= round_.deadline_ms:
                        break
                    result = self.dispatcher.advance(run)
                    if self.clock_ms() >= round_.deadline_ms:
                        break
                    if isinstance(result, int):
                        next_step = min(next_step, self.clock_ms() + result)
                        continue
                    del active[slot_no]
                    delivery = self._delivered(result, job.expect_sizes[0])
                    status = "accepted" if delivery else self._failed_lease_status(result)
                    feed(rounds.REv.LEASE_ENDED, slot=slot_no, lease_job_id=job.job_id, status=status)
                    save()
                    if delivery:
                        feed(rounds.REv.DELIVERED, slot=slot_no)
                        with dstore._atomic(self.conn):
                            save()
                            dstore.upsert_slot(self.conn, self.job_id, lineage, round_no, round_.slots[slot_no],
                                               **delivery)
                    progressed = True
                if not progressed and round_.state is rounds.RoundState.TRAINING:
                    wait = next_step - self.clock_ms()
                    if wait > 0:
                        self.dispatcher.sleep(wait / 1000)
        finally:
            for _, run in active.values():
                self.dispatcher.censor(run)
        return round_
