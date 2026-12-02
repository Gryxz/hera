"""T27 takeover of checkpoints replicated into another machine's local object store."""
from dataclasses import replace

import pytest

from hera.artifacts import index
from hera.dacp import aggregate, checkpoints, coordinator, labels, localrun, mirror, records, tensorfile
from hera.dacp import store as dstore
from hera.dhca.dispatch import Dispatcher
from hera.experiments import store as experiment_store
from hera.store import db
from test_dacp_job_create import COMMIT, JOB_ID
from test_dacp_mirror import MIRROR_ID, _commit, mirror_world  # noqa: F401
from test_dacp_round_commit import LOCAL
from test_dacp_round_dispatch import RoundWorld, certs  # noqa: F401
from test_dhca_dispatch import FAST, NOW


@pytest.fixture
def pair(mirror_world, tmp_path, certs, hera_home):
    a, remote = mirror_world
    path = tmp_path / "importer"
    path.mkdir()
    with db.connect(path / "state.sqlite") as conn:
        b = RoundWorld(conn, path, certs)
        yield a, remote.svc.store, b
        for endpoint in b.bridges.values():
            assert endpoint.svc.wait_idle(10)


def commit_through(a, stop):
    params = a.params
    a.params = lambda **kwargs: params(outer_opt="nesterov", outer_lr_milli=400, outer_mu_milli=200,
                                      spot_num=0, **kwargs)
    try:
        driver = a.driver()
    finally:
        a.params = params
    # Different completed step counts produce different legitimate worker deltas.
    a.bridges["pc-2"].svc.set_control("yield")
    for no in range(1, stop + 1):
        driver = _commit(a, no, driver)
    return driver


def local_inputs(a, b, manifest, *, omit=None):
    for h, kind in ((manifest.base_model, "weights"), (manifest.train_set, "dataset"),
                    (manifest.eval_sets, "dataset"), (manifest.heldout_list, "dataset"),
                    *((member, "weights") for member in a.base_members)):
        if h != omit:
            b.objects.put_file(a.objects.object_path(h), expected=h)
            labels.record_root(b.conn, b.objects, h, kind=kind, declared_public_by="human:b")
    (b.tmp / "pc-3" / "models" / manifest.base_model).mkdir(exist_ok=True)


def importing(b, mirror_store, head, *, evaluate=None):
    measured = []

    def local_evaluator(job_hash, manifest, candidates, sets):
        assert index.get(b.conn, job_hash) is None
        assert index.get(b.conn, candidates[-1]) is None
        measured.append(candidates[-1])
        return localrun.measure_unindexed(b.objects, b.gateway, job_hash, manifest, candidates, sets, LOCAL,
                                          work_root=b.tmp)

    outcome = mirror.import_chain(
        b.conn, b.objects, b.gateway, mirror_store, head, evaluate=evaluate or local_evaluator,
        coordinator_id="coord-b", declared_by="human:b", at=NOW,
        spot_key_hex="7" * 64, participants=("pc-3",), mirrors=(), target="adapter:toy", code_commit=COMMIT)
    return outcome, measured


def run_b(b, manifest, rounds):
    dispatch = Dispatcher(b.conn, b.gateway, b.objects, clock_ms=b.clock, wall=lambda: NOW,
                          sleep=b.clock.sleep, staging_dir=b.tmp / "staging",
                          lease_config=replace(FAST, ttl_ms=1000, max_lease_total_ms=manifest.round_deadline_ms,
                                               max_attempts=1))
    return coordinator.run_job(b.conn, b.objects, b.gateway, dispatch, JOB_ID, LOCAL,
                               max_rounds=rounds, clock_ms=b.clock, wall=lambda: NOW, sleep=b.clock.sleep)


def test_find_heads_ignores_non_records_and_sorts_by_job_and_descending_seq(pair):
    _, remote, _ = pair
    second = records.HeadAnnouncement(job="a" * 64, checkpoint="b" * 64, round=3, seq=3,
                                      coordinator_id="coord-a", salt=0)
    first = replace(second, round=1, seq=1)
    other = replace(first, job="c" * 64)
    remote.put(b"unrelated bytes")
    remote.put(b"x" * 4097)
    for head in (first, other, second):
        remote.put(records.encode(head))
    assert mirror.find_heads(remote) == [second, first, other]


def test_takeover_resumes_three_rounds_under_the_importers_identity(pair):
    a, remote, b = pair
    driver = commit_through(a, 6)
    head = mirror.find_heads(remote)[0]
    local_inputs(a, b, driver.manifest)
    before_messages = sum(len(bridge.requests) for bridge in (*a.bridges.values(), *b.bridges.values()))

    handover, seen = importing(b, remote, head)
    assert handover.adopted_checkpoint == head.checkpoint and handover.verified_rounds == 6
    assert handover.recomputed_ok and handover.lineage == 1
    assert handover.from_coordinator == "coord-a" and handover.to_coordinator == "coord-b"
    assert set(row["origin"] for row in dstore.checkpoints(b.conn, JOB_ID)) == {"imported"}
    assert all(row["verified"] for row in dstore.checkpoints(b.conn, JOB_ID))
    assert seen == [checkpoints.load(b.objects, head.checkpoint).state]
    assert index.get(b.conn, handover.own_eval_report)["origin"] == "local:dacp"
    local_job = dstore.get_job(b.conn, JOB_ID)
    assert local_job["spot_key"] == "7" * 64 and local_job["participants"] == ["pc-3"]
    assert experiment_store.get(b.conn, local_job["experiment_id"])["parent"] is None
    assert sum(len(bridge.requests) for bridge in (*a.bridges.values(), *b.bridges.values())) == before_messages

    assert run_b(b, driver.manifest, 3) == "running"
    continued = dstore.checkpoints(b.conn, JOB_ID)[-3:]
    assert continued[0]["predecessor"] == head.checkpoint
    assert [row["round"] for row in continued] == [7, 8, 9]
    assert all(row["lineage"] == 1 and row["origin"] == "own" for row in continued)
    latest = checkpoints.load(b.objects, dstore.canonical_head(b.conn, JOB_ID))
    assert latest.coordinator_id == "coord-b" and latest.lineage == 1


def test_tampered_state_is_refused_and_keeps_the_chain_unindexed(pair):
    a, remote, b = pair
    driver = commit_through(a, 4)
    head = mirror.find_heads(remote)[0]
    local_inputs(a, b, driver.manifest)
    state_hash = checkpoints.load(remote, head.checkpoint).state
    object_path = remote.object_path(state_hash)
    data = object_path.read_bytes()
    object_path.chmod(0o600)
    object_path.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
    with pytest.raises(mirror.ImportRefused):
        importing(b, remote, head)
    assert dstore.get_job(b.conn, JOB_ID) is None
    assert index.get(b.conn, head.job) is None and index.get(b.conn, head.checkpoint) is None


def poison_checkpoint(a, driver, predecessor, delta, *, report=None):
    prev = checkpoints.load(a.objects, predecessor)
    theta = tensorfile.decode(a.objects.get(prev.state))[0]
    velocity = tensorfile.decode(a.objects.get(prev.momentum))[0]
    new_state, new_velocity, _ = aggregate.aggregate_round(theta, velocity, {0: delta}, driver.manifest)
    successor = checkpoints.commit(
        a.conn, a.objects, a.gateway, job=driver.manifest, predecessor_hash=predecessor, theta=new_state,
        velocity=new_velocity, deltas_by_slot={0: delta}, rejected_slots=[], eval_report_hash=report or prev.eval_report,
        probe_loss_e6=0, heldout=None, steps_total=prev.steps_total + 2, wire_bytes_total=0, lineage=0,
        coordinator_id="coord-a", momentum_reset=False, at=NOW)
    assert checkpoints.recompute(a.objects, driver.manifest, prev, checkpoints.load(a.objects, successor))
    return successor


def first_delta(a, checkpoint):
    first = list(reversed(checkpoints.walk(a.objects, checkpoint)))[1][1]
    raw_bundle = tensorfile.decode(a.objects.get(first.bundle))[0]
    return next(iter(checkpoints.bundle_decode(raw_bundle).values()))


def test_consistent_poisoned_tail_is_recomputed_but_not_adopted(pair):
    a, remote, b = pair
    driver = commit_through(a, 4)
    original = dstore.canonical_head(a.conn, JOB_ID)
    forged_delta = aggregate.scale(first_delta(a, original), -10)
    predecessor = poison_checkpoint(a, driver, original, forged_delta)
    predecessor = poison_checkpoint(a, driver, predecessor, forged_delta)
    assert mirror.replicate(a.conn, a.objects, a.gateway, JOB_ID, predecessor, at=NOW) == {MIRROR_ID: "ok"}
    announced = mirror.find_heads(remote)[0]
    assert announced.round == 6
    local_inputs(a, b, driver.manifest)
    outcome, evaluated = importing(b, remote, announced)
    assert len(evaluated) == 3
    assert outcome.adopted_checkpoint == original and outcome.verified_rounds == 6 and outcome.recomputed_ok
    assert index.get(b.conn, predecessor) is None
    assert len(dstore.checkpoints(b.conn, JOB_ID)) == 5


def test_invalid_foreign_report_refuses_even_a_recomputable_tail(pair):
    a, remote, b = pair
    driver = commit_through(a, 1)
    original = dstore.canonical_head(a.conn, JOB_ID)
    forged_delta = aggregate.scale(first_delta(a, original), -10)
    malformed = labels.record_public(a.conn, a.objects, b"not an evaluation report", kind="evaluation",
                                     parents=[index.label_id(driver.job_hash)])
    later = poison_checkpoint(a, driver, original, forged_delta, report=malformed)
    assert mirror.replicate(a.conn, a.objects, a.gateway, JOB_ID, later, at=NOW) == {MIRROR_ID: "ok"}
    local_inputs(a, b, driver.manifest)
    with pytest.raises(mirror.ImportRefused):
        importing(b, remote, mirror.find_heads(remote)[0])
    assert index.get(b.conn, original) is None and dstore.get_job(b.conn, JOB_ID) is None


def test_import_requires_locally_labelled_base_model(pair):
    a, remote, b = pair
    driver = commit_through(a, 1)
    local_inputs(a, b, driver.manifest, omit=driver.manifest.base_model)
    # Both fixtures independently install the same tree. Leave the bytes on disk but remove approval.
    b.conn.execute("DELETE FROM artifacts WHERE hash=?", (driver.manifest.base_model,))
    assert b.objects.has(driver.manifest.base_model)
    with pytest.raises(mirror.ImportRefused, match=driver.manifest.base_model):
        importing(b, remote, mirror.find_heads(remote)[0])
    assert dstore.get_job(b.conn, JOB_ID) is None


def test_unbound_local_measurement_cannot_authorize_the_import(pair):
    a, remote, b = pair
    driver = commit_through(a, 1)
    local_inputs(a, b, driver.manifest)
    head = mirror.find_heads(remote)[0]

    def unbound(job_hash, manifest, candidates, sets):
        result = localrun.measure_unindexed(b.objects, b.gateway, job_hash, manifest, candidates, sets, LOCAL,
                                            work_root=b.tmp)
        return replace(result, candidates=tuple(reversed(result.candidates)))

    with pytest.raises(mirror.ImportRefused):
        importing(b, remote, head, evaluate=unbound)
    assert index.get(b.conn, head.job) is None and dstore.get_job(b.conn, JOB_ID) is None


def test_forks_stay_local_to_each_coordinator(pair):
    a, remote, b = pair
    driver = commit_through(a, 6)
    local_inputs(a, b, driver.manifest)
    handover, _ = importing(b, remote, mirror.find_heads(remote)[0])
    _commit(a, 7, driver)
    a_head = dstore.canonical_head(a.conn, JOB_ID)
    assert run_b(b, driver.manifest, 1) == "running"
    b_head = dstore.canonical_head(b.conn, JOB_ID)
    assert b_head != a_head
    assert checkpoints.load(a.objects, a_head).lineage == 0
    assert checkpoints.load(b.objects, b_head).lineage == 1
    assert checkpoints.load(b.objects, b_head).predecessor == handover.adopted_checkpoint
    assert not a.objects.has(b_head) and not b.objects.has(a_head)


def test_canonical_head_prefers_the_higher_verified_lineage(pair):
    a, remote, b = pair
    driver = commit_through(a, 2)
    local_inputs(a, b, driver.manifest)
    handover, _ = importing(b, remote, mirror.find_heads(remote)[0])
    assert run_b(b, driver.manifest, 1) == "running"
    newer = dstore.canonical_head(b.conn, JOB_ID)
    rec = checkpoints.load(b.objects, newer)
    competing = replace(rec, coordinator_id="coord-a", lineage=0)
    h = labels.record_public(b.conn, b.objects, records.encode(competing), kind="checkpoint",
                             parents=[index.label_id(rec.state)])
    dstore.insert_checkpoint(b.conn, checkpoint_hash=h, job_id=JOB_ID, lineage=0, round=rec.round,
                             predecessor=handover.adopted_checkpoint, state_hash=rec.state,
                             momentum_hash=rec.momentum, bundle_hash=rec.bundle, origin="imported",
                             at=NOW, verified=True)
    assert dstore.canonical_head(b.conn, JOB_ID) == newer
