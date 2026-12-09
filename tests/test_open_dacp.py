"""Open bugs found in src/hera/dacp/ and the DHCA worker path it uses (OPEN-BUGS.md, "Found while designing
DACP" and "Workflow hunt 2"). Each test is marked xfail(strict=True) until the bug is fixed. Hashes, ids and bytes
are invented."""
from __future__ import annotations

import array
import hashlib
import json
from types import SimpleNamespace

import pytest

from hera.artifacts import index
from hera.artifacts.store import LocalArtifactStore
from hera.dacp import aggregate, checkpoints, coordinator, labels, localrun, mirror, records, rounds, seeds, tensorfile
from hera.dacp import cli as dacp_cli
from hera.dacp import store as dstore
from hera.dacp.coordinator import RoundDriver
from hera.dhca import protocol as P
from hera.dhca import transfer
from hera.privacy import gate
from hera.privacy.labels import LabelStore
from hera.privacy.scanners import BLOCKING, default_scanners
from test_dacp_job_create import JOB_ID
from test_dacp_mirror import MIRROR_ID, _commit, mirror_world  # noqa: F401
from test_dacp_round_commit import LOCAL, fault, finish, head, start
from test_dacp_round_dispatch import WORKERS, certs, world  # noqa: F401
from test_dacp_run import event_payloads, run
from test_dacp_takeover import commit_through, importing, local_inputs, pair, poison_checkpoint, run_b  # noqa: F401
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


# ---------------------------------------------------------------- DACP-F4 (fixed by T37)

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


# ---------------------------------------------------------------- DACP-5

def _rounds(world) -> list[tuple[int, int, str]]:
    return [tuple(r) for r in world.conn.execute(
        "SELECT lineage, round, state FROM dacp_rounds WHERE job_id=? ORDER BY lineage, round", (JOB_ID,))]


def _active(world, round_no: int) -> str:
    """The checkpoint of `round_no` on the job's active chain."""
    head_hash, _ = coordinator.local_head(world.conn, JOB_ID)
    return next(h for h, cp in checkpoints.walk(world.objects, head_hash) if cp.round == round_no)


def _rollback(world, to_round: int) -> None:
    """`hera dacp rollback JOB --to-round N --by human:owner`, on the world's own database and store."""
    dacp_cli._rollback(world.conn, world.objects, SimpleNamespace(job=JOB_ID, to_round=to_round, by="human:owner"))


def test_rollback_of_a_stalled_imported_job_resumes_it_on_a_new_lineage(pair):
    a, remote, b = pair
    driver = commit_through(a, 3)
    local_inputs(a, b, driver.manifest)
    handover, _ = importing(b, remote, mirror.find_heads(remote)[0])
    # B's only worker refuses every offer: B's rounds 4, 5 and 6 are abandoned on the takeover lineage, and the job
    # stalls before B commits a checkpoint of its own.
    b.bridges["pc-3"].svc.eligible = lambda: False
    assert run_b(b, driver.manifest, None) == "stalled"
    assert _rounds(b) == [(handover.lineage, n, "ABANDONED") for n in (4, 5, 6)]
    b.bridges["pc-3"].svc.eligible = lambda: True

    target = _active(b, 2)
    _rollback(b, 2)
    # Design 6.3: the rollback resumes the stalled job, and its next round starts a new lineage from round 2.
    assert run_b(b, driver.manifest, 1) == "running", "the job stalled again without running a round"
    resumed, lineage = coordinator.local_head(b.conn, JOB_ID)
    rec = checkpoints.load(b.objects, resumed)
    assert (rec.round, rec.predecessor, rec.lineage, lineage) == (3, target, handover.lineage + 1,
                                                                   handover.lineage + 1)
    assert _rounds(b)[:3] == [(handover.lineage, n, "ABANDONED") for n in (4, 5, 6)]


def test_rollback_after_an_interrupted_imported_round_resumes_on_a_new_lineage(pair, monkeypatch):
    a, remote, b = pair
    driver = commit_through(a, 3)
    local_inputs(a, b, driver.manifest)
    handover, _ = importing(b, remote, mirror.find_heads(remote)[0])

    class Killed(Exception):
        """The coordinator process ends after B's first round has trained, before the round is screened."""

    def killed(self, round_, cfg):
        raise Killed()

    with monkeypatch.context() as patch:
        patch.setattr(RoundDriver, "finish_round", killed)
        with pytest.raises(Killed):
            run_b(b, driver.manifest, 1)
    assert _rounds(b) == [(handover.lineage, 4, "SCREENING")]

    target = _active(b, 2)
    _rollback(b, 2)
    # The pending round stays on the takeover lineage; the next round starts a new lineage from round 2.
    assert run_b(b, driver.manifest, 1) == "running"
    resumed, _ = coordinator.local_head(b.conn, JOB_ID)
    rec = checkpoints.load(b.objects, resumed)
    assert (rec.round, rec.predecessor, rec.lineage) == (3, target, handover.lineage + 1)
    assert _rounds(b)[0] == (handover.lineage, 4, "SCREENING")


def test_each_rollback_of_an_imported_job_takes_a_lineage_no_round_has_used(pair):
    a, remote, b = pair
    driver = commit_through(a, 3)
    local_inputs(a, b, driver.manifest)
    importing(b, remote, mirror.find_heads(remote)[0])
    imported = max(row["lineage"] for row in dstore.checkpoints(b.conn, JOB_ID))
    # Rolled back straight after the import, before B ran a round: the job resumes from round 2 on the lineage the
    # rollback recorded, above every imported checkpoint's.
    target = _active(b, 2)
    _rollback(b, 2)
    assert run_b(b, driver.manifest, 1) == "running"
    resumed, first = coordinator.local_head(b.conn, JOB_ID)
    rec = checkpoints.load(b.objects, resumed)
    assert (rec.round, rec.predecessor, rec.lineage) == (3, target, first) and first > imported
    # A second rollback takes the next lineage again, above the one the first rollback's round used.
    target = _active(b, 1)
    _rollback(b, 1)
    assert run_b(b, driver.manifest, 1) == "running"
    resumed, second = coordinator.local_head(b.conn, JOB_ID)
    rec = checkpoints.load(b.objects, resumed)
    assert (rec.round, rec.predecessor, rec.lineage, second) == (2, target, first + 1, first + 1)
    assert _rounds(b) == [(first, 3, "COMMITTED"), (second, 2, "COMMITTED")]


# ---------------------------------------------------------------- DACP-6

def test_the_head_committed_after_a_manual_rollback_is_the_mirrors_latest(pair):
    a, remote, b = pair
    driver = commit_through(a, 3)                    # lineage 0: rounds 1 to 3, each replicated with its head
    abandoned = mirror.find_heads(remote)[0]
    assert abandoned.round == 3
    _rollback(a, 1)
    # The next run commits round 2 from round 1 on lineage 1 and replicates it (a new driver reads the rollback).
    resumed = RoundDriver(a.conn, a.objects, a.gateway, a.dispatcher, driver.job_hash, clock_ms=a.clock,
                          wall=lambda: NOW, backend_for=driver.backend_for)
    _commit(a, 2, resumed)
    current, _ = coordinator.local_head(a.conn, JOB_ID)
    rec = checkpoints.load(a.objects, current)
    assert (rec.round, rec.lineage) == (2, 1)
    # Design 4.2: a head is superseded by a greater seq, strictly increasing per job and coordinator.
    latest = mirror.find_heads(remote)[0]
    assert latest.checkpoint == current, "the mirror's latest announcement is the abandoned round 3"
    assert latest.seq > abandoned.seq
    # `hera dacp import` takes the latest announcement, so a takeover continues A's current branch.
    local_inputs(a, b, driver.manifest)
    handover, _ = importing(b, remote, latest)
    assert handover.adopted_checkpoint == current and handover.lineage == 2


def test_head_seq_is_the_round_until_a_rollback_and_then_keeps_increasing(mirror_world):
    world, bridge = mirror_world
    driver = commit_through(world, 3)
    assert [(h.seq, h.round) for h in mirror.find_heads(bridge.svc.store)] == [(3, 3), (2, 2), (1, 1)]
    _rollback(world, 1)
    resumed = RoundDriver(world.conn, world.objects, world.gateway, world.dispatcher, driver.job_hash,
                          clock_ms=world.clock, wall=lambda: NOW, backend_for=driver.backend_for)
    for no in (2, 3, 4):
        resumed = _commit(world, no, resumed)
    # Lineage 1 passes the abandoned round 3 without a tie: every later commit announces a greater seq.
    heads = mirror.find_heads(bridge.svc.store)
    assert [(h.seq, h.round) for h in heads] == [(6, 4), (5, 3), (4, 2), (3, 3), (2, 2), (1, 1)]
    current, _ = coordinator.local_head(world.conn, JOB_ID)
    assert heads[0].checkpoint == current and checkpoints.load(world.objects, current).lineage == 1


def test_head_seq_never_passes_the_record_field(conn):
    """A seq past the head record's 16-bit field fails that replication (every mirror reports it); it never wraps."""
    def artifact(name: str) -> str:
        h = hashlib.sha256(name.encode()).hexdigest()
        conn.execute("INSERT INTO artifacts(hash,kind,size,created,label,origin) VALUES(?,?,?,?,?,?)",
                     (h, "checkpoint", 1, NOW, "public", "local:dacp"))
        return h

    state = artifact("invented state")
    last, after = artifact("invented round 65535"), artifact("invented round 1 after a rollback")
    for h, lineage, round_no in ((last, 0, 65535), (after, 1, 1)):
        dstore.insert_checkpoint(conn, checkpoint_hash=h, job_id=JOB_ID, lineage=lineage, round=round_no,
                                 predecessor=None, state_hash=state, momentum_hash=state, bundle_hash=None,
                                 origin="own", at=NOW, verified=True)
    assert mirror._seq(conn, JOB_ID, last) == 65535
    with pytest.raises(checkpoints.ChainError, match="every head sequence number"):
        mirror._seq(conn, JOB_ID, after)


# ---------------------------------------------------------------- DACP-7

def _huge_like(tensors, value: float = 3.0e38):
    """The same layout with every value 3e38, just under the float32 maximum (about 3.4e38)."""
    return {n: (tuple(shape), array.array("f", [value] * len(values))) for n, (shape, values) in tensors.items()}


def _hostile_round(a, driver, predecessor: str):
    """A round a hostile coordinator commits from one delta of 3e38 everywhere. It recomputes byte for byte, but
    its state is far above any drift cap, and the local evaluator cannot score it."""
    prev = checkpoints.load(a.objects, predecessor)
    huge = _huge_like(tensorfile.decode(a.objects.get(prev.state))[0])
    return poison_checkpoint(a, driver, predecessor, huge), huge


def test_recompute_is_false_when_the_float32_arithmetic_overflows(tmp_path):
    store = LocalArtifactStore(tmp_path / "objects")
    manifest = records.example_job()                       # nesterov: outer_lr 0.7, mu 0.9
    layout = (("l0.q_proj.b", (4, 2)),)
    zero = store.put(tensorfile.encode(tensorfile.zeros_like(layout)))
    bundle = store.put(tensorfile.encode(checkpoints.bundle_encode({0: _huge_like(tensorfile.zeros_like(layout))})))
    common = dict(job="a" * 64, state=zero, momentum=zero, lineage=0, steps_total=0, wire_bytes_total=0,
                  probe_loss_e6=0, momentum_reset=False, rejected_slots=(), coordinator_id="coord-a", salt=0)
    prev = records.CheckpointManifest(**common, round=0, accepted_slots=())
    cur = records.CheckpointManifest(**common, round=1, accepted_slots=(0,), predecessor="b" * 64, bundle=bundle,
                                     eval_report="c" * 64)
    # The new state would be 0.7 * (3e38 + 0.9 * 3e38), above the float32 maximum: the round cannot be recomputed,
    # which ends the trusted prefix (design 6.4 step 4).
    assert checkpoints.recompute(store, manifest, prev, cur) is False


def test_import_walks_back_from_a_consistent_state_it_cannot_evaluate(pair):
    a, remote, b = pair
    driver = commit_through(a, 2)                          # rounds 1 and 2: honest, replicated
    honest = mirror.find_heads(remote)[0].checkpoint
    hostile, _ = _hostile_round(a, driver, honest)
    assert mirror.replicate(a.conn, a.objects, a.gateway, JOB_ID, hostile, at=NOW) == {MIRROR_ID: "ok"}
    announced = mirror.find_heads(remote)[0]
    assert announced.checkpoint == hostile
    local_inputs(a, b, driver.manifest)
    # Design 6.4 step 5: round 3 does not pass, so the importer tries its predecessor and adopts honest round 2.
    handover, _ = importing(b, remote, announced)
    assert (handover.adopted_checkpoint, handover.verified_rounds) == (honest, 3)


def test_import_ends_the_trusted_prefix_at_a_round_whose_recompute_overflows(pair):
    a, remote, b = pair
    driver = commit_through(a, 2)
    honest = mirror.find_heads(remote)[0].checkpoint
    third, huge = _hostile_round(a, driver, honest)
    prev = checkpoints.load(a.objects, third)
    theta, velocity = (tensorfile.decode(a.objects.get(h))[0] for h in (prev.state, prev.momentum))
    # Round 4 repeats the delta. Its momentum 0.2 * 3e38 + 3e38 is above the float32 maximum, so no coordinator can
    # compute it; the hostile coordinator commits it with round 3's state and momentum.
    with pytest.raises(OverflowError):
        aggregate.aggregate_round(theta, velocity, {0: huge}, driver.manifest)
    fourth = checkpoints.commit(
        a.conn, a.objects, a.gateway, job=driver.manifest, predecessor_hash=third, theta=theta, velocity=velocity,
        deltas_by_slot={0: huge}, rejected_slots=[], eval_report_hash=prev.eval_report, probe_loss_e6=0,
        heldout=None, steps_total=prev.steps_total + 2, wire_bytes_total=0, lineage=0, coordinator_id="coord-a",
        momentum_reset=False, at=NOW)
    assert mirror.replicate(a.conn, a.objects, a.gateway, JOB_ID, fourth, at=NOW) == {MIRROR_ID: "ok"}
    announced = mirror.find_heads(remote)[0]
    assert (announced.checkpoint, announced.round) == (fourth, 4)
    local_inputs(a, b, driver.manifest)
    # Round 4 fails its recompute and ends the trusted prefix; round 3 does not pass, round 2 does.
    handover, _ = importing(b, remote, announced)
    assert (handover.adopted_checkpoint, handover.verified_rounds) == (honest, 3)


@pytest.mark.parametrize("value", [float("inf"), float("-inf"), float("nan")])
def test_recompute_is_false_for_a_bundle_that_is_not_finite(tmp_path, value):
    store = LocalArtifactStore(tmp_path / "objects")
    layout = (("l0.q_proj.b", (4, 2)),)
    zero = store.put(tensorfile.encode(tensorfile.zeros_like(layout)))
    bundle = store.put(tensorfile.encode(checkpoints.bundle_encode(
        {0: _huge_like(tensorfile.zeros_like(layout), value)})))
    common = dict(job="a" * 64, state=zero, momentum=zero, lineage=0, steps_total=0, wire_bytes_total=0,
                  probe_loss_e6=0, momentum_reset=False, rejected_slots=(), coordinator_id="coord-a", salt=0)
    prev = records.CheckpointManifest(**common, round=0, accepted_slots=())
    cur = records.CheckpointManifest(**common, round=1, accepted_slots=(0,), predecessor="b" * 64, bundle=bundle,
                                     eval_report="c" * 64)
    assert checkpoints.recompute(store, records.example_job(), prev, cur) is False


def test_a_mirrored_state_above_the_drift_cap_never_reaches_the_evaluator(pair):
    a, remote, b = pair
    driver = commit_through(a, 2)
    honest = mirror.find_heads(remote)[0].checkpoint
    hostile, _ = _hostile_round(a, driver, honest)
    assert mirror.replicate(a.conn, a.objects, a.gateway, JOB_ID, hostile, at=NOW) == {MIRROR_ID: "ok"}
    local_inputs(a, b, driver.manifest)
    handover, evaluated = importing(b, remote, mirror.find_heads(remote)[0])
    # Every round recomputes, but round 3 fails on drift before any evaluation: the evaluator is asked about round 2
    # only, which passes.
    assert evaluated == [checkpoints.load(b.objects, honest).state]
    assert (handover.adopted_checkpoint, handover.verified_rounds, handover.recomputed_ok) == (honest, 3, True)
# ---------------------------------------------------------------- DACP-9

class _StopBeforeCommit(Exception):
    pass


def _reads_as_a_card(digest: str):
    """A scanner that finds in `digest` what the default scanners find in about 1 SHA-256 hex digest in 500: a digit
    run that the payment-card rule reads as a card number (DR6 measured 40 quoted digests in 20,000)."""
    needle = digest.encode("ascii")

    def scan(data: bytes) -> list[str]:
        return ["pii:payment_card"] if needle in data else []
    return scan


def _report_named_by_commit(driver, training, monkeypatch) -> str:
    """The evaluation report hash that finishing `training` passes to `checkpoints.commit`. The commit is stopped,
    so the round's transaction rolls back and the round stays SCREENING."""
    named = []

    def stop(*_args, eval_report_hash, **_kwargs):
        named.append(eval_report_hash)
        raise _StopBeforeCommit
    with monkeypatch.context() as patch:
        patch.setattr(checkpoints, "commit", stop)
        with pytest.raises(_StopBeforeCommit):
            driver.finish_round(training, LOCAL)
    [report] = named
    return report


@pytest.mark.xfail(strict=True, raises=records.RecordError,
                   reason="OPEN BUG DACP-9: the eval report has no salt, so when its SHA-256 hex holds a digit run "
                   "the scanners block, the checkpoint record that names it has no clean salt and the round can "
                   "never commit; the evaluation is deterministic, so every resume fails the same way")
def test_round_commits_when_its_eval_report_hash_reads_as_a_card_number(world, monkeypatch):
    driver = world.driver()
    training = driver.run_training(1)
    report = _report_named_by_commit(driver, training, monkeypatch)
    before, _ = head(world)
    assert dstore.load_round(world.conn, JOB_ID, 0, 1).state is rounds.RoundState.SCREENING

    monkeypatch.setattr(world.gateway, "scanners", (*world.gateway.scanners, _reads_as_a_card(report)))
    final = driver.finish_round(dstore.load_round(world.conn, JOB_ID, 0, 1), LOCAL)
    assert final.state is rounds.RoundState.COMMITTED
    after, checkpoint = head(world)
    assert after != before and checkpoint.round == 1 and checkpoint.predecessor == before


@pytest.mark.xfail(strict=True, raises=mirror.ImportRefused,
                   reason="OPEN BUG DACP-9: the importer's own eval report has no salt, so when its SHA-256 hex holds "
                   "a digit run the scanners block, the handover record that names it has no clean salt and the "
                   "takeover is refused, the same way on every attempt")
def test_takeover_is_adopted_when_the_importers_eval_report_hash_reads_as_a_card_number(pair, monkeypatch):
    a, remote, b = pair
    driver = commit_through(a, 1)
    announced = mirror.find_heads(remote)[0]
    local_inputs(a, b, driver.manifest)
    # The import below evaluates the genesis state and the announced state; this is the report it gets.
    state = checkpoints.load(a.objects, announced.checkpoint).state
    measured = localrun.measure_unindexed(a.objects, b.gateway, announced.job, driver.manifest,
                                          (driver.manifest.genesis_state, state), mirror._EVAL_SETS, LOCAL,
                                          work_root=a.tmp)
    report = records.record_hash(measured.report)

    monkeypatch.setattr(b.gateway, "scanners", (*b.gateway.scanners, _reads_as_a_card(report)))
    handover, _ = importing(b, remote, announced)
    assert handover.adopted_checkpoint == announced.checkpoint and handover.verified_rounds == 1


# ---------------------------------------------------------------- DACP-10

def _heldout_items(world, n: int) -> None:
    """Give the world's job inputs a held-out list and a heldout eval set of `n` invented items each."""
    tasks = [f"heldout-{i:05d}" for i in range(n)]
    world.inputs["heldout_list"] = world.artifact(
        "held-out list", kind="dataset",
        data=json.dumps({"format": "hera-heldout/1", "tasks": tasks}, sort_keys=True, separators=(",", ":")).encode())
    sets, _ = tensorfile.decode_tokens(world.objects.get(world.inputs["eval_sets"]))
    sets["heldout"] = [tensorfile.Example(i, i % 2, (1, 2)) for i in range(n)]
    world.inputs["eval_sets"] = world.artifact("eval sets", kind="dataset", data=tensorfile.encode_tokens(sets))


def test_create_job_refuses_more_heldout_items_than_an_eval_report_holds(world):
    _heldout_items(world, 4097)
    with pytest.raises(ValueError, match="4096"):
        world.create()
    assert world.conn.execute("SELECT COUNT(*) FROM dacp_jobs").fetchone()[0] == 0
    assert world.conn.execute("SELECT COUNT(*) FROM experiments").fetchone()[0] == 0


def test_a_job_with_4096_heldout_items_finishes_its_heldout_round_and_final_gate(world, hera_home, monkeypatch):
    _heldout_items(world, records.HELDOUT_MAX)
    start(world, monkeypatch, rounds_max=1, eval_every=1, spot_num=0)
    assert run(world) == "finished"
    _, checkpoint = head(world)
    assert checkpoint.round == 1 and checkpoint.heldout_n == 4096
    [final] = [p["final_gate"] for p in event_payloads(world, "note") if "final_gate" in p]
    assert final["counts"]["heldout"] == final["counts"]["covered"] == 4096


# ---------------------------------------------------------------- DACP-11

_ALL_TARGETS = ("down_proj", "gate_proj", "k_proj", "o_proj", "q_proj", "up_proj", "v_proj")


def _lora_layouts(layers: int, *, out: int = 4, rank: int = 8) -> tuple[tuple, tuple]:
    """The B and A layouts `hera dacp job create` builds for layers 0 to `layers - 1` with all seven targets
    (invented small shapes)."""
    names = records.layout_names(0, layers - 1, _ALL_TARGETS)
    return tuple((f"{n}.b", (out, rank)) for n in names), tuple((f"{n}.a", (rank, out)) for n in names)


def test_create_job_refuses_a_job_whose_full_round_bundle_has_too_many_tensors(world):
    b_layout, a_layout = _lora_layouts(80)          # 560 tensors per state; eight slots make a bundle of 4480
    assert len(b_layout) <= tensorfile.MAX_TENSORS < 8 * len(b_layout)
    with pytest.raises(ValueError, match="bundle"):
        world.create(params=world.params(slots=8, layer_to=79, targets=_ALL_TARGETS),
                     b_layout=b_layout, a_layout=a_layout)
    assert world.conn.execute("SELECT COUNT(*) FROM dacp_jobs").fetchone()[0] == 0
    assert world.conn.execute("SELECT COUNT(*) FROM experiments").fetchone()[0] == 0


def test_create_job_refuses_a_job_whose_full_round_bundle_is_over_512_mib(world, monkeypatch):
    """A Llama-3.1-8B-shaped layout with all seven targets at rank 64: one 336 MiB state fits, two slots do not.
    The job is refused before any tensor file is built."""
    out = {"q_proj": 4096, "k_proj": 1024, "v_proj": 1024, "o_proj": 4096, "gate_proj": 14336, "up_proj": 14336,
           "down_proj": 4096}
    fan_in = {**dict.fromkeys(out, 4096), "down_proj": 14336}
    names = records.layout_names(0, 31, _ALL_TARGETS)
    b_layout = tuple(sorted((f"{n}.b", (out[n.split(".")[1]], 64)) for n in names))
    a_layout = tuple(sorted((f"{n}.a", (64, fan_in[n.split(".")[1]])) for n in names))
    state = tensorfile.expected_size(b_layout, 0)
    assert state <= tensorfile.MAX_BYTES < 2 * state

    def no_tensor_files(*_args, **_kwargs):
        pytest.fail("create_job started building tensor files before refusing the job")
    monkeypatch.setattr(seeds, "make_a", no_tensor_files)
    with pytest.raises(ValueError, match="bundle"):
        world.create(params=world.params(slots=2, rank=64, layer_to=31, targets=_ALL_TARGETS),
                     b_layout=b_layout, a_layout=a_layout)
    assert world.conn.execute("SELECT COUNT(*) FROM dacp_jobs").fetchone()[0] == 0


def test_create_job_refuses_a_state_name_too_long_for_its_bundle_prefix(world):
    name = "l0." + "q" * 89 + ".b"                  # 94 characters: a valid state name, 97 once prefixed with s0/
    with pytest.raises(ValueError, match="bundle"):
        world.create(params=world.params(slots=1), b_layout=((name, (4, 8)),), a_layout=((name[:-1] + "a", (8, 4)),))
    assert world.conn.execute("SELECT COUNT(*) FROM dacp_jobs").fetchone()[0] == 0


def test_a_round_whose_bundle_has_exactly_4096_tensors_commits(world, monkeypatch):
    n = tensorfile.MAX_TENSORS // 2                 # two slots that both deliver make a bundle of exactly 4096
    layouts = dict(b_layout=tuple(sorted((f"l{i}.q_proj.b", (1, 8)) for i in range(n))),
                   a_layout=tuple(sorted((f"l{i}.q_proj.a", (8, 1)) for i in range(n))))
    create = world.create
    monkeypatch.setattr(world, "create", lambda **kwargs: create(**kwargs, **layouts))
    driver = start(world, monkeypatch, spot_num=0)
    assert finish(driver).state is rounds.RoundState.COMMITTED
    _, checkpoint = head(world)
    assert checkpoint.accepted_slots == (0, 1)
    assert len(tensorfile.layout(world.objects.get(checkpoint.bundle))) == tensorfile.MAX_TENSORS


def test_bundle_layout_is_the_layout_of_the_bundle_a_full_round_writes():
    layout = (("l0.q_proj.b", (4, 2)), ("l0.v_proj.b", (4, 2)))
    zeros = tensorfile.zeros_like(layout)
    for slots in (1, 2, 8):
        written = tensorfile.encode(checkpoints.bundle_encode(dict.fromkeys(range(slots), zeros)))
        assert checkpoints.bundle_layout(layout, slots) == tensorfile.layout(written)
    for slots in (0, 9, True, "2"):
        with pytest.raises(ValueError, match="slot count"):
            checkpoints.bundle_layout(layout, slots)
