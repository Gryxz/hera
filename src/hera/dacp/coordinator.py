"""Create DACP jobs and dispatch rounds using public artifacts only."""
from __future__ import annotations

import hashlib
import json
import math
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, fields, replace
from pathlib import Path
from sqlite3 import Row
from typing import Mapping, Sequence

from hera import compat, paths
from hera.artifacts import index, manifest as trees
from hera.artifacts.store import ArtifactCorrupt, LocalArtifactStore
from hera.dacp import aggregate, checkpoints, gate, labels, localrun, mirror, records, rounds, seeds, tensorfile, verify
from hera.dacp import store as dstore
from hera.dhca import reliability
from hera.dhca.dispatch import DispatchError, Job, JobOutcome, new_job_id, parse_record
from hera.dhca.transfer import TransferError, _LINEAGE_LIMIT
from hera.inference import TRAIN_BACKENDS, encode_job_spec, train_spec
from hera.types import Label, RepoClass
from hera.experiments import read as experiment_read
from hera.experiments import records as experiment_records
from hera.experiments import store as experiment_store


_DERIVED_FIELDS = {
    "job_id", "coordinator_id", "seed", "base_model", "train_set", "eval_sets", "heldout_list",
    "a_file", "genesis_state", "n_tensors", "n_params", "salt",
}


def local_head(conn, job_id: str) -> tuple[str | None, int | None]:
    """Return a validated local rollback head and lineage, or the verified canonical head."""
    job = dstore.get_job(conn, job_id)
    if job is None:
        raise ValueError("unknown DACP job")
    if not experiment_store.verify(conn)[0]:
        raise ValueError("experiment ledger integrity check failed")
    row = conn.execute(
        "SELECT payload_json FROM experiment_events WHERE experiment_id=? AND type='note' "
        "AND json_extract(payload_json,'$.event')='manual_rollback' ORDER BY seq DESC LIMIT 1",
        (job["experiment_id"],)).fetchone()
    if row is None:
        return dstore.canonical_head(conn, job_id), None
    payload = json.loads(row[0])
    head_hash, lineage = payload.get("checkpoint"), payload.get("lineage")
    cp = conn.execute("SELECT lineage,verified FROM dacp_checkpoints WHERE checkpoint_hash=? AND job_id=?",
                      (head_hash, job_id)).fetchone()
    pins = [h for (h,) in conn.execute("SELECT hash FROM artifact_pins WHERE name=?",
                                       (f"dacp:{job_id}:head",))]
    actor = payload.get("by")
    if (not isinstance(head_hash, str) or type(lineage) is not int or lineage < 1 or cp is None
            or not cp["verified"] or cp["lineage"] >= lineage
            or not isinstance(actor, str) or not actor.startswith("human:")
            or not actor[6:].strip() or len(pins) != 1):
        raise ValueError("manual rollback record does not match a verified pinned checkpoint")
    pinned_head = current = pins[0]
    seen = set()
    for _ in range(checkpoints.MAX_CHAIN):
        if current == head_hash:
            return pinned_head, lineage
        if current in seen:
            break
        seen.add(current)
        row = conn.execute("SELECT predecessor,lineage,verified FROM dacp_checkpoints "
                           "WHERE checkpoint_hash=? AND job_id=?", (current, job_id)).fetchone()
        if row is None or not row["verified"] or row["lineage"] != lineage or row["predecessor"] is None:
            break
        current = row["predecessor"]
    raise ValueError("pinned head is not a verified descendant of the manual rollback checkpoint")


_INPUT_LINKS = (("eval-sets", "eval_sets"), ("lora-a", "a_file"))   # the link names of mirror._publish


def _link_job_inputs(conn, store, experiment_id: str, manifest) -> None:
    """Root the job inputs that are not table columns as experiment `input` links, which gc keeps. An input whose
    index row or object is already gone is refused by hash and never re-created; a link that exists is kept."""
    linked = {(row["name"], row["hash"]) for row in experiment_store.links(conn, experiment_id, "input")}
    for name, field in _INPUT_LINKS:
        h = getattr(manifest, field)
        if index.get(conn, h) is None or not store.has(h):
            raise ValueError(f"the job input {h} ({name}) is no longer stored and cannot be re-created")
        if (name, h) not in linked:
            experiment_store.link(conn, experiment_id, "input", name, h)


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


def _dataset_rows(path: Path) -> list[dict]:
    rows = []
    seen = set()
    with path.open(encoding="utf-8") as source:
        for line in source:
            row = json.loads(line)
            if (type(row) is not dict or set(row) != {"id", "text", "label"}
                    or type(row["id"]) is not int or not 0 <= row["id"] < 2**32
                    or row["id"] in seen or type(row["text"]) is not str or type(row["label"]) is not str):
                raise ValueError("invalid or duplicate dataset row")
            seen.add(row["id"])
            rows.append(row)
    return rows


def build_dataset(conn, store, *, source: Path, template: Path, classes: Path, model: str, backend: str,
                  heldout_n: int, probe_n: int, canary_n: int, regress_source: Path, regress_n: int,
                  seed: bytes, declared_public_by: str) -> dict:
    """Prepare dataset artifacts with the tokenizer confined to the local trainer sandbox."""
    if backend not in TRAIN_BACKENDS or not seed:
        raise ValueError("invalid dataset backend or seed")
    names = classes.read_text(encoding="utf-8").splitlines()
    prompt = template.read_text(encoding="utf-8")
    if (not 2 <= len(names) <= 64 or any(not name.strip() for name in names) or len(set(names)) != len(names)
            or prompt.count("{text}") != 1):
        raise ValueError("invalid label list or template")
    class_ids = {name: i for i, name in enumerate(names)}
    main, regress = _dataset_rows(source), _dataset_rows(regress_source)
    if (min(heldout_n, probe_n, canary_n, regress_n) < 0
            or heldout_n + probe_n + canary_n > len(main) or regress_n > len(regress)):
        raise ValueError("invalid dataset split counts")
    if any(row["label"] not in class_ids for row in main):
        raise ValueError("unknown class in dataset")
    order = seeds.order(seed, 0, len(main))
    probe_end = heldout_n + probe_n
    canary_end = probe_end + canary_n
    split = {
        "heldout": [main[i] for i in order[:heldout_n]],
        "probe": [main[i] for i in order[heldout_n:probe_end]],
        "canary": [main[i] for i in order[probe_end:canary_end]],
        "train": [main[i] for i in order[canary_end:]],
        "regress": [regress[i] for i in seeds.order(seed, 1, len(regress))[:regress_n]],
    }
    request = {}
    for name, rows in split.items():
        request[name] = []
        for row in sorted(rows, key=lambda row: row["id"]):
            label = 0 if name == "regress" else class_ids[row["label"]]
            if name == "canary":
                label = (label + 1) % len(names)
            request[name].append({"id": row["id"], "set": name, "label": label,
                                  "text": prompt.replace("{text}", row["text"])})
    request["labels"] = [{"id": i, "set": "labels", "label": i, "text": name}
                         for i, name in enumerate(names)]

    labels.require_public(conn, [model])
    labels.require_public(conn, [entry["sha256"] for entry in trees.load_tree(store, model)])
    with tempfile.TemporaryDirectory(prefix="hera-dacp-data-") as work:
        directory = Path(work)
        inputs = directory / "inputs"
        inputs.mkdir()
        with (inputs / "texts.jsonl").open("w", encoding="utf-8") as texts:
            for rows in request.values():
                for row in rows:
                    texts.write(json.dumps(row) + "\n")
        objects = LocalArtifactStore(directory / "objects")
        tree = objects.put_tree(inputs)
        model_dir = directory / "model"
        store.materialize(model, model_dir)
        cfg = localrun.LocalConfig(backend, None, str(model_dir))
        result = localrun.run_entry(objects, "tokenize", tree, cfg, work_root=directory, dataset_build=True)

    expected_files = {"out/tokens.tok", "out/label-tokens.json"}
    if result["exit"] != 0 or result["timed_out"] or set(result["files"]) != expected_files:
        raise localrun.LocalRunError("dataset tokenization failed")
    tokens, _ = tensorfile.decode_tokens(result["files"]["out/tokens.tok"])
    label_ids = json.loads(result["files"]["out/label-tokens.json"])
    if (type(label_ids) is not list or len(label_ids) != len(names)
            or any(type(token) is not int or not 0 <= token < 2**32 for token in label_ids)
            or len(set(label_ids)) != len(label_ids)):
        raise localrun.LocalRunError("invalid or duplicate label token IDs")
    if set(tokens) != {name for name in split if request[name]}:
        raise localrun.LocalRunError("tokenized dataset sets differ from the request")
    for name in split:
        if [(ex.id, ex.label) for ex in tokens.get(name, ())] != [
                (row["id"], row["label"]) for row in request[name]]:
            raise localrun.LocalRunError("tokenized dataset IDs or labels differ from the request")

    train_data = tensorfile.encode_tokens({"train": tokens.get("train", ())})
    eval_data = tensorfile.encode_tokens({name: tokens.get(name, ()) for name in split if name != "train"})
    heldout_data = json.dumps({"format": experiment_read.HELDOUT_FORMAT,
                              "tasks": sorted(str(ex.id) for ex in tokens.get("heldout", ()))},
                             sort_keys=True, separators=(",", ":")).encode("ascii")
    with dstore._atomic(conn):
        hashes = {}
        for name, data in (("train_set", train_data), ("eval_sets", eval_data), ("heldout_list", heldout_data)):
            hashes[name] = store.put(data)
            labels.record_root(conn, store, hashes[name], kind="dataset", declared_public_by=declared_public_by)
    return {**hashes, "label_ids": label_ids}


def create_job(conn, store, gateway, *, base_model: str, train_set: str, eval_sets: str, heldout_list: str,
               b_layout: Sequence[tuple[str, tuple[int, int]]],
               a_layout: Sequence[tuple[str, tuple[int, int]]], params: Mapping[str, object],
               coordinator_id: str, participants: Sequence[str], mirrors: Sequence[str], target: str,
               code_commit: str, seed_hex: str, job_id: str, spot_key_hex: str, at: float) -> str:
    """Validate the inputs and atomically write the manifest, experiment, job and genesis checkpoint."""
    supplied = _manifest_params(params)
    with dstore._atomic(conn):
        if not math.isfinite(at):
            raise ValueError("at must be finite")
        for layout in (a_layout, b_layout):
            if len({name for name, _ in layout}) != len(layout):
                raise ValueError("duplicate tensor name in layout")
            if tensorfile.expected_size(tuple(sorted(layout)), salt=0) > tensorfile.MAX_BYTES:
                raise ValueError("tensor layout exceeds the file size limit")
        if any(not name.endswith(".b") for name, _ in b_layout):
            raise ValueError("state tensor name must end in .b")
        # Each round commits one bundle: one tensor file with a delta per accepted slot, under the same caps as a
        # state. So the largest one (every slot accepted) must fit too; a salt search may reach 4095, the longest
        # header.
        try:
            bundle_fits = tensorfile.expected_size(checkpoints.bundle_layout(b_layout, supplied["slots"]),
                                                   salt=4095) <= tensorfile.MAX_BYTES
        except tensorfile.TensorFileError:      # too many tensors, or a name too long with its slot prefix
            bundle_fits = False
        if not bundle_fits:
            raise ValueError("a round's bundle of one delta per slot exceeds the tensor file limits")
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
        # An eval report carries one held-out flag per item, at most HELDOUT_MAX of them, so a larger set could
        # never finish a held-out round or the final gate.
        if len(eval_tokens["heldout"]) > records.HELDOUT_MAX:
            raise ValueError(f"the held-out set has more than the {records.HELDOUT_MAX} items an evaluation report "
                             "can hold")

        parents = [index.label_id(content_hash)
                   for content_hash in (base_model, train_set, eval_sets, heldout_list)]
        a_file = labels.put_tensors(conn, store, gateway, seeds.make_a(bytes.fromhex(seed_hex), a_layout),
                                    kind="config", parents=parents)
        # T37: each job gets its own genesis object, at the first salt no indexed object has.
        genesis_state = labels.put_tensors(conn, store, gateway, tensorfile.zeros_like(b_layout),
                                           kind="checkpoint", parents=parents, fresh=True, reuse=False)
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
        _link_job_inputs(conn, store, experiment_id, manifest)
        dstore.insert_job(conn, job_id=job_id, manifest_hash=manifest_hash, experiment_id=experiment_id,
                          task_id="dacp-" + job_id, spot_key=spot_key_hex, participants=participants,
                          mirrors=mirrors, status="created", at=at)
        checkpoints.move_head_pin(conn, job_id, genesis, at=at)
    return manifest_hash


@dataclass(frozen=True)
class _Delivery:
    verdict: verify.Verdict
    lease: Row | None
    attributed_output: str | None = None
    delta: tensorfile.Tensors | None = None
    steps_done: int = 0
    wall_ms: int = 0


@dataclass
class _RoundTiming:
    scan_ms: int = 0
    verify_ms: int = 0

    def add_scan(self, elapsed: int) -> None:
        self.scan_ms += elapsed


class RoundDriver:
    """Dispatch training and finish rounds with the coordinator's evaluator."""

    def __init__(self, conn, store, gateway, dispatcher, job_hash: str, *, clock_ms, wall,
                 backend_for: Mapping[str, str], sleep=None):
        self.conn, self.store, self.gateway, self.dispatcher = conn, store, gateway, dispatcher
        self.job_hash, self.clock_ms, self.wall = job_hash, clock_ms, wall
        self.backend_for = dict(backend_for)
        self.sleep = dispatcher.sleep if sleep is None else sleep
        self._timing = None
        self.manifest = records.decode(store.get(job_hash), kind="dacp/job")
        self.job_id = self.manifest.job_id
        job = dstore.get_job(conn, self.job_id)
        if job is None or job["manifest_hash"] != job_hash:
            raise ValueError("the manifest does not name a registered DACP job")
        _head_hash, manual_lineage = local_head(conn, self.job_id)
        self._manual_lineage = manual_lineage or 0
        self.task_id = job["task_id"]
        self.experiment_id = job["experiment_id"]
        handover = mirror.local_handover(conn, store, gateway, job, self.manifest)
        self.coordinator_id = self.manifest.coordinator_id if handover is None else handover.to_coordinator
        self._takeover_lineage = 0 if handover is None else handover.lineage
        if (dispatcher.cfg.max_lease_total_ms != self.manifest.round_deadline_ms
                or dispatcher.cfg.max_attempts != 1):
            raise ValueError("the DACP dispatcher needs the round deadline and one lease attempt")
        model = self.manifest.base_model
        self._base_objects = {model, *(e["sha256"] for e in trees.load_tree(store, model))}
        self._preflight: dict[str, records.PreflightReport] = {}
        self._train = None
        self._genesis_regress_e6: dict[localrun.LocalConfig, int] = {}

    def _lineage(self, head: records.CheckpointManifest) -> int:
        return max(head.lineage, self._takeover_lineage, self._manual_lineage)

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

    def _slot_files(self, round_spec_hash: str, spec: records.RoundSpec) -> dict[str, str]:
        return {"job.json": self.job_hash, "round.json": round_spec_hash, "state.hdt": spec.state,
                "a.hdt": self.manifest.a_file, "shard.tok": spec.shard}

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
            files = self._slot_files(spec_hash, spec)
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

    def _remember_slot_job(self, job: Job) -> None:
        # The run lock disappears on a crash. Keep both restart inputs rooted during any offline GC.
        for h in (job.spec_hash, job.uploads[-1]):
            index.pin(self.conn, h, f"dacp-lease:{job.job_id}", actor="rule:dacp-lease")
        detail = json.dumps({"job_id": job.job_id, "spec_hash": job.spec_hash}, sort_keys=True, separators=(",", ":"))
        self.conn.execute(
            "INSERT INTO task_events(task_id,seq,at,kind,detail_json) "
            "SELECT ?,COALESCE(MAX(seq),0)+1,?,'dacp_slot_job',? FROM task_events WHERE task_id=?",
            (self.task_id, self.wall(), detail, self.task_id))

    def _reload_slot_job(self, round_: rounds.Round, slot: rounds.Slot, lineage: int,
                         head: records.CheckpointManifest, head_hash: str) -> Job:
        saved = self.conn.execute(
            "SELECT round_spec FROM dacp_slots WHERE job_id=? AND lineage=? AND round=? AND slot=? AND attempt=?",
            (self.job_id, lineage, round_.round, slot.slot, slot.attempt)).fetchone()
        spec_hash = saved[0]
        spec = records.decode(self.store.get(spec_hash), kind="dacp/round")
        m = self.manifest
        if (spec.job, spec.base_checkpoint, spec.state, spec.round, spec.slot, spec.attempt, spec.steps_h) != (
                self.job_hash, head_hash, head.state, round_.round, slot.slot, slot.attempt - 1, m.steps_h):
            raise ValueError("the saved slot does not match the round and checkpoint")
        bound = self.conn.execute(
            "SELECT json_extract(detail_json,'$.spec_hash') FROM task_events WHERE task_id=? "
            "AND kind='dacp_slot_job' AND json_extract(detail_json,'$.job_id')=?",
            (self.task_id, slot.lease_job_id)).fetchall()
        owner = self.conn.execute(
            "SELECT task_id, worker_id FROM job_leases WHERE job_id=?", (slot.lease_job_id,)).fetchone()
        if owner is not None and (owner["task_id"] != self.task_id or owner["worker_id"] not in (None, slot.worker_id)):
            raise ValueError("the saved lease does not belong to the slot")
        files = self._slot_files(spec_hash, spec)
        tree_hash = self._saved_slot_tree(spec_hash)
        wall_s = (m.round_deadline_ms + 999) // 1000
        indexed = []
        for backend in TRAIN_BACKENDS:
            raw = encode_job_spec(train_spec(base_model=m.base_model, tree=tree_hash, entry="train",
                                             backend=backend, wall_s=wall_s))
            candidate = hashlib.sha256(raw).hexdigest()
            if (not bound or [row[0] for row in bound] == [candidate]) and index.get(self.conn, candidate) is not None:
                indexed.append((candidate, raw))
        if len(indexed) != 1:
            raise ValueError("the saved lease does not have one matching training specification")
        dispatch_spec, raw = indexed[0]
        if self.store.get(dispatch_spec) != raw:
            raise ValueError("the saved training specification changed")
        self._check_job_provenance()
        uploads = tuple(dict.fromkeys((*files.values(), tree_hash)))
        self._check_outbound((*uploads, dispatch_spec))
        size = tensorfile.expected_size(tensorfile.layout(self.store.get(spec.state)), 0)
        job = Job(slot.lease_job_id, self.task_id, dispatch_spec, uploads=uploads,
                  pin_worker=slot.worker_id, expect_sizes=(size, -4096))
        if not bound:
            with dstore._atomic(self.conn):
                self._remember_slot_job(job)
        return job

    @contextmanager
    def _measure_round(self):
        timing = _RoundTiming()
        previous = self._timing
        self._timing = timing
        try:
            with labels.measure_scans(self.clock_ms, timing.add_scan):
                yield timing
        finally:
            self._timing = previous

    def _verify_operation(self, operation, *args, **kwargs):
        timing = self._timing
        if timing is None:
            return operation(*args, **kwargs)
        start = self.clock_ms()
        try:
            return operation(*args, **kwargs)
        finally:
            timing.verify_ms += max(0, self.clock_ms() - start)

    def _add_metric(self, no: int, name: str, value: int) -> None:
        experiment_store.append(self.conn, self.experiment_id, "metric", {"step": no, "name": name, "value": value})

    def run_training(self, round_no: int) -> rounds.Round:
        m = self.manifest
        head_hash, _ = local_head(self.conn, self.job_id)
        if head_hash is None:
            raise ValueError("the job has no verified checkpoint")
        head = checkpoints.load(self.store, head_hash)
        lineage = self._lineage(head)
        round_ = dstore.load_round(self.conn, self.job_id, lineage, round_no)
        if round_ is not None:
            saved_head = self.conn.execute(
                "SELECT base_checkpoint FROM dacp_rounds WHERE job_id=? AND lineage=? AND round=?",
                (self.job_id, lineage, round_no)).fetchone()[0]
            if saved_head != head_hash or round_.state not in (rounds.RoundState.PLANNED,
                                                               rounds.RoundState.TRAINING):
                raise ValueError("the saved round cannot resume training from this head")
        participants = set(dstore.get_job(self.conn, self.job_id)["participants"])
        workers = [r[0] for r in self.conn.execute("SELECT worker_id FROM workers WHERE enabled=1 ORDER BY worker_id")
                   if r[0] in participants]
        leased = [s for s in round_.slots if s.state is rounds.SlotState.LEASED] if round_ else []
        defer_preflight = bool(leased)
        if not defer_preflight:
            workers = [w for w in workers if self.preflight(w) is not None]

        if round_ is None:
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

        if round_.state is rounds.RoundState.PLANNED:
            save()
            feed(rounds.REv.START)
        else:
            actions = feed(rounds.REv.RESTART)
            if actions != ("reload_lease",) * len(leased):
                raise ValueError("the saved round has inconsistent restart actions")
            for slot in leased:
                job = self._reload_slot_job(round_, slot, lineage, head, head_hash)
                active[slot.slot] = (job, self.dispatcher.start(job))
        save()
        while round_.state is rounds.RoundState.TRAINING:
            if self.clock_ms() >= round_.deadline_ms:
                feed(rounds.REv.TICK)
                save()
                break
            held = {s.worker_id for s in round_.slots
                    if s.state in (rounds.SlotState.LEASED, rounds.SlotState.DELIVERED)}
            # Poll restored leases before any unrelated preflight can consume their fresh deadlines.
            if defer_preflight and not active:
                workers = [w for w in workers if w in held or self.preflight(w) is not None]
                defer_preflight = False
            for slot in (() if defer_preflight else round_.slots):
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
                    self._remember_slot_job(job)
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
                    self.sleep(wait / 1000)
        # On a deadline, release leases. An interrupted process leaves them recoverable.
        for _, run in active.values():
            self.dispatcher.censor(run)
        return round_

    def _accepted_lease(self, slot: rounds.Slot) -> Row | None:
        return self.conn.execute(
            "SELECT l.epoch, l.attempt_no, l.granted_at, r.accepted_at, r.output_manifest_hash "
            "FROM job_leases l JOIN job_results r ON r.job_id=l.job_id AND r.epoch=l.epoch "
            "WHERE l.job_id=? AND l.task_id=? AND l.worker_id=? AND l.state='ACCEPTED'",
            (slot.lease_job_id, self.task_id, slot.worker_id)).fetchone()

    def _screen_delivery(self, slot: rounds.Slot, row: Row, round_no: int, head_hash: str, state_hash: str,
                         layout: Sequence[tuple], expected_size: int) -> _Delivery:
        refused = verify.Verdict(False, "receipt")
        lease = self._accepted_lease(slot)
        if lease is None:
            return _Delivery(refused, None)

        # The dispatcher anchors the claimed output tree to this worker's accepted lease and epoch.
        # A slot row or a receipt on its own is insufficient to attribute the output.
        delta_hash, receipt_hash = row["delta_hash"], row["receipt_hash"]
        try:
            record = parse_record(self.store.get(lease["output_manifest_hash"]))
            if record["exit"] != 0 or record["timed_out"]:
                return _Delivery(refused, None)
            outputs = {e["path"]: e for e in trees.load_tree(self.store, record["tree"])}
            if (outputs["out/delta.hdt"]["sha256"] != delta_hash
                    or outputs["out/receipt.json"]["sha256"] != receipt_hash
                    or outputs["round.json"]["sha256"] != row["round_spec"]):
                return _Delivery(refused, None)
            spec = records.decode(self.store.get(row["round_spec"]), kind="dacp/round")
            if (spec.job, spec.base_checkpoint, spec.state, spec.round, spec.slot, spec.attempt, spec.steps_h) != (
                    self.job_hash, head_hash, state_hash, round_no, slot.slot, slot.attempt - 1,
                    self.manifest.steps_h):
                return _Delivery(refused, None)
            delta_bytes = self.store.get(delta_hash)
            receipt_bytes = self.store.get(receipt_hash)
            if (len(delta_bytes) != outputs["out/delta.hdt"]["size"]
                    or len(receipt_bytes) != outputs["out/receipt.json"]["size"]):
                return _Delivery(refused, None)
        except (ArtifactCorrupt, KeyError, OSError, TypeError, ValueError):
            return _Delivery(refused, None)

        verdict = verify.screen(delta_bytes, receipt_bytes, round_spec_hash=row["round_spec"], round_spec=spec,
                                manifest=self.manifest, layout_=layout, expected_size=expected_size)
        receipt_row = index.get(self.conn, receipt_hash)
        origin = f"worker:{slot.worker_id}"
        receipt_matches = verdict.ok or (verdict.reason != "receipt" and verify._receipt_ok(
            receipt_bytes, delta_bytes, row["round_spec"], spec, self.manifest))
        if (receipt_row is None or receipt_row["kind"] != "worker-output" or receipt_row["origin"] != origin
                or not receipt_matches):
            # Keep a structural screen rejection such as non-finite data, while withholding attribution.
            return _Delivery(refused if verdict.ok else verdict, lease)
        delta_row = index.get(self.conn, delta_hash)
        if delta_row is None:
            return _Delivery(refused, lease)
        # Identical bytes have one immutable origin. In that case the worker's distinct
        # receipt attests delivery of the shared delta without transferring its ownership.
        output = (delta_hash if delta_row["kind"] == "worker-output" and delta_row["origin"] == origin
                  else receipt_hash)
        if not verdict.ok:
            return _Delivery(verdict, lease, output)
        receipt = records.decode(receipt_bytes, kind="dacp/receipt")
        return _Delivery(verdict, lease, output, tensorfile.decode(delta_bytes)[0],
                         receipt.steps_done, receipt.wall_ms)

    def _fault(self, slot: rounds.Slot, lease: Row | None) -> None:
        if lease is None:
            return
        exists = self.conn.execute(
            "SELECT 1 FROM task_events WHERE task_id=? AND kind=? AND json_extract(detail_json,'$.job_id')=? "
            "AND json_extract(detail_json,'$.epoch')=? AND json_extract(detail_json,'$.worker_id')=? "
            "AND json_extract(detail_json,'$.outcome')=?",
            (self.task_id, reliability.OUTCOME_KIND, slot.lease_job_id, lease["epoch"],
             slot.worker_id, reliability.FAULT)).fetchone()
        if exists is None:
            reliability.record_outcome(
                self.conn, task_id=self.task_id, job_id=slot.lease_job_id, epoch=lease["epoch"],
                worker_id=slot.worker_id, attempt=lease["attempt_no"], outcome=reliability.FAULT, at=self.wall())

    def _saved_slot_tree(self, round_spec_hash: str) -> str:
        """Find the original input tree in the local store using the persisted round spec."""
        spec = records.decode(self.store.get(round_spec_hash), kind="dacp/round")
        entries = []
        for path, h in self._slot_files(round_spec_hash, spec).items():
            row = index.get(self.conn, h)
            if row is None:
                raise localrun.LocalRunError("a stored input file is unindexed")
            entries.append({"path": path, "sha256": h, "size": row["size"]})
        tree = trees.encode_manifest(entries)
        tree_hash = hashlib.sha256(tree).hexdigest()
        if self.store.get(tree_hash) != tree:
            raise localrun.LocalRunError("the stored input tree does not match its round")
        return tree_hash

    def _measure_spot(self, *, slot: int, lineage: int, round_no: int, round_spec_hash: str, state_hash: str,
                      worker_delta: tensorfile.Tensors, layout, local_cfg: localrun.LocalConfig,
                      work_root: str) -> tuple[verify.Verdict, str, tensorfile.Tensors] | None:
        saved = self.conn.execute(
            "SELECT slot,evaluator_delta,rel_l2_e6,verdict FROM dacp_spot_checks "
            "WHERE job_id=? AND lineage=? AND round=?", (self.job_id, lineage, round_no)).fetchone()
        if saved is not None:
            if saved["slot"] != slot:
                raise ValueError("the saved spot check does not match the recovered draw")
            if saved["verdict"] == "unavailable":
                return None
            evaluator_hash = saved["evaluator_delta"]
            raw = self.store.get(evaluator_hash)
            evaluator_delta, _ = tensorfile.decode(raw)
            if tensorfile.layout(raw) != layout or not all(math.isfinite(x) for x in tensorfile.flat(evaluator_delta)):
                raise ValueError("the saved spot delta has an invalid layout or values")
            verdict, rel_l2_e6 = verify.spot_verdict(worker_delta, evaluator_delta, self.manifest)
            if (rel_l2_e6, "ok" if verdict.ok else verdict.reason) != (saved["rel_l2_e6"], saved["verdict"]):
                raise ValueError("the saved spot verdict does not match its measured delta")
            return verdict, evaluator_hash, evaluator_delta
        try:
            tree_hash = self._saved_slot_tree(round_spec_hash)
            raw = self._verify_operation(localrun.recompute_slot, self.conn, self.store, self.gateway,
                                         tree_hash, local_cfg, work_root=work_root)
            evaluator_delta, _ = tensorfile.decode(raw)
            if tensorfile.layout(raw) != layout or not all(math.isfinite(x) for x in tensorfile.flat(evaluator_delta)):
                raise localrun.LocalRunError("local recomputation did not produce a usable delta")
        except (ArtifactCorrupt, KeyError, OSError, ValueError):
            dstore.insert_spot_check(self.conn, self.job_id, lineage, round_no, slot, None, None, "unavailable")
            return None
        evaluator_hash = labels.record_public(
            self.conn, self.store, raw, kind="checkpoint",
            parents=[index.label_id(round_spec_hash), index.label_id(state_hash)])
        verdict, rel_l2_e6 = verify.spot_verdict(worker_delta, evaluator_delta, self.manifest)
        dstore.insert_spot_check(self.conn, self.job_id, lineage, round_no, slot, evaluator_hash, rel_l2_e6,
                                 "ok" if verdict.ok else verdict.reason)
        return verdict, evaluator_hash, evaluator_delta

    def _round_metrics(self, round_: rounds.Round, score: records.CandidateScore, wire_bytes: int,
                       *, heldout: bool) -> None:
        metrics = {"probe_loss_e6": score.probe_loss_e6, "accepted": len(rounds.accepted(round_)),
                   "rejected": sum(s.state is rounds.SlotState.REJECTED for s in round_.slots),
                   "wire_bytes": wire_bytes}
        if heldout:
            metrics["heldout_correct"] = score.heldout_correct
            metrics["heldout_n"] = score.heldout_n
        for name, value in metrics.items():
            experiment_store.append(self.conn, self.experiment_id, "metric",
                                    {"step": round_.round, "name": name, "value": value})

    def finish_round(self, round_: rounds.Round, local_cfg: localrun.LocalConfig) -> rounds.Round:
        """Screen, evaluate and commit a delivered round or leave the previous head intact."""
        with dstore._atomic(self.conn), tempfile.TemporaryDirectory(prefix="hera-dacp-eval-round-") as work_root:
            result = self._finish_round(round_, local_cfg, work_root=work_root)
        # A released savepoint may still belong to a caller's transaction. Never send artifacts until
        # the terminal round, checkpoint row and immutable experiment event are committed together.
        if result.state is not rounds.RoundState.COMMITTED or self.conn.in_transaction:
            return result
        checkpoint_hash = None
        for event in experiment_store.events(self.conn, self.experiment_id):
            if event["type"] == "checkpoint":
                payload = json.loads(event["payload_json"])
                if payload.get("round") == result.round:
                    checkpoint_hash = payload.get("hash")
        current_head, _ = local_head(self.conn, self.job_id)
        if checkpoint_hash is None or current_head != checkpoint_hash:
            return result
        checkpoint_row = self.conn.execute(
            "SELECT lineage,round,verified,origin FROM dacp_checkpoints WHERE checkpoint_hash=? AND job_id=?",
            (checkpoint_hash, self.job_id)).fetchone()
        terminal = None if checkpoint_row is None else self.conn.execute(
            "SELECT state FROM dacp_rounds WHERE job_id=? AND lineage=? AND round=?",
            (self.job_id, checkpoint_row["lineage"], result.round)).fetchone()
        if (checkpoint_row is not None and checkpoint_row["verified"] and checkpoint_row["origin"] == "own"
                and terminal is not None and terminal[0] == "COMMITTED"):
            replicated = mirror.replicate(self.conn, self.store, self.gateway, self.job_id, checkpoint_hash,
                                          at=self.wall())
            experiment_store.append(self.conn, self.experiment_id, "note",
                                    {"round": result.round, "event": "replication", "mirrors": replicated})
        return result

    def _replay_delivery_slots(self, round_: rounds.Round, lineage: int) -> rounds.Round:
        slots = []
        for slot in round_.slots:
            if slot.state in (rounds.SlotState.OPEN, rounds.SlotState.LEASED):
                raise ValueError("a screening round still has unfinished training")
            if slot.state is rounds.SlotState.DROPPED:
                slots.append(slot)
                continue
            delivery = self.conn.execute(
                "SELECT attempt, worker_id, lease_job_id FROM dacp_slots WHERE job_id=? AND lineage=? AND "
                "round=? AND slot=? AND attempt<=? AND worker_id<>'local' AND delta_hash IS NOT NULL "
                "AND receipt_hash IS NOT NULL ORDER BY attempt DESC LIMIT 1",
                (self.job_id, lineage, round_.round, slot.slot, slot.attempt)).fetchone()
            if delivery is None:
                raise ValueError("a screened slot has no stored delivery")
            slots.append(replace(slot, state=rounds.SlotState.DELIVERED, reason="",
                                 attempt=delivery["attempt"], worker_id=delivery["worker_id"],
                                 lease_job_id=delivery["lease_job_id"]))
        return replace(round_, state=rounds.RoundState.SCREENING, slots=tuple(slots))

    def _unpin_round_inputs(self, lineage: int, round_no: int) -> None:
        leases = self.conn.execute(
            "SELECT DISTINCT lease_job_id FROM dacp_slots WHERE job_id=? AND lineage=? AND round=? "
            "AND lease_job_id IS NOT NULL", (self.job_id, lineage, round_no))
        for lease in leases:
            name = f"dacp-lease:{lease[0]}"
            for (h,) in self.conn.execute("SELECT hash FROM artifact_pins WHERE name=?", (name,)).fetchall():
                index.unpin(self.conn, h, name)

    def _finish_timing(self, round_: rounds.Round, lineage: int, deliveries: Mapping[int, _Delivery],
                       replacement: Mapping[int, tensorfile.Tensors]) -> None:
        timing = self._timing
        if timing is None:
            return
        elapsed = self.conn.execute(
            "SELECT started_at, ended_at FROM dacp_rounds WHERE job_id=? AND lineage=? AND round=?",
            (self.job_id, lineage, round_.round)).fetchone()
        round_ms = max(0, round((elapsed["ended_at"] - elapsed["started_at"]) * 1000))
        receipt_times = [deliveries[n].wall_ms for n in rounds.accepted(round_) if n not in replacement]
        self._add_metric(round_.round, "train_wall_ms", sum(receipt_times))
        self._add_metric(round_.round, "idle_ms", sum(round_ms - ms for ms in receipt_times))
        self._add_metric(round_.round, "verify_wall_ms", timing.verify_ms)
        self._add_metric(round_.round, "scan_wall_ms", timing.scan_ms)

    def _finish_round(self, round_: rounds.Round, local_cfg: localrun.LocalConfig, *, work_root: str) -> rounds.Round:
        conn, m = self.conn, self.manifest
        head_hash, _ = local_head(conn, self.job_id)
        if head_hash is None:
            raise ValueError("the job has no verified checkpoint")
        head = checkpoints.load(self.store, head_hash)
        lineage = self._lineage(head)
        stored = conn.execute(
            "SELECT base_checkpoint FROM dacp_rounds WHERE job_id=? AND lineage=? AND round=?",
            (self.job_id, lineage, round_.round)).fetchone()
        loaded = dstore.load_round(conn, self.job_id, lineage, round_.round)
        if (round_.state not in (rounds.RoundState.SCREENING, rounds.RoundState.AGGREGATED)
                or stored is None or stored[0] != head_hash or loaded.state != round_.state
                or loaded.slots != round_.slots):
            raise ValueError("the round does not match the persisted screening or aggregate stage")
        no = round_.round
        saved_replacements = rounds.replaced(round_)
        replaying = round_.state is rounds.RoundState.AGGREGATED or any(
            s.state in (rounds.SlotState.SCREENED, rounds.SlotState.ACCEPTED, rounds.SlotState.REJECTED)
            for s in round_.slots)
        if replaying:
            round_ = self._replay_delivery_slots(round_, lineage)

        def feed(kind, **kwargs):
            nonlocal round_
            event = rounds.RoundEvent(kind, self.clock_ms(), **kwargs)
            round_ = rounds.step(round_, event, deadline_ms=m.round_deadline_ms,
                                 min_accept=m.min_accept, enforce=m.enforce).round

        def evaluate(candidates, sets):
            return self._verify_operation(localrun.evaluate, conn, self.store, self.gateway, self.job_hash, m,
                                          candidates, sets, local_cfg, work_root=work_root)

        theta_bytes = self.store.get(head.state)
        theta, _ = tensorfile.decode(theta_bytes)
        layout = tensorfile.layout(theta_bytes)
        expected_size = tensorfile.expected_size(layout, 0)
        deliveries = {}
        delta_hashes = {}
        round_specs = {}
        for slot in round_.slots:
            if slot.state is not rounds.SlotState.DELIVERED:
                continue
            row = conn.execute("SELECT round_spec, delta_hash, receipt_hash FROM dacp_slots "
                               "WHERE job_id=? AND lineage=? AND round=? AND slot=? AND attempt=?",
                               (self.job_id, lineage, no, slot.slot, slot.attempt)).fetchone()
            delivery = self._screen_delivery(slot, row, no, head_hash, head.state, layout, expected_size)
            deliveries[slot.slot] = delivery
            delta_hashes[slot.slot] = row["delta_hash"]
            round_specs[slot.slot] = row["round_spec"]
            lease = delivery.lease
            at = self.wall()
            finished = lease["accepted_at"] if lease is not None else at
            started = lease["granted_at"] if lease is not None else None
            lease_id = slot.lease_job_id if lease is not None else None
            recorded = conn.execute(
                "SELECT worker_id, output_hash, lease_id FROM worker_contributions "
                "WHERE experiment_id=? AND role='train-shard' AND input_hash=?",
                (self.experiment_id, row["round_spec"])).fetchall() if replaying else []
            if not recorded:
                experiment_records.add_contribution(
                    conn, self.experiment_id, worker_id=slot.worker_id, role="train-shard",
                    input_hash=row["round_spec"], output_hash=delivery.attributed_output,
                    lease_id=lease_id, started=started if started is not None else finished, finished=finished)
            elif [tuple(r) for r in recorded] != [(slot.worker_id, delivery.attributed_output, lease_id)]:
                raise ValueError("saved contribution disagrees with the recovered delivery")
            verdict = delivery.verdict
            status = "ok" if verdict.ok else "reject"
            feed(rounds.REv.SCREEN, slot=slot.slot, status=status, reason=verdict.reason)
            dstore.upsert_slot(conn, self.job_id, lineage, no, round_.slots[slot.slot],
                               norm_e6=verdict.norm_e6, verdict=status)
            if not verdict.ok:
                self._fault(slot, lease)

        screened = [slot for slot in round_.slots if slot.state is rounds.SlotState.SCREENED]
        candidates = [head.state]
        for slot in screened:
            n = slot.slot
            candidate = aggregate.sub(theta, aggregate.scale(deliveries[n].delta, -1))
            candidates.append(labels.put_tensors(
                conn, self.store, self.gateway, candidate, kind="checkpoint",
                parents=[index.label_id(head.state), index.label_id(delta_hashes[n])], scan=False, fresh=True))
        eval1, report1 = evaluate(candidates, ("probe", "canary"))
        baseline = report1.scores[0]
        for slot, score in zip(screened, report1.scores[1:], strict=True):
            verdict = verify.probe_verdict(score, baseline, m)
            status = "ok" if verdict.ok else "reject"
            feed(rounds.REv.PROBE, slot=slot.slot, status=status, reason=verdict.reason)
            dstore.upsert_slot(conn, self.job_id, lineage, no, round_.slots[slot.slot],
                               probe_loss_e6=score.probe_loss_e6, canary_loss_e6=score.canary_loss_e6,
                               verdict=status, would_reject=not verdict.ok and not m.enforce)
            if not verdict.ok and m.enforce:
                self._fault(slot, deliveries[slot.slot].lease)

        replacement = {}
        eligible = rounds.accepted(round_)
        if m.spot_num > 0 and eligible:
            spot_key = dstore.get_job(conn, self.job_id)["spot_key"]
            drawn = seeds.spot_draw(bytes.fromhex(spot_key), self.job_id, no, eligible, m.spot_num, m.spot_den)
            if drawn is not None:
                measure = self._measure_spot(slot=drawn, lineage=lineage, round_no=no,
                                             round_spec_hash=round_specs[drawn], state_hash=head.state,
                                             worker_delta=deliveries[drawn].delta, layout=layout,
                                             local_cfg=local_cfg, work_root=work_root)
                if measure is not None:
                    spot_verdict, evaluator_hash, evaluator_delta = measure
                    old_slot = round_.slots[drawn]
                    feed(rounds.REv.SPOT, slot=drawn, status="ok" if spot_verdict.ok else "reject",
                         reason=spot_verdict.reason)
                    if not spot_verdict.ok and m.enforce:
                        self._fault(old_slot, deliveries[drawn].lease)
                        rejected = replace(old_slot, state=rounds.SlotState.REJECTED, reason="spot")
                        dstore.upsert_slot(conn, self.job_id, lineage, no, rejected, verdict="reject")
                        dstore.upsert_slot(conn, self.job_id, lineage, no, round_.slots[drawn],
                                           round_spec=round_specs[drawn], delta_hash=evaluator_hash, verdict="ok")
                        replacement[drawn] = evaluator_delta
                        delta_hashes[drawn] = evaluator_hash
                    elif not spot_verdict.ok:
                        dstore.upsert_slot(conn, self.job_id, lineage, no, round_.slots[drawn], would_reject=True)

        if not set(saved_replacements) <= set(rounds.replaced(round_)):
            raise ValueError("a saved spot replacement disagrees with the recovered round")
        feed(rounds.REv.EVAL1_DONE)
        wire_bytes = dstore.wire_bytes(conn, self.job_id, self.task_id)
        if round_.state is rounds.RoundState.ABANDONED:
            reason = "too_few_accepted"
            self._round_metrics(round_, baseline, wire_bytes, heldout=False)
            experiment_store.append(conn, self.experiment_id, "note",
                                    {"round": no, "event": "abandoned", "reason": reason})
            dstore.upsert_round(conn, self.job_id, lineage, round_, base_checkpoint=head_hash,
                                at=self.wall(), reason=reason, eval1_report=eval1)
            self._unpin_round_inputs(lineage, no)
            self._finish_timing(round_, lineage, deliveries, replacement)
            return round_

        earlier = conn.execute(
            "SELECT state FROM dacp_rounds WHERE job_id=? AND lineage=? AND round<? ORDER BY round DESC LIMIT 1",
            (self.job_id, lineage, no)).fetchone()
        reset = earlier is not None and earlier[0] == rounds.RoundState.ROLLED_BACK.value
        velocity = (tensorfile.zeros_like(layout) if reset
                    else tensorfile.decode(self.store.get(head.momentum))[0])
        accepted = rounds.accepted(round_)
        deltas = {n: deliveries[n].delta for n in accepted}
        for n in rounds.replaced(round_):
            deltas[n] = replacement[n]
        new_state, new_velocity, info = aggregate.aggregate_round(theta, velocity, deltas, m)
        for n, cos in zip(accepted, info["cos_e6"], strict=True):
            dstore.upsert_slot(conn, self.job_id, lineage, no, round_.slots[n], cos_e6=cos)
        # Local candidate only; checkpoints.commit scans the committed state and momentum. Its parents include the
        # manifest and the head checkpoint, so commit reuses this exact file (T37).
        new_state_hash = labels.put_tensors(
            conn, self.store, self.gateway, new_state, kind="checkpoint",
            parents=[index.label_id(self.job_hash), index.label_id(head_hash), index.label_id(head.state),
                     *(index.label_id(delta_hashes[n]) for n in deltas)],
            scan=False, fresh=True)

        measure_heldout = (m.eval_every and no % m.eval_every == 0) or no == m.rounds_max
        sets = ("probe", "canary", "regress") + (("heldout",) if measure_heldout else ())
        eval2, report2 = evaluate([head.state, new_state_hash], sets)
        old_score, new_score = report2.scores
        if local_cfg not in self._genesis_regress_e6:
            if head.round == 0:
                self._genesis_regress_e6[local_cfg] = old_score.regress_loss_e6
            else:
                _, baseline_report = evaluate([m.genesis_state], ("regress",))
                self._genesis_regress_e6[local_cfg] = baseline_report.scores[0].regress_loss_e6
        verdict = gate.round_gate(new_score, old_score, self._genesis_regress_e6[local_cfg],
                                  aggregate.to_e6(aggregate.norm(new_state)), m)
        feed(rounds.REv.GATE, status="ok" if verdict.ok else "reject", reason=verdict.reason)
        self._round_metrics(round_, new_score, wire_bytes, heldout=measure_heldout)
        if round_.state is rounds.RoundState.COMMITTED:
            steps_total = head.steps_total + sum(m.steps_h if n in replacement else deliveries[n].steps_done
                                                 for n in deltas)
            checkpoint_hash = checkpoints.commit(
                conn, self.store, self.gateway, job=m, predecessor_hash=head_hash, theta=new_state,
                velocity=new_velocity, deltas_by_slot=deltas,
                rejected_slots=[s.slot for s in round_.slots if s.state is rounds.SlotState.REJECTED],
                eval_report_hash=eval2, probe_loss_e6=new_score.probe_loss_e6,
                heldout=(new_score.heldout_correct, new_score.heldout_n) if measure_heldout else None,
                steps_total=steps_total,
                wire_bytes_total=wire_bytes, lineage=lineage, coordinator_id=self.coordinator_id,
                momentum_reset=reset, at=self.wall(), delta_hashes={n: delta_hashes[n] for n in deltas})
            checkpoints.move_head_pin(conn, self.job_id, checkpoint_hash, at=self.wall())
            experiment_store.link(conn, self.experiment_id, "output", "checkpoint", checkpoint_hash)
            checkpoint_event = {"round": no, "hash": checkpoint_hash, "steps_total": steps_total}
            experiment_store.append(conn, self.experiment_id, "checkpoint", checkpoint_event)
        else:
            experiment_store.append(conn, self.experiment_id, "note",
                                    {"round": no, "event": "rolled_back", "reason": verdict.reason})
        dstore.upsert_round(conn, self.job_id, lineage, round_, base_checkpoint=head_hash, at=self.wall(),
                           reason=verdict.reason, eval1_report=eval1, eval2_report=eval2)
        self._unpin_round_inputs(lineage, no)
        self._finish_timing(round_, lineage, deliveries, replacement)
        return round_


def try_run_lock() -> compat.FileLock:
    lock_file = paths.hera_home() / "dacp" / "run.lock"
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    return compat.try_lock_exclusive(lock_file)


_TERMINAL_ROUNDS = ("COMMITTED", "ROLLED_BACK", "ABANDONED")


def _finish_job(driver: RoundDriver, head: records.CheckpointManifest, cfg: localrun.LocalConfig) -> None:
    conn, m = driver.conn, driver.manifest
    # A frozenset is useful for validating the list, but result flags are positional.
    heldout = experiment_read.heldout_tasks(driver.store, m.heldout_list)
    ordered = json.loads(driver.store.get(m.heldout_list))["tasks"]
    if len(heldout) != len(ordered):
        raise ValueError("the held-out task list contains duplicate items")
    with dstore._atomic(conn), driver._measure_round() as timing:
        with tempfile.TemporaryDirectory(prefix="hera-dacp-final-") as work_root:
            _, report = driver._verify_operation(
                localrun.evaluate, conn, driver.store, driver.gateway, driver.job_hash, m,
                [head.state, m.genesis_state], ("heldout",), cfg, work_root=work_root)
        latest, genesis = report.scores
        decision = gate.final_gate(latest.heldout_pass, genesis.heldout_pass, ordered, m.heldout_list)
        driver._add_metric(m.rounds_max, "verify_wall_ms", timing.verify_ms)
        driver._add_metric(m.rounds_max, "scan_wall_ms", timing.scan_ms)
        experiment_store.link(conn, driver.experiment_id, "output", "adapter", head.state)
        experiment_store.append(conn, driver.experiment_id, "note", {"final_gate": decision.to_dict()})
        experiment_store.append(conn, driver.experiment_id, "finished")
        dstore.set_job_status(conn, driver.job_id, "finished")


def run_job(conn, store, gateway, dispatcher, job_id: str, local_cfg: localrun.LocalConfig, *,
            max_rounds: int | None = None, clock_ms, wall, sleep,
            backend_for: Mapping[str, str] | None = None) -> str:
    """Run or resume a DACP job while excluding garbage collection of in-flight artifacts."""
    if max_rounds is not None and (type(max_rounds) is not int or max_rounds < 0):
        raise ValueError("max_rounds must be a nonnegative integer")
    with try_run_lock():
        job = dstore.get_job(conn, job_id)
        if job is None:
            raise ValueError("unknown DACP job")
        if job["status"] in ("finished", "stalled", "stopped"):
            return job["status"]
        backends = dict.fromkeys(job["participants"], local_cfg.backend)
        if backend_for is not None:
            backends.update(backend_for)
        driver = RoundDriver(conn, store, gateway, dispatcher, job["manifest_hash"],
                             clock_ms=clock_ms, wall=wall, backend_for=backends, sleep=sleep)
        with dstore._atomic(conn):
            # A job created before create_job linked these inputs gets the links here, before any round work.
            _link_job_inputs(conn, store, driver.experiment_id, driver.manifest)
            if conn.execute(
                    "SELECT 1 FROM experiment_events WHERE experiment_id=? AND type='started'",
                    (driver.experiment_id,)).fetchone() is None:
                experiment_store.append(conn, driver.experiment_id, "started", {"job": driver.job_hash})
            dstore.set_job_status(conn, job_id, "running")

        completed = 0
        while True:
            head_hash, _ = local_head(conn, job_id)
            if head_hash is None:
                raise ValueError("the job has no verified checkpoint")
            head = checkpoints.load(store, head_hash)
            lineage = driver._lineage(head)
            history = conn.execute(
                "SELECT round, state FROM dacp_rounds WHERE job_id=? AND lineage=? ORDER BY round DESC",
                (job_id, lineage)).fetchall()
            pending = [r["round"] for r in history if r["state"] not in _TERMINAL_ROUNDS]
            if len(pending) > 1 or (pending and pending[0] != history[0]["round"]):
                raise ValueError("the lineage has inconsistent unfinished rounds")
            recent = [r["state"] for r in history if r["state"] in _TERMINAL_ROUNDS][:3]
            if len(recent) == 3 and all(state != "COMMITTED" for state in recent):
                dstore.set_job_status(conn, job_id, "stalled")
                return "stalled"
            no = pending[0] if pending else 1 + max(head.round, history[0]["round"] if history else 0)
            if no > driver.manifest.rounds_max:
                if pending:
                    raise ValueError("the unfinished round is past the job's round limit")
                _finish_job(driver, head, local_cfg)
                return "finished"
            if max_rounds is not None and completed >= max_rounds:
                return "running"

            round_ = dstore.load_round(conn, job_id, lineage, no) if pending else None
            if round_ is None or round_.state in (rounds.RoundState.PLANNED, rounds.RoundState.TRAINING):
                with driver._measure_round() as timing:
                    try:
                        round_ = driver.run_training(no)
                    finally:
                        if timing.scan_ms:
                            driver._add_metric(no, "scan_wall_ms", timing.scan_ms)
            else:
                restart = rounds.RoundEvent(rounds.REv.RESTART, clock_ms())
                round_ = rounds.step(round_, restart, deadline_ms=driver.manifest.round_deadline_ms,
                                     min_accept=driver.manifest.min_accept,
                                     enforce=driver.manifest.enforce).round
            if round_.state not in (rounds.RoundState.SCREENING, rounds.RoundState.AGGREGATED):
                raise ValueError("training did not reach a finishable round")
            with driver._measure_round():
                round_ = driver.finish_round(round_, local_cfg)
            completed += 1


def metrics(conn, job_id: str, *, store=None) -> dict[str, int]:
    job = dstore.get_job(conn, job_id)
    if job is None:
        raise ValueError("unknown DACP job")
    counts = {f"rounds_{state.lower()}": 0 for state in _TERMINAL_ROUNDS}
    counts.update({f"slots_{state}": 0 for state in ("accepted", "rejected", "dropped")})
    for state, count in conn.execute("SELECT state,COUNT(*) FROM dacp_rounds WHERE job_id=? GROUP BY state",
                                     (job_id,)):
        if state in _TERMINAL_ROUNDS:
            counts[f"rounds_{state.lower()}"] = count
    for state, count in conn.execute(
            "SELECT s.state,COUNT(*) FROM dacp_slots s JOIN dacp_rounds r ON r.job_id=s.job_id "
            "AND r.lineage=s.lineage AND r.round=s.round "
            "WHERE s.job_id=? AND r.state IN ('COMMITTED','ROLLED_BACK','ABANDONED') "
            "AND s.attempt=(SELECT MAX(t.attempt) FROM dacp_slots t WHERE t.job_id=s.job_id "
            "AND t.lineage=s.lineage AND t.round=s.round AND t.slot=s.slot) GROUP BY s.state", (job_id,)):
        if state in ("ACCEPTED", "REJECTED", "DROPPED"):
            counts[f"slots_{state.lower()}"] = count
    measured = dict.fromkeys(("train_wall_ms", "verify_wall_ms", "scan_wall_ms", "idle_ms"), 0)
    for row in experiment_store.events(conn, job["experiment_id"]):
        if row["type"] != "metric":
            continue
        metric = json.loads(row["payload_json"])
        if metric["name"] in measured:
            measured[metric["name"]] += int(metric["value"])
    head_hash, _ = local_head(conn, job_id)
    checkpoint = conn.execute(
        "SELECT json_extract(payload_json,'$.steps_total') FROM experiment_events "
        "WHERE experiment_id=? AND type='checkpoint' AND json_extract(payload_json,'$.hash')=?",
        (job["experiment_id"], head_hash)).fetchone()
    if checkpoint is not None and checkpoint[0] is not None:
        steps = checkpoint[0]
    elif head_hash is not None:
        ordinal = conn.execute("SELECT round FROM dacp_checkpoints WHERE checkpoint_hash=?", (head_hash,)).fetchone()[0]
        # An older or imported checkpoint can lack the event's summary field.
        steps = 0
        if ordinal:
            storage = store if store is not None else LocalArtifactStore()
            steps = checkpoints.load(storage, head_hash).steps_total
    else:
        steps = 0
    wire = dstore.wire_bytes(conn, job_id, job["task_id"])
    train_ms = max(1, measured["train_wall_ms"])
    return {**counts, **measured, "steps_total": steps, "wire_bytes_total": wire,
            "bytes_per_step": wire // steps if steps else 0,
            "scan_share_milli": 1000 * measured["scan_wall_ms"] // train_ms,
            "verify_share_milli": 1000 * measured["verify_wall_ms"] // train_ms}
