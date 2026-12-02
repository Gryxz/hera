"""Replicate committed public DACP checkpoints to configured blob-only mirrors."""
from __future__ import annotations

from hera.artifacts import index
from hera.artifacts.store import ArtifactCorrupt, ArtifactNotFound
from hera.dacp import checkpoints, labels, records
from hera.dacp import store as dstore
from hera.dhca import transfer
from hera.dhca.transfer import TransferError, TransferRefused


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


def _head(conn, store, gateway, job_hash: str, checkpoint_hash: str, checkpoint) -> str:
    announcement = records.HeadAnnouncement(job=job_hash, checkpoint=checkpoint_hash,
                                             round=checkpoint.round, seq=checkpoint.round,
                                             coordinator_id=checkpoint.coordinator_id, salt=0)
    head_hash, _ = labels.put_record(conn, store, gateway, announcement, kind="checkpoint",
                                    parents=[index.label_id(job_hash), index.label_id(checkpoint_hash)])
    return head_hash


def _replicate_one(conn, store, gateway, mirror_id: str, job_hash: str, chain) -> str:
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
    head_hash = _head(conn, store, gateway, job_hash, latest_hash, latest)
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
    except (records.RecordError, checkpoints.ChainError, ArtifactNotFound, ArtifactCorrupt, OSError) as exc:
        return {mirror_id: str(exc)[:160] for mirror_id in job["mirrors"]}

    results = {}
    for mirror_id in job["mirrors"]:
        try:
            results[mirror_id] = _replicate_one(conn, store, gateway, mirror_id, job_hash, chain)
        except (TransferError, labels.LabelRefused, labels.Unsendable, records.RecordError,
                checkpoints.ChainError, ArtifactNotFound, ArtifactCorrupt, OSError) as exc:
            results[mirror_id] = (exc.reason if isinstance(exc, TransferError) else str(exc))[:160]
    return results
