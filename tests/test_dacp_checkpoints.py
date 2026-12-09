"""T18: checkpoint chains. Toy sizes, invented numbers, a real store and index."""
import array
import dataclasses
import os

import pytest

from hera.artifacts import gc, index
from hera.artifacts.store import LocalArtifactStore
from hera.dacp import aggregate, records, rounds, seeds, tensorfile
from hera.dacp import checkpoints as CK
from hera.dacp import labels as L
from hera.dacp import store as DS
from hera.dacp.verify import Verdict
from hera.privacy.gateway import Gateway
from hera.privacy.grants import GrantStore
from hera.privacy.labels import LabelStore
from hera.privacy.scanners import BLOCKING, default_scanners
from test_dacp_job_create import JOB_ID, World as JobWorld
from test_dacp_round_commit import finish
from test_dacp_round_dispatch import certs, world  # noqa: F401

SEED = "0" * 62 + "01"
SECOND_JOB_ID = "123e4567-e89b-42d3-a456-426614174001"
B_LAYOUT = (("l0.q_proj.b", (4, 2)), ("l0.v_proj.b", (4, 2)))
A_LAYOUT = (("l0.q_proj.a", (2, 4)), ("l0.v_proj.a", (2, 4)))


class World:
    def __init__(self, conn, tmp_path, *, a_seed=SEED, job_id=None):
        self.conn = conn
        self.store = LocalArtifactStore(tmp_path / "store")
        self.gw = Gateway(conn, LabelStore(conn), GrantStore(conn), {}, scanners=default_scanners(),
                          blocking=BLOCKING, resolver=lambda h, p: ["10.0.0.5"], clock=lambda: 1000.0)
        a = L.put_tensors(conn, self.store, self.gw, seeds.make_a(bytes.fromhex(a_seed), A_LAYOUT), kind="config",
                          parents=[])
        zero = L.put_tensors(conn, self.store, self.gw, tensorfile.zeros_like(B_LAYOUT), kind="checkpoint",
                             parents=[])
        job = dataclasses.replace(records.example_job(), seed=SEED, a_file=a, genesis_state=zero, n_tensors=2,
                                  n_params=16, slots=4, min_accept=1)
        if job_id:
            job = dataclasses.replace(job, job_id=job_id)
        # stored as T21 stores it: salted, scanned and clean (`self.job` is the salted record)
        self.job_hash, self.job = L.put_record(conn, self.store, self.gw, job, kind="config", parents=[])
        self.genesis = CK.genesis(conn, self.store, self.gw, self.job_hash, self.job, B_LAYOUT, at=1.0)
        self.n = 0

    def delta(self, slot, name):
        return {n: (s, seeds.a_values(bytes.fromhex(SEED), f"{name}{slot}{n}", 8, 8)) for n, s in B_LAYOUT}

    def state(self, h, which="state"):
        rec = CK.load(self.store, h)
        return tensorfile.decode(self.store.get(getattr(rec, which)))[0]

    def round(self, prev, slots=(0, 1, 2), reset=False, tag="d", rejected=()):
        pred = CK.load(self.store, prev)
        theta = self.state(prev)
        vel = tensorfile.zeros_like(tensorfile.layout(self.store.get(pred.momentum))) if reset else self.state(prev, "momentum")
        deltas = {s: self.delta(s, f"{tag}{pred.round}") for s in slots}
        hashes = {s: L.put_tensors(self.conn, self.store, self.gw, d, kind="worker-output", parents=[])
                  for s, d in deltas.items()}
        new_theta, new_vel, _ = aggregate.aggregate_round(theta, vel, deltas, self.job)
        self.n += 1
        report = L.record_public(self.conn, self.store, f"eval report {self.n}".encode(), kind="evaluation",
                                 parents=[])
        return CK.commit(self.conn, self.store, self.gw, job=self.job, predecessor_hash=prev, theta=new_theta,
                         velocity=new_vel, deltas_by_slot=deltas, rejected_slots=rejected, eval_report_hash=report,
                         probe_loss_e6=1000 - self.n, heldout=None, steps_total=10 * self.n, wire_bytes_total=99,
                         lineage=0, coordinator_id="coord-a", momentum_reset=reset, at=2.0 + self.n,
                         delta_hashes=hashes)

    def put_rec(self, rec):
        return self.store.put(records.encode(rec))


@pytest.fixture
def w(conn, tmp_path):
    return World(conn, tmp_path)


def test_genesis_row_and_record(w):
    rec = CK.load(w.store, w.genesis)
    assert (rec.round, rec.lineage, rec.predecessor, rec.bundle, rec.job) == (0, 0, None, None, w.job_hash)
    assert rec.state == w.job.genesis_state
    row = DS.checkpoints(w.conn, w.job.job_id)[0]
    assert row["verified"] == 1 and row["origin"] == "own" and row["checkpoint_hash"] == w.genesis
    assert DS.canonical_head(w.conn, w.job.job_id) == w.genesis
    bad = dataclasses.replace(w.job, genesis_state="ab" * 32)
    with pytest.raises(ValueError):
        CK.genesis(w.conn, w.store, w.gw, w.job_hash, bad, B_LAYOUT, at=1.0)


def test_commit_then_recompute_is_true(w):
    h1 = w.round(w.genesis)
    h2 = w.round(h1, slots=(0, 2), rejected=(1, 3))
    r1, r2 = CK.load(w.store, h1), CK.load(w.store, h2)
    assert (r1.round, r2.round) == (1, 2) and r2.accepted_slots == (0, 2) and r2.rejected_slots == (1, 3)
    g = CK.load(w.store, w.genesis)
    assert CK.recompute(w.store, w.job, g, r1) and CK.recompute(w.store, w.job, r1, r2)
    assert DS.canonical_head(w.conn, w.job.job_id) == h2
    assert index.label_of(w.conn, h2).value == "public"


def test_recompute_detects_a_changed_delta(w):
    h1 = w.round(w.genesis)
    g, r1 = CK.load(w.store, w.genesis), CK.load(w.store, h1)
    bundle = CK.bundle_decode(tensorfile.decode(w.store.get(r1.bundle))[0])
    first = bundle[0]["l0.q_proj.b"]
    first[1][0] = first[1][0] + 0.5
    forged = L.put_tensors(w.conn, w.store, w.gw, CK.bundle_encode(bundle), kind="checkpoint", parents=[])
    assert not CK.recompute(w.store, w.job, g, dataclasses.replace(r1, bundle=forged))


def test_recompute_detects_a_changed_state_and_a_wrong_accepted_list(w):
    h1 = w.round(w.genesis)
    g, r1 = CK.load(w.store, w.genesis), CK.load(w.store, h1)
    theta = w.state(h1)
    theta["l0.q_proj.b"][1][0] += 1.0
    other = L.put_tensors(w.conn, w.store, w.gw, theta, kind="checkpoint", parents=[])
    assert not CK.recompute(w.store, w.job, g, dataclasses.replace(r1, state=other))
    assert not CK.recompute(w.store, w.job, g, dataclasses.replace(r1, accepted_slots=(0, 1)))
    assert not CK.recompute(w.store, w.job, g, dataclasses.replace(r1, accepted_slots=(0, 1, 2, 3)))
    assert CK.recompute(w.store, w.job, g, r1)


def test_recompute_honours_momentum_reset(w):
    h1 = w.round(w.genesis)
    h2 = w.round(h1, reset=True, tag="e")
    r1, r2 = CK.load(w.store, h1), CK.load(w.store, h2)
    assert r2.momentum_reset is True and CK.recompute(w.store, w.job, r1, r2)
    assert not CK.recompute(w.store, w.job, r1, dataclasses.replace(r2, momentum_reset=False))
    h3 = w.round(h2, tag="f")                               # the round after has the flag False and recomputes
    assert CK.recompute(w.store, w.job, r2, CK.load(w.store, h3))


def test_walk_returns_head_to_genesis(w):
    h1 = w.round(w.genesis)
    h2 = w.round(h1)
    assert [h for h, _ in CK.walk(w.store, h2)] == [h2, h1, w.genesis]


def test_walk_refusals(w):
    h1 = w.round(w.genesis)
    h2 = w.round(h1)
    # a missing predecessor object
    os.remove(w.store.object_path(h1))
    with pytest.raises(CK.ChainError):
        CK.walk(w.store, h2)
    # a round gap
    g = CK.load(w.store, w.genesis)
    gap = dataclasses.replace(CK.load(w.store, h2), predecessor=w.genesis, round=5)
    with pytest.raises(CK.ChainError):
        CK.walk(w.store, w.put_rec(gap))
    # a different job mid-chain
    mid = dataclasses.replace(CK.load(w.store, h2), predecessor=w.genesis, round=1, job="cd" * 32)
    top = dataclasses.replace(CK.load(w.store, h2), predecessor=w.put_rec(mid), round=2, salt=1)
    with pytest.raises(CK.ChainError):
        CK.walk(w.store, w.put_rec(top))
    assert g.round == 0


def test_verify_chain_returns_head_when_all_pass(w):
    h1 = w.round(w.genesis)
    h2 = w.round(h1)
    seen = []
    assert CK.verify_chain(w.store, h2, w.job, evaluate=None) == (h2, 2)
    got = CK.verify_chain(w.store, h2, w.job, evaluate=lambda s: seen.append(s) or Verdict(True))
    assert got == (h2, 2) and seen == [CK.load(w.store, h2).state]


def test_verify_chain_walks_back_when_evaluate_rejects_the_head(w):
    h1 = w.round(w.genesis)
    h2 = w.round(h1)
    bad = CK.load(w.store, h2).state
    assert CK.verify_chain(w.store, h2, w.job, evaluate=lambda s: Verdict(s != bad, "probe")) == (h1, 2)
    assert CK.verify_chain(w.store, h2, w.job, evaluate=lambda s: Verdict(False, "probe")) == (None, 2)


def test_verify_chain_stops_at_a_round_that_does_not_recompute(w):
    h1 = w.round(w.genesis)
    h2 = w.round(h1)
    forged = dataclasses.replace(CK.load(w.store, h2), accepted_slots=(0, 1))
    assert CK.verify_chain(w.store, w.put_rec(forged), w.job, evaluate=None) == (h1, 1)


def test_genesis_must_be_zero_and_a_must_match_the_seed(w, conn, tmp_path):
    h1 = w.round(w.genesis)
    assert CK.verify_chain(w.store, h1, w.job, evaluate=None) == (h1, 1)
    # a manifest that is not the chain's own is refused (step 2)
    assert CK.verify_chain(w.store, h1, dataclasses.replace(w.job, seed="0" * 62 + "02"), evaluate=None) == (None, 0)
    # a whole, self-consistent chain whose manifest names an A built from another seed (step 3)
    w2 = World(conn, tmp_path, a_seed="07" * 32, job_id="123e4567-e89b-42d3-a456-426614174001")
    h2 = w2.round(w2.genesis)
    assert CK.recompute(w2.store, w2.job, CK.load(w2.store, w2.genesis), CK.load(w2.store, h2))
    assert CK.verify_chain(w2.store, h2, w2.job, evaluate=None) == (None, 0)
    # a genesis whose state is not zero
    theta = tensorfile.zeros_like(B_LAYOUT)
    theta["l0.q_proj.b"][1][3] = 1.0
    nz = L.put_tensors(conn, w.store, w.gw, theta, kind="checkpoint", parents=[])
    g = dataclasses.replace(CK.load(w.store, w.genesis), state=nz, momentum=nz)
    job2 = dataclasses.replace(w.job, genesis_state=nz)
    chain_job = records.record_hash(job2)
    assert L.put_record(conn, w.store, w.gw, job2, kind="config", parents=[])[0] == chain_job
    g = dataclasses.replace(g, job=chain_job)
    assert CK.verify_chain(w.store, w.put_rec(g), job2, evaluate=None) == (None, 0)


def test_head_pin_moves_and_gc_keeps_the_head(w):
    h1 = w.round(w.genesis)
    jid = w.job.job_id
    CK.move_head_pin(w.conn, jid, w.genesis, at=1.0)
    assert index.is_pinned(w.conn, w.genesis)
    CK.move_head_pin(w.conn, jid, h1, at=2.0)
    assert not index.is_pinned(w.conn, w.genesis) and index.is_pinned(w.conn, h1)
    assert [p[0] for p in index.pins(w.conn, h1)] == [f"dacp:{jid}:head"]
    CK.move_head_pin(w.conn, jid, h1, at=3.0)                    # idempotent
    assert len(index.pins(w.conn, h1)) == 1
    plan = gc.plan(w.conn, w.store, now=10 ** 10)
    assert h1 not in {c.ident for c in plan.candidates}


def test_bundle_round_trip_and_refusals():
    d = {2: {"l0.q_proj.b": ((1, 2), array.array("f", [1.0, 2.0]))},
         0: {"l0.q_proj.b": ((1, 2), array.array("f", [3.0, 4.0]))}}
    enc = CK.bundle_encode(d)
    assert sorted(enc) == ["s0/l0.q_proj.b", "s2/l0.q_proj.b"]
    assert CK.bundle_decode(enc) == dict(sorted(d.items()))
    t = ((1, 2), array.array("f", [1.0, 2.0]))
    for bad in ({"l0.q_proj.b": t}, {"s8/x": t}, {"s01/x": t}, {"s1/": t}, {"sx/y": t}):
        with pytest.raises(ValueError):
            CK.bundle_decode(bad)
    with pytest.raises(ValueError):
        CK.bundle_encode({8: d[0]})


# ---------------------------------------------------------------- T37: no aliasing of derived tensor files

def test_two_jobs_on_one_layout_have_distinct_genesis_states(conn, tmp_path):
    jobs = JobWorld(conn, tmp_path)
    manifests = [records.decode(jobs.objects.get(h), kind="dacp/job")
                 for h in (jobs.create(), jobs.create(job_id=SECOND_JOB_ID))]
    geneses = [CK.load(jobs.objects, DS.canonical_head(conn, m.job_id)) for m in manifests]
    zero_files = [h for g in geneses for h in (g.state, g.momentum)]
    assert len(set(zero_files)) == 4                    # each job has its own zero state and zero momentum
    for m, g in zip(manifests, geneses, strict=True):
        assert g.state == m.genesis_state
        assert CK._genesis_ok(jobs.objects, m, g)


def test_sgd_momentum_is_reused_and_round_three_preflights(world, monkeypatch, hera_home):
    params = world.params
    monkeypatch.setattr(world, "params", lambda **kw: params(**kw, outer_opt="sgd"))
    driver = world.driver()
    for round_no in (1, 2):
        assert finish(driver, round_no).state is rounds.RoundState.COMMITTED
    chain = [rec for _, rec in CK.walk(world.objects, DS.canonical_head(world.conn, JOB_ID))]
    assert [rec.round for rec in chain] == [2, 1, 0]
    genesis = chain[-1]
    # SGD returns the velocity unchanged: every round names the genesis momentum and writes no label on it.
    assert {rec.momentum for rec in chain} == {genesis.momentum} and genesis.momentum != genesis.state
    assert LabelStore(world.conn).get(index.label_id(genesis.momentum)).derived_from == (
        index.label_id(driver.job_hash),)

    third = driver.run_training(3)
    assert [s.state for s in third.slots] == [rounds.SlotState.DELIVERED] * 2
    assert all(s.lease_job_id for s in third.slots)


def test_recompute_accepts_a_salted_state(w):
    genesis = CK.load(w.store, w.genesis)
    deltas = {s: w.delta(s, "d0") for s in (0, 1, 2)}
    theta, _velocity, _ = aggregate.aggregate_round(w.state(w.genesis), w.state(w.genesis, "momentum"), deltas,
                                                    w.job)
    # A worker output already holds the bytes the round's state has at salt 0.
    owned = w.store.put(tensorfile.encode(theta))
    index.record(w.conn, w.store, owned, kind="worker-output", label="public", origin="worker:pc-1")

    h1 = w.round(w.genesis)
    r1 = CK.load(w.store, h1)
    assert r1.state != owned and tensorfile.decode(w.store.get(r1.state))[1] > 0
    assert index.get(w.conn, r1.state)["origin"] == L.ORIGIN
    assert index.get(w.conn, owned)["origin"] == "worker:pc-1"
    assert CK.recompute(w.store, w.job, genesis, r1)
    assert CK.verify_chain(w.store, h1, w.job, evaluate=None) == (h1, 1)
