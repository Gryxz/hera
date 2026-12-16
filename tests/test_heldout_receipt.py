"""Held-out receipt observation, using HERA's on-disk acceptance path and two synthetic reply policies."""
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path

import pytest

from hera.dhca import leases, scheduler
from hera.store import db


FIXTURE = Path(__file__).resolve().parents[1] / "examples/heldout_receipt/frozen.json"


def identity_hash(identity):
    return sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()


def accept(conn, identity, at):
    return scheduler.accept_result(conn, job_id=identity["job"], epoch=identity["generation"],
                                   output_manifest_hash=identity_hash(identity), at=at)


def receipt(conn, who, fresh_only, at):
    fresh = accept(conn, who, at)
    if fresh_only and not fresh:
        return None
    # Synthetic responder: durable confirmation is scoped to the whole original identity.
    row = conn.execute(
        "SELECT output_manifest_hash, accepted_at FROM job_results WHERE job_id=? AND epoch=? "
        "AND output_manifest_hash=?", (who["job"], who["generation"], identity_hash(who))).fetchone()
    return tuple(row) if row else None


@pytest.mark.parametrize("fresh_only", [True, False], ids=["checkpoint-only-mutant", "identity-bound-control"])
def test_worker_visible_confirmation_after_restart(tmp_path, fresh_only):
    frozen = json.loads(FIXTURE.read_text())
    winner, stale = frozen["accepted"], frozen["stale_never_accepted"]
    path = tmp_path / "scheduler.sqlite"
    with closing(db.connect(path)) as conn:
        snapshot = scheduler.record_snapshot(conn, {"fixture": "invented"}, 1.0)
        for who in (winner, stale):
            conn.execute("INSERT INTO artifacts(hash,kind,size,created,label,origin) VALUES(?,?,?,?,?,?)",
                         (identity_hash(who), "manifest", 0, 1.0, "public", "worker:" + who["worker"]))
        lease = leases.Lease(winner["job"], leases.State.OFFERED, epoch=winner["generation"],
                             worker_id=winner["worker"], lease_nonce="ac"*32)
        scheduler.save_lease(conn, lease, task_id="heldout", at=1.0, snapshot_hash=snapshot)
        for state in (leases.State.RUNNING, leases.State.COLLECTING):
            scheduler.save_lease(conn, replace(lease, state=state), task_id="heldout", at=2.0)
        original = receipt(conn, winner, fresh_only, 3.0)
        assert original == (identity_hash(winner), 3.0)
        # Fault injection: lose this reply. The worker has observed no confirmation.
    with closing(db.connect(path)) as recovered:
        assert scheduler.load_lease(recovered, winner["job"]).state == leases.State.ACCEPTED
        observed = receipt(recovered, winner, fresh_only, 4.0)
        stale_observed = receipt(recovered, stale, fresh_only, 5.0)
        count = recovered.execute("SELECT count(*) FROM job_results WHERE job_id=?", (winner["job"],)).fetchone()[0]

    # A checkpoint-only observer passes both implementations; the independent worker observer distinguishes them.
    assert count == frozen["invariant"]["user_visible_completion_count"]
    assert stale_observed is None
    assert (observed == original) is (not fresh_only)
