"""T26 coordinator to mirror replication over the real in-process DHCA path."""
from __future__ import annotations

import json

import pytest

from hera.artifacts import index
from hera.dacp import checkpoints, labels as dacp_labels, records, rounds, store as dstore, tensorfile
from hera.experiments import store as experiment_store
from hera.privacy.gateway import Destination
from hera.worker.server import WorkerService, local_probe
from test_dacp_job_create import JOB_ID
from test_dacp_round_commit import LOCAL
from test_dacp_round_dispatch import RoundWorld, certs  # noqa: F401
from test_dhca_dispatch import _SERVICES
from test_dhca_transfer import Bridge
from test_gateway_worker import endpoint
from test_worker_server import make_service

MIRROR_ID = "mirror-a"


@pytest.fixture
def mirror_world(conn, tmp_path, certs):
    world = RoundWorld(conn, tmp_path, certs)
    root = tmp_path / MIRROR_ID
    root.mkdir()
    base = make_service(root)
    svc = WorkerService(
        worker_id=MIRROR_ID, store=base.store, runtime=base.runtime, slot=base.slot,
        max_wall_s=base.max_wall_s, max_blob_bytes=base.max_blob_bytes,
        probe=lambda: local_probe(MIRROR_ID, "none", sandbox_ok=False, mode="mirror"),
        mode="mirror")
    bridge = Bridge(svc)
    _SERVICES.add(svc)
    host = f"{MIRROR_ID}.lan.invented"
    world.bridges[MIRROR_ID] = bridge
    world.router.bridges[host] = bridge
    world.gateway.destinations[MIRROR_ID] = Destination(MIRROR_ID, f"https://{host}:8443/v1/dhca",
                                                       worker=endpoint(certs))
    yield world, bridge
    for item in world.bridges.values():
        assert item.svc.wait_idle(10)


def _commit(world, number=1, driver=None):
    if driver is None:
        params = world.params
        world.params = lambda **kwargs: params(outer_opt="sgd", outer_lr_milli=700, **kwargs)
        try:
            driver = world.driver()
        finally:
            world.params = params
    training = driver.run_training(number)
    assert training.state is rounds.RoundState.SCREENING
    bridge = world.bridges[MIRROR_ID]
    bridge.pre_finish_requests = list(bridge.requests)
    bridge.requests.clear()
    bridge.replies.clear()
    committed = driver.finish_round(training, LOCAL)
    assert committed.state is rounds.RoundState.COMMITTED
    return driver


def _put_hashes(bridge):
    return [m.hash for m in bridge.requests if m.KIND == "blob/put"]


def test_commit_replicates_objects_then_head(mirror_world):
    world, bridge = mirror_world
    reached = []
    bridge.before = lambda message: reached.append(
        world.conn.execute("SELECT state FROM dacp_rounds WHERE job_id=? AND round=1",
                           (JOB_ID,)).fetchone()[0]) if message.KIND.startswith("blob/") else None
    driver = _commit(world)
    assert reached and set(reached) == {"COMMITTED"}
    head_hash = dstore.canonical_head(world.conn, driver.job_id)
    manifest_hash = dstore.get_job(world.conn, driver.job_id)["manifest_hash"]
    checkpoint = checkpoints.load(world.objects, head_hash)

    from hera.dacp import mirror
    ordered = mirror.objects_for(world.objects, head_hash, manifest_hash)
    assert ordered == [manifest_hash, driver.manifest.a_file, checkpoint.bundle, checkpoint.state,
                       checkpoint.momentum, checkpoint.eval_report, head_hash]
    assert all(bridge.svc.store.get(h) == world.objects.get(h) for h in ordered)
    head_uploads = []
    for h in _put_hashes(bridge):
        try:
            records.decode(bridge.svc.store.get(h), kind="dacp/head")
        except records.RecordError:
            continue
        head_uploads.append(h)
    assert len(head_uploads) == 1
    announcement = records.decode(bridge.svc.store.get(head_uploads[0]), kind="dacp/head")
    assert announcement.checkpoint == head_hash and announcement.round == checkpoint.round
    assert _put_hashes(bridge)[-1] == head_uploads[0]
    assert dstore.load_round(world.conn, driver.job_id, 0, 1).state is rounds.RoundState.COMMITTED


def test_mirror_never_receives_worker_outputs_or_private_inputs(mirror_world):
    world, bridge = mirror_world
    driver = _commit(world)
    sent = set(_put_hashes(bridge))
    job = records.decode(world.objects.get(driver.job_hash), kind="dacp/job")
    assert {job.base_model, job.train_set, job.eval_sets, job.heldout_list}.isdisjoint(sent)
    assert sent.isdisjoint(world.base_members)
    worker_outputs = {row[0] for row in world.conn.execute(
        "SELECT hash FROM artifacts WHERE origin LIKE 'worker:%'")}
    assert worker_outputs.isdisjoint(sent)
    messages = bridge.pre_finish_requests + bridge.requests
    assert all(m.KIND.startswith(("blob/", "probe")) for m in messages)
    assert not any(m.KIND == "offer" for m in messages)


def test_unreachable_mirror_does_not_fail_round_and_is_caught_up_later(mirror_world):
    world, bridge = mirror_world
    host = f"{MIRROR_ID}.lan.invented"
    world.router.dead.add(host)
    driver = _commit(world)
    assert dstore.load_round(world.conn, driver.job_id, 0, 1).state is rounds.RoundState.COMMITTED
    assert not _put_hashes(bridge)

    world.router.dead.remove(host)
    _commit(world, 2, driver)
    head_hash = dstore.canonical_head(world.conn, driver.job_id)
    chain = checkpoints.walk(world.objects, head_hash)
    for checkpoint_hash, _ in reversed(chain):
        assert bridge.svc.store.get(checkpoint_hash) == world.objects.get(checkpoint_hash)


def test_identical_deltas_under_nesterov_replicate(mirror_world):
    world, bridge = mirror_world
    driver = world.driver()  # default nesterov: round-one momentum has the tensors of the identical worker deltas
    _commit(world, driver=driver)
    head_hash = dstore.canonical_head(world.conn, driver.job_id)
    checkpoint = checkpoints.load(world.objects, head_hash)
    deltas = {row[0] for row in world.conn.execute(
        "SELECT delta_hash FROM dacp_slots WHERE job_id=? AND round=1 AND delta_hash IS NOT NULL", (JOB_ID,))}
    assert len(deltas) == 1
    (delta,) = deltas
    assert tensorfile.decode(world.objects.get(checkpoint.momentum))[0] == tensorfile.decode(
        world.objects.get(delta))[0]
    assert checkpoint.momentum != delta
    assert index.get(world.conn, delta)["origin"].startswith("worker:")
    replication = json.loads(experiment_store.events(
        world.conn, dstore.get_job(world.conn, driver.job_id)["experiment_id"])[-1]["payload_json"])
    assert replication == {"round": 1, "event": "replication", "mirrors": {MIRROR_ID: "ok"}}
    assert bridge.svc.store.get(head_hash) == world.objects.get(head_hash)
    worker_outputs = [row[0] for row in world.conn.execute("SELECT hash FROM artifacts WHERE origin LIKE 'worker:%'")]
    assert worker_outputs and not any(bridge.svc.store.has(h) for h in worker_outputs)


def test_worker_owned_checkpoint_object_refuses_replication_after_commit(mirror_world, monkeypatch):
    world, bridge = mirror_world
    driver = world.driver()
    # T37 gives every file the coordinator derives a fresh salt, so a commit no longer aliases a worker output by
    # itself (test above). Build the worker-owned object directly: the round's momentum is stored and indexed as a
    # worker output, and the commit names that object as its momentum.
    commit, put_tensors = checkpoints.commit, dacp_labels.put_tensors

    def commit_naming_a_worker_object(*args, velocity, **kwargs):
        def put(conn, store, gateway, tensors, **options):
            if tensors is not velocity:
                return put_tensors(conn, store, gateway, tensors, **options)
            owned = store.put(tensorfile.encode(tensors, salt=4095))
            index.record(conn, store, owned, kind="worker-output", label="public", origin="worker:pc-1")
            return owned

        with monkeypatch.context() as patch:
            patch.setattr(dacp_labels, "put_tensors", put)
            return commit(*args, velocity=velocity, **kwargs)

    monkeypatch.setattr(checkpoints, "commit", commit_naming_a_worker_object)
    _commit(world, driver=driver)
    head_hash = dstore.canonical_head(world.conn, driver.job_id)
    checkpoint = checkpoints.load(world.objects, head_hash)
    row = world.conn.execute("SELECT origin FROM artifacts WHERE hash=?", (checkpoint.momentum,)).fetchone()
    assert row[0].startswith("worker:")
    assert dstore.load_round(world.conn, driver.job_id, 0, 1).state is rounds.RoundState.COMMITTED
    assert not _put_hashes(bridge)
    assert '"worker-owned artifacts cannot be replicated"' in __import__(
        "hera.experiments.store", fromlist=["events"]).events(
            world.conn, dstore.get_job(world.conn, driver.job_id)["experiment_id"])[-1]["payload_json"]


def test_retry_sends_head_last_when_checkpoint_objects_are_already_present(mirror_world):
    world, bridge = mirror_world
    driver = _commit(world)
    checkpoint_hash = dstore.canonical_head(world.conn, driver.job_id)
    previous_head = _put_hashes(bridge)[-1]
    bridge.svc.store.object_path(previous_head).unlink()
    bridge.requests.clear()

    from hera.dacp import mirror
    assert mirror.replicate(world.conn, world.objects, world.gateway, driver.job_id,
                            checkpoint_hash, at=1_796_000_000.0) == {MIRROR_ID: "ok"}
    puts = _put_hashes(bridge)
    assert puts and puts[-1] == previous_head
    assert bridge.svc.store.get(previous_head)
    assert not any(m.KIND == "offer" for m in bridge.requests)


def test_replicate_skips_network_inside_an_outer_transaction(mirror_world):
    world, bridge = mirror_world
    driver = _commit(world)
    checkpoint_hash = dstore.canonical_head(world.conn, driver.job_id)
    bridge.requests.clear()
    world.conn.execute("BEGIN")
    try:
        from hera.dacp import mirror
        result = mirror.replicate(world.conn, world.objects, world.gateway, driver.job_id,
                                  checkpoint_hash, at=1_796_000_000.0)
        assert result == {MIRROR_ID: "database transaction is open"}
        assert not bridge.requests
    finally:
        world.conn.rollback()


def test_jobs_mode_worker_listed_as_mirror_receives_only_blob_requests(mirror_world):
    world, bridge = mirror_world
    bridge.svc.mode = "jobs"
    driver = _commit(world)
    assert dstore.load_round(world.conn, driver.job_id, 0, 1).state is rounds.RoundState.COMMITTED
    messages = bridge.pre_finish_requests + bridge.requests
    assert messages
    assert all(m.KIND.startswith(("blob/", "probe")) for m in messages)
    assert not any(m.KIND == "offer" for m in messages)


def test_everything_sent_is_public_and_scanned(mirror_world):
    world, bridge = mirror_world
    driver = _commit(world)
    sent = set(_put_hashes(bridge))
    assert sent
    for content_hash in sent:
        row = world.conn.execute("SELECT label,scanned_at FROM artifacts WHERE hash=?", (content_hash,)).fetchone()
        assert row is not None and row[0] == "public" and row[1] is not None
