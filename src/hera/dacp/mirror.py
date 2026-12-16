"""Replicate public DACP checkpoints and adopt independently verified mirror chains."""
from __future__ import annotations

import re
import stat
from typing import Callable, Sequence

from hera.artifacts import index, manifest as trees
from hera.artifacts.store import ArtifactCorrupt, ArtifactNotFound, LocalArtifactStore
from hera.dacp import aggregate, checkpoints, gate, labels, localrun, records, tensorfile, verify
from hera.dacp import store as dstore
from hera.dhca import transfer
from hera.dhca.transfer import TransferError, TransferRefused
from hera.experiments import read as experiment_read
from hera.experiments import store as experiment_store
from hera.types import RepoClass


def objects_for(store, checkpoint_hash: str, manifest_hash: str) -> list[str]:
    """Return the public coordinator artifacts for one checkpoint in wire order."""
    manifest = records.decode(store.get(manifest_hash), kind="dacp/job")
    checkpoint = checkpoints.load(store, checkpoint_hash)
    if checkpoint.job != manifest_hash:
        raise checkpoints.ChainError("checkpoint belongs to another job")
    return [h for h in (manifest_hash, manifest.a_file, checkpoint.bundle, checkpoint.state,
                        checkpoint.momentum, checkpoint.eval_report, checkpoint_hash) if h is not None]


def _prepare(conn, store, gateway, hashes: list[str]) -> None:
    """Refuse non-public or worker-owned objects and scan coordinator artifacts before transfer."""
    try:
        labels.require_public(conn, hashes)
    except labels.LabelRefused as exc:
        raise TransferRefused(str(exc)) from None
    for h in hashes:
        row = index.get(conn, h)
        if row is None or row["origin"].startswith("worker:"):
            raise TransferRefused("worker-owned artifacts cannot be replicated")
        if row["scanned_at"] is None:
            try:
                labels.scan(conn, store, gateway, h)
            except labels.Unsendable:
                raise TransferRefused("artifact did not pass the whole-artifact scan") from None


def _seq(conn, job_id: str, checkpoint_hash: str) -> int:
    """The `seq` of an owned checkpoint's head announcement. Design 4.2: a head is superseded by a greater `seq`,
    strictly increasing per job and coordinator. A coordinator commits in (lineage, round) order, and a manual
    rollback restarts at a lower round on a greater lineage, so each own commit in that order takes its round, or
    one more than the commit before it when that is greater. Until a rollback, `seq` is the round (DACP-6)."""
    seq = 0
    for h, round_no in conn.execute(
            "SELECT checkpoint_hash, round FROM dacp_checkpoints WHERE job_id=? AND origin='own' AND round>0 "
            "ORDER BY lineage, round, checkpoint_hash", (job_id,)):
        seq = max(round_no, seq + 1)
        if h == checkpoint_hash:
            if seq > records.SMALL.hi:
                raise checkpoints.ChainError("the job has used every head sequence number")
            return seq
    raise checkpoints.ChainError("only an owned verified checkpoint can be replicated")


def _head(conn, store, gateway, job_hash: str, checkpoint_hash: str, checkpoint, seq: int) -> str:
    announcement = records.HeadAnnouncement(job=job_hash, checkpoint=checkpoint_hash,
                                             round=checkpoint.round, seq=seq,
                                             coordinator_id=checkpoint.coordinator_id, salt=0)
    head_hash, _ = labels.put_record(conn, store, gateway, announcement, kind="checkpoint",
                                    parents=[index.label_id(job_hash), index.label_id(checkpoint_hash)])
    return head_hash


def _replicate_one(conn, store, gateway, mirror_id: str, job_hash: str, chain, seq: int) -> str:
    # The chain is latest first. Checkpoint records are the catch-up markers; transfer all missing
    # checkpoints in chronological order, stopping at the newest one already held by this mirror.
    allowed = transfer.allowed_hashes(conn, gateway, mirror_id)
    missing = []
    for checkpoint_hash, checkpoint in chain:
        if transfer._has(gateway, mirror_id, checkpoint_hash, allowed).present:
            break
        missing.append((checkpoint_hash, checkpoint))
    ordered = []
    for checkpoint_hash, _checkpoint in reversed(missing):
        ordered.extend(objects_for(store, checkpoint_hash, job_hash))
    if ordered:
        _prepare(conn, store, gateway, ordered)
        allowed = transfer.allowed_hashes(conn, gateway, mirror_id)
        for content_hash in dict.fromkeys(ordered):
            transfer.upload(gateway, store, content_hash, destination=mirror_id, allowed=allowed)

    latest_hash, latest = chain[0]
    head_hash = _head(conn, store, gateway, job_hash, latest_hash, latest, seq)
    # A head record becomes visible only after every required checkpoint object was uploaded.
    _prepare(conn, store, gateway, [head_hash])
    allowed = transfer.allowed_hashes(conn, gateway, mirror_id)
    transfer.upload(gateway, store, head_hash, destination=mirror_id, allowed=allowed)
    return "ok"


def replicate(conn, store, gateway, job_id: str, checkpoint_hash: str, *, at: float) -> dict[str, str]:
    """Replicate the committed head to configured mirrors; report each mirror's result independently."""
    job = dstore.get_job(conn, job_id)
    if job is None:
        raise KeyError(job_id)
    if conn.in_transaction:
        return {mirror_id: "database transaction is open" for mirror_id in job["mirrors"]}
    job_hash = job["manifest_hash"]
    try:
        chain = checkpoints.walk(store, checkpoint_hash)
        if not chain or chain[0][0] != checkpoint_hash or chain[0][1].job != job_hash:
            raise checkpoints.ChainError("checkpoint is not this job's head")
        head = chain[0][1]
        row = conn.execute("SELECT verified,origin FROM dacp_checkpoints WHERE checkpoint_hash=? AND job_id=?",
                           (checkpoint_hash, job_id)).fetchone()
        if head.round <= 0 or row is None or not row["verified"] or row["origin"] != "own":
            raise checkpoints.ChainError("only an owned verified checkpoint can be replicated")
        seq = _seq(conn, job_id, checkpoint_hash)
    except (records.RecordError, checkpoints.ChainError, ArtifactNotFound, ArtifactCorrupt, OSError) as exc:
        return {mirror_id: str(exc)[:160] for mirror_id in job["mirrors"]}

    results = {}
    for mirror_id in job["mirrors"]:
        try:
            results[mirror_id] = _replicate_one(conn, store, gateway, mirror_id, job_hash, chain, seq)
        except (TransferError, labels.LabelRefused, labels.Unsendable, records.RecordError,
                checkpoints.ChainError, ArtifactNotFound, ArtifactCorrupt, OSError) as exc:
            results[mirror_id] = (exc.reason if isinstance(exc, TransferError) else str(exc))[:160]
    return results


class ImportRefused(ValueError):
    """The mirrored checkpoint could not be adopted safely."""


_EVAL_SETS = ("probe", "canary", "regress", "heldout")
_HANDOVER_LINK = "handover"
_IMPORT_ERRORS = (ArtifactNotFound, ArtifactCorrupt, OSError, ValueError, labels.Unsendable)

TakeoverEvaluator = Callable[
    [str, records.JobManifest, Sequence[str], Sequence[str]], localrun.EvalMeasurement]


def find_heads(mirror_store: LocalArtifactStore) -> list[records.HeadAnnouncement]:
    """Find valid head announcements without reading large mirror objects."""
    heads = []
    cap = records.CAPS["dacp/head"]
    for fan in sorted(mirror_store.objects_dir.iterdir()):
        if not re.fullmatch(r"[0-9a-f]{2}", fan.name) or fan.is_symlink() or not fan.is_dir():
            continue
        for path in sorted(fan.iterdir()):
            if not re.fullmatch(r"[0-9a-f]{62}", path.name):
                continue
            try:
                st = path.lstat()
                if stat.S_ISREG(st.st_mode) and st.st_size <= cap:
                    with mirror_store.open(fan.name + path.name) as reader:
                        heads.append(records.decode(reader.read(cap + 1), kind="dacp/head"))
            except (ArtifactNotFound, ArtifactCorrupt, OSError, records.RecordError):
                continue
    return sorted(heads, key=lambda head: (head.job, -head.seq))


def _public_local(conn, gateway, h: str) -> None:
    labels.require_public(conn, [h])
    row = index.get(conn, h)
    label = gateway.labels.get(index.label_id(h))
    if (row["origin"].startswith("worker:") or label is None or label.repo_class is not RepoClass.PUBLIC
            or label.content_hash != h or label.restricted_findings):
        raise ImportRefused(f"artifact {h} does not have a usable local public label")


def _local_inputs(conn, store, gateway, m: records.JobManifest) -> dict:
    for h in (m.base_model, m.train_set, m.eval_sets, m.heldout_list):
        try:
            _public_local(conn, gateway, h)
            if not store.verify(h, deep=h == m.base_model):
                raise ImportRefused("object integrity check failed")
        except _IMPORT_ERRORS as exc:
            raise ImportRefused(f"local input {h}: {exc}") from None
    trees.load_tree(store, m.base_model)
    train = tensorfile.decode_tokens(store.get(m.train_set))[0]
    sets = tensorfile.decode_tokens(store.get(m.eval_sets))[0]
    if len(train.get("train", ())) < m.steps_h * m.batch:
        raise ImportRefused("train set does not have enough examples for one slot")
    if not set(_EVAL_SETS) <= sets.keys():
        raise ImportRefused("eval sets must include probe, canary, regress and heldout")
    if len(experiment_read.heldout_tasks(store, m.heldout_list)) != len(sets["heldout"]):
        raise ImportRefused("held-out list length differs from the heldout eval set")
    return sets


def _measure(evaluate: TakeoverEvaluator, gateway, job_hash: str, manifest: records.JobManifest,
             state_hash: str, sets) -> localrun.EvalMeasurement:
    candidates = (manifest.genesis_state, state_hash)
    measured = evaluate(job_hash, manifest, candidates, _EVAL_SETS)
    request = records.EvalRequest(job=job_hash, n_candidates=2, sets=_EVAL_SETS, salt=0)
    _, request = records.encode_clean(request, labels.blocked_by(gateway))
    if (not isinstance(measured, localrun.EvalMeasurement) or measured.candidates != candidates
            or measured.request != request or not isinstance(measured.report, records.EvalReport)
            or measured.report.job != job_hash or measured.report.request != records.record_hash(request)):
        raise ImportRefused("local evaluation does not match the requested candidates")
    report = records.decode(records.encode(measured.report), kind="dacp/eval-report")
    if len(report.scores) != len(candidates) or any(
        s.probe_n != len(sets["probe"]) or s.probe_correct > s.probe_n
        or s.heldout_n != len(sets["heldout"]) or s.heldout_correct != sum(s.heldout_pass)
        for s in report.scores
    ):
        raise ImportRefused("local evaluation counts do not match the requested sets")
    return localrun.EvalMeasurement(candidates, request, report)


def import_chain(conn, store, gateway, mirror_store: LocalArtifactStore, head: records.HeadAnnouncement, *,
                 evaluate: TakeoverEvaluator, coordinator_id: str, declared_by: str, at: float,
                 spot_key_hex: str, participants: Sequence[str], mirrors: Sequence[str], target: str,
                 code_commit: str) -> records.Handover:
    """Verify a local mirror chain and atomically publish an independently adopted prefix.

    The trusted local evaluator receives the exact candidates in genesis-first order. It must
    run against the unindexed object bytes, as localrun.measure_unindexed does.
    """
    from hera.dacp.coordinator import _workers, try_run_lock

    try:
        with try_run_lock():
            manifest = records.decode(mirror_store.get(head.job), kind="dacp/job")
            if coordinator_id == head.coordinator_id:
                raise ImportRefused("the importer needs a distinct coordinator id")
            if not re.fullmatch(r"[0-9a-f]{64}", spot_key_hex):
                raise ImportRefused("the importer needs a fresh 32-byte spot key")
            if dstore.get_job(conn, manifest.job_id) is not None:
                raise ImportRefused("this job is already registered locally")
            _workers(conn, participants, mirrors)
            sets = _local_inputs(conn, store, gateway, manifest)
            chain = dict(checkpoints.walk(mirror_store, head.checkpoint))
            latest = chain[head.checkpoint]
            if (latest.job, latest.round, latest.coordinator_id) != (head.job, head.round, head.coordinator_id):
                raise ImportRefused("the announcement does not match its checkpoint")
            hashes = dict.fromkeys((head.job, manifest.a_file))
            for h, checkpoint in chain.items():
                hashes.update(dict.fromkeys((h, *records.artifact_refs(checkpoint))))
            for h in hashes:
                store.put_file(mirror_store.object_path(h), expected=h)
            foreign_reports = {rec.eval_report for rec in chain.values() if rec.eval_report is not None}
            for h in sorted(foreign_reports):
                report = records.decode(store.get(h), kind="dacp/eval-report")
                if report.job != head.job:
                    raise ImportRefused("a checkpoint names an evaluation of another job")
            measurements = {}

            def local_gate(state_hash: str) -> verify.Verdict:
                state, _ = tensorfile.decode(store.get(state_hash))
                b_norm_e6 = aggregate.to_e6(aggregate.norm(state))
                if b_norm_e6 > manifest.drift_cap_e6:
                    # round_gate refuses this state on drift whatever it scores, and a hostile tail can make it
                    # impossible to score: it fails unevaluated, and step 5 tries its predecessor (DACP-7).
                    return verify.Verdict(False, "drift")
                measured = _measure(evaluate, gateway, head.job, manifest, state_hash, sets)
                measurements[state_hash] = measured
                genesis, candidate = measured.report.scores
                return gate.round_gate(candidate, genesis, genesis.regress_loss_e6, b_norm_e6, manifest)

            adopted_hash, matched = checkpoints.verify_chain(store, head.checkpoint, manifest, evaluate=local_gate)
            if adopted_hash is None:
                raise ImportRefused("no checkpoint passes")
            adopted = chain[adopted_hash]
            prefix = [(h, rec) for h, rec in reversed(chain.items()) if rec.round <= adopted.round]
            return _publish(conn, store, gateway, head, manifest, prefix, measurements[adopted.state],
                            matched=matched, coordinator_id=coordinator_id, declared_by=declared_by, at=at,
                            spot_key_hex=spot_key_hex, participants=participants, mirrors=mirrors,
                            target=target, code_commit=code_commit)
    except ImportRefused:
        raise
    except _IMPORT_ERRORS as exc:
        raise ImportRefused(str(exc)) from None


def _publish(conn, store, gateway, head, manifest, prefix, measured, *, matched, coordinator_id, declared_by,
             at, spot_key_hex, participants, mirrors, target, code_commit) -> records.Handover:
    adopted_hash, adopted = prefix[-1]
    roots = {head.job: "config", manifest.a_file: "config"}
    reports = {rec.eval_report for _, rec in prefix if rec.eval_report is not None}
    for h, rec in prefix:
        roots.update(dict.fromkeys((h, rec.state, rec.momentum), "checkpoint"))
        if rec.bundle is not None:
            roots[rec.bundle] = "checkpoint"

    def label_root(h, kind):
        if index.get(conn, h) is not None:
            _public_local(conn, gateway, h)
        labels.record_root(conn, store, h, kind=kind, declared_public_by=declared_by)

    with dstore._atomic(conn):
        if dstore.get_job(conn, manifest.job_id) is not None:
            raise ImportRefused("this job is already registered locally")
        for h, kind in roots.items():
            label_root(h, kind)
        parents = [index.label_id(h) for h in (head.job, *measured.candidates)]
        request_hash, request = labels.put_record(conn, store, gateway, measured.request, kind="config",
                                                   parents=parents, start_salt=measured.request.salt)
        if request != measured.request or request_hash != measured.report.request:
            raise ImportRefused("the verified local evaluation request changed")
        report_hash = labels.record_public(conn, store, records.encode(measured.report), kind="evaluation",
                                          parents=[*parents, index.label_id(request_hash)])
        if index.get(conn, report_hash)["origin"] != labels.ORIGIN:
            raise ImportRefused("the local evaluation report has a different origin")
        labels.scan(conn, store, gateway, report_hash)
        for h in sorted(reports - {report_hash}):
            label_root(h, "evaluation")
        experiment_id = experiment_store.create(
            conn, kind="diloco", target=target, code_commit=code_commit, config_hash=head.job,
            base_model_hash=manifest.base_model, dataset_hash=manifest.train_set, heldout_hash=manifest.heldout_list)
        dstore.insert_job(conn, job_id=manifest.job_id, manifest_hash=head.job, experiment_id=experiment_id,
                          task_id="dacp-" + manifest.job_id, spot_key=spot_key_hex, participants=participants,
                          mirrors=mirrors, status="created", at=at)
        for h, rec in prefix:
            dstore.insert_checkpoint(conn, checkpoint_hash=h, job_id=manifest.job_id, lineage=rec.lineage,
                                     round=rec.round, predecessor=rec.predecessor, state_hash=rec.state,
                                     momentum_hash=rec.momentum, bundle_hash=rec.bundle, origin="imported",
                                     at=at, verified=True)
        handover = records.Handover(
            job=head.job, from_checkpoint=head.checkpoint, adopted_checkpoint=adopted_hash,
            own_eval_report=report_hash, verified_rounds=matched, lineage=adopted.lineage + 1,
            recomputed_ok=matched == head.round, from_coordinator=head.coordinator_id,
            to_coordinator=coordinator_id, salt=0)
        handover_hash, handover = labels.put_record(
            conn, store, gateway, handover, kind="config",
            parents=[index.label_id(h) for h in (head.job, adopted_hash, report_hash)])
        # These dependencies are not columns of the checkpoint or job table, so keep them rooted by the experiment.
        for name, h in ((_HANDOVER_LINK, handover_hash), ("handover-request", request_hash),
                        ("handover-report", report_hash), ("eval-sets", manifest.eval_sets), ("lora-a", manifest.a_file)):
            experiment_store.link(conn, experiment_id, "input", name, h)
        for i, h in enumerate(sorted(reports - {report_hash})):
            experiment_store.link(conn, experiment_id, "input", f"imported-report-{i}", h)
        checkpoints.move_head_pin(conn, manifest.job_id, adopted_hash, at=at)
    return handover


def local_handover(conn, store, gateway, job: dict, manifest: records.JobManifest) -> records.Handover | None:
    """Read the local takeover authorisation needed to continue an imported job."""
    links = experiment_store.links(conn, job["experiment_id"], "input")
    handovers = [r["hash"] for r in links if r["name"] == _HANDOVER_LINK]
    imported = conn.execute("SELECT 1 FROM dacp_checkpoints WHERE job_id=? AND origin='imported' LIMIT 1",
                            (manifest.job_id,)).fetchone() is not None
    if not handovers and not imported:
        return None
    if len(handovers) != 1:
        raise ImportRefused("an imported job needs one local handover")
    h = handovers[0]
    _public_local(conn, gateway, h)
    row = index.get(conn, h)
    if row["kind"] != "config" or row["origin"] != labels.ORIGIN or row["scanned_at"] is None:
        raise ImportRefused("the handover lacks local provenance")
    handover = records.decode(store.get(h), kind="dacp/handover")
    adopted = checkpoints.load(store, handover.adopted_checkpoint)
    adopted_row = conn.execute("SELECT * FROM dacp_checkpoints WHERE checkpoint_hash=? AND job_id=?",
                               (handover.adopted_checkpoint, manifest.job_id)).fetchone()
    if (not imported or handover.job != job["manifest_hash"] or adopted.job != handover.job
            or handover.to_coordinator == handover.from_coordinator or adopted_row is None
            or not adopted_row["verified"] or adopted_row["origin"] != "imported"
            or adopted_row["lineage"] != adopted.lineage or adopted_row["round"] != adopted.round
            or adopted_row["state_hash"] != adopted.state
            or handover.lineage != adopted.lineage + 1 or handover.verified_rounds < adopted.round):
        raise ImportRefused("handover does not match the verified imported checkpoint")
    report_hash = handover.own_eval_report
    handover_label = gateway.labels.get(index.label_id(h))
    parents = {index.label_id(ref) for ref in (handover.job, handover.adopted_checkpoint, report_hash)}
    if not parents <= set(handover_label.derived_from):
        raise ImportRefused("handover is missing local provenance links")
    _public_local(conn, gateway, report_hash)
    report = records.decode(store.get(report_hash), kind="dacp/eval-report")
    _public_local(conn, gateway, report.request)
    request = records.decode(store.get(report.request), kind="dacp/eval")
    report_row = index.get(conn, report_hash)
    report_label = gateway.labels.get(index.label_id(report_hash))
    refs = {index.label_id(h) for h in (handover.job, manifest.genesis_state, adopted.state, report.request)}
    if (report_row["kind"] != "evaluation" or report_row["origin"] != labels.ORIGIN
            or report_row["scanned_at"] is None or report.job != handover.job or request.job != handover.job
            or request.sets != _EVAL_SETS or request.n_candidates != 2 or len(report.scores) != 2
            or not refs <= set(report_label.derived_from)
            or [r["hash"] for r in links if r["name"] == "handover-report"] != [report_hash]
            or [r["hash"] for r in links if r["name"] == "handover-request"] != [report.request]):
        raise ImportRefused("handover lacks a local evaluation of the adopted state")
    return handover
