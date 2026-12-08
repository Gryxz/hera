"""Open bugs found in src/hera/dacp/ and the DHCA worker path it uses (OPEN-BUGS.md, "Found while designing
DACP"). Each test is marked xfail(strict=True) until the bug is fixed. Hashes, ids and bytes are invented."""
from __future__ import annotations

import hashlib

import pytest

from hera.artifacts import index
from hera.artifacts.store import LocalArtifactStore
from hera.dacp import aggregate, labels, rounds, tensorfile
from hera.dacp.coordinator import RoundDriver
from hera.dhca import protocol as P
from hera.dhca import transfer
from hera.privacy import gate
from hera.privacy.labels import LabelStore
from hera.privacy.scanners import BLOCKING, default_scanners
from test_dacp_round_commit import LOCAL, fault, finish, head
from test_dacp_round_dispatch import WORKERS, certs, world  # noqa: F401
from test_dhca_dispatch import NOW
from test_worker_server import JOB_A, NONCE, call, job, make_service, offer, wait_finished

SECOND_JOB_ID = "123e4567-e89b-42d3-a456-426614174001"


def _worker_ancestors(conn, content_hash: str) -> set[str]:
    """Every artifact reachable from `content_hash` through label `derived_from` whose index origin is a worker."""
    store = LabelStore(conn)
    pending, seen, found = [content_hash], set(), set()
    while pending:
        h = pending.pop()
        if h in seen:
            continue
        seen.add(h)
        row = index.get(conn, h)
        if row is not None and row["origin"].startswith("worker:"):
            found.add(h)
        label = store.get(index.label_id(h))
        pending += [p.removeprefix("artifact:") for p in (label.derived_from if label else ())
                    if p.startswith("artifact:")]
    return found


# ---------------------------------------------------------------- DACP-F4

@pytest.mark.xfail(strict=True, reason="OPEN BUG DACP-F4: the evaluation candidate theta + delta of a worker "
                   "delta equal to -theta is the zero state, which put_tensors stores at salt 0 as the shared "
                   "genesis_state; its label gains the worker delta, so every later preflight on the layout is "
                   "refused")
def test_negating_delta_cannot_poison_genesis_lineage(world, monkeypatch, hera_home):
    driver = world.driver()
    assert finish(driver, 1).state is rounds.RoundState.COMMITTED
    _, round_one = head(world)
    theta = tensorfile.decode(world.objects.get(round_one.state))[0]
    with monkeypatch.context() as patch:
        # One worker returns delta = -state, so its evaluation candidate theta + delta is all zeros.
        fault(world, patch, "pc-1", lambda _honest: aggregate.scale(theta, -1))
        second = finish(driver, 2)
    assert second.slots[0].state is rounds.SlotState.REJECTED
    assert second.state is rounds.RoundState.COMMITTED

    for round_no in (3, 4):
        training = driver.run_training(round_no)
        assert [s.state for s in training.slots] == [rounds.SlotState.DELIVERED] * 2
        assert all(s.lease_job_id for s in training.slots)
        assert driver.finish_round(training, LOCAL).state is not rounds.RoundState.ABANDONED
    assert not _worker_ancestors(world.conn, driver.manifest.genesis_state)

    params = world.params(slots=2, steps_h=2, min_steps=1, batch=2, round_deadline_ms=10_000)
    second_job = world.create(job_id=SECOND_JOB_ID, params=params, base_model=world.base_hash,
                              participants=WORKERS[:2])
    other = RoundDriver(world.conn, world.objects, world.gateway, world.dispatcher, second_job,
                        clock_ms=world.clock, wall=lambda: NOW, backend_for=dict.fromkeys(WORKERS[:2], "fake"))
    assert other.preflight("pc-1") is not None


# ---------------------------------------------------------------- DACP-F1

def _card_like_member() -> bytes:
    """Clean invented file content whose SHA-256 hex holds a digit run that a blocking rule reads as personal
    data (about 1 hash in 500)."""
    for i in range(5_000):
        data = f"invented member {i}\n".encode()
        digest = hashlib.sha256(data).hexdigest().encode()
        if BLOCKING([str(n) for scan in default_scanners() for n in scan(digest)]):
            return data
    raise AssertionError("no invented member has a card-like hash")


@pytest.mark.xfail(strict=True, reason="OPEN BUG DACP-F1: scan_artifact scans a hera-tree/1 manifest as raw "
                   "bytes, so a clean member whose hex SHA-256 holds a card-like digit run puts a pii finding on "
                   "the tree's label and the gate permits nothing remote")
def test_member_hash_in_a_tree_manifest_does_not_block_sending(conn, tmp_path):
    store = LocalArtifactStore(tmp_path / "objects")
    member = _card_like_member()
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "member.txt").write_bytes(member)
    member_hash = labels.record_public(conn, store, member, kind="dataset", parents=())
    tree_hash = labels.record_public(conn, store, store.get(store.put_tree(tree)), kind="manifest",
                                     parents=(index.label_id(member_hash),))
    scan = dict(scanners=default_scanners(), blocking=BLOCKING, clock=lambda: NOW)
    assert transfer.scan_artifact(conn, store, member_hash, **scan).restricted_findings == ()

    tree_label = transfer.scan_artifact(conn, store, tree_hash, **scan)
    assert tree_label.restricted_findings == ()
    assert gate.permitted_destinations([tree_label], [], {"pc-1"}, NOW) == {"pc-1", gate.LOCAL}


# ---------------------------------------------------------------- DACP-F2

WRITE_OUTPUT = ["{python}", "-c", "import sys; open('out.txt', 'w').write(open('in.txt').read().upper()); "
                "print('invented stdout'); sys.stderr.write('invented stderr\\n')"]


def _stored(store) -> set[str]:
    return {path.parent.name + path.name for path in store.objects_dir.glob("*/*")}


@pytest.mark.xfail(strict=True, reason="OPEN BUG DACP-F2: a worker stores each job's output tree, stdout, stderr "
                   "and output record in store_root and nothing ever removes them (no index, no gc), so a "
                   "long-lived worker fills its disk")
def test_a_released_job_leaves_nothing_in_the_worker_store(tmp_path):
    svc = make_service(tmp_path)
    spec = job(svc.store, tmp_path, WRITE_OUTPUT)
    before = _stored(svc.store)
    assert call(svc, offer(spec=spec))[0].status == "accepted"
    assert wait_finished(svc).status == "done"
    result, _ = call(svc, P.ResultRequest(job_id=JOB_A, epoch=1, lease_nonce=NONCE))
    assert result.status == "ok" and result.exit_code == 0
    assert _stored(svc.store) > before            # the outputs wait in the store for the coordinator to fetch

    released, _ = call(svc, P.ReleaseRequest(job_id=JOB_A, epoch=1, lease_nonce=NONCE, reason="accepted"))
    assert released.released and svc.wait_idle(30)
    assert _stored(svc.store) <= before           # a released job leaves nothing behind
