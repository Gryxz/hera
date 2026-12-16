"""End-to-end simulation of DACP training rounds (ticket T29). Every number it prints is SIMULATED.

A spot check runs in a scenario that sets `enforce_spot_all` (every delivered slot, every round) and, with the
test flag `spot_draw=True`, by the keyed draw in any other.

Pure: no database, gateway, sandbox, clock or randomness. It drives the real `seeds`, `aggregate`, `verify`, `gate`,
`rounds`, `records`, `tensorfile` and `fake_backend` code in memory. Round `r` lasts from `r * 1000` to
`(r + 1) * 1000` simulated milliseconds; a worker delivers at the end of a round it held a lease for.

An entry with an empty `fault_rounds` applies its `fault` in every round, one that lists rounds only in those, and a
worker behaves honestly in a round no entry names. A worker named in several `SimTrainWorker` entries (same
`worker_id`) is valid only when every entry lists its rounds, the lists are pairwise disjoint and every entry has the
same `profile`; `dacp-mixed` uses that to cycle its faults. Anything else, or a `fault` not in `FAULTS`, raises
`ValueError` in `simulate` and `simulate_takeover`.
"""
from __future__ import annotations

import argparse
import hashlib
from array import array
from dataclasses import dataclass, replace

from hera.artifacts.store import ArtifactCorrupt, ArtifactNotFound
from hera.dacp import aggregate, checkpoints, gate, records, rounds, seeds, tensorfile, verify
from hera.dacp.aggregate import fl32
from hera.dacp.rounds import REv, RoundEvent, RoundState, SlotState
from hera.dacp.trainer import fake_backend

FAULTS = ("none", "nan", "flip10", "scale10", "label_flip", "zero", "replay")
SPOT_KEY = b"\x11" * 32
ROUND_MS = 1000
N_TRAIN, N_SET, N_HELDOUT = 256, 8, 40
LAYOUT = (("l0.q_proj.b", (8, 4)), ("l0.v_proj.b", (8, 4)))


@dataclass(frozen=True)
class SimTrainWorker:
    worker_id: str
    fault: str = "none"
    fault_rounds: tuple[int, ...] = ()
    profile: tuple[tuple[int, int], ...] = ()          # (from_ms, speed); speed 0 = asleep, as dhca.sim.SimWorker


@dataclass(frozen=True)
class Scenario:
    name: str
    workers: tuple[SimTrainWorker, ...]
    manifest: records.JobManifest
    rounds: int
    layout: tuple
    enforce_spot_all: bool = False


@dataclass(frozen=True)
class Result:
    trace: tuple[str, ...]
    losses_e6: tuple[int, ...]
    losses_e6_initial: int
    rejected: tuple[tuple[int, str, str], ...]          # (round, worker, reason)
    spots: tuple[tuple[int, str, int, int, bool], ...]  # (round, worker, evaluator norm_e6, rel_l2_e6, ok)
    committed: int
    rolled_back: int
    abandoned: int
    final_decision: object
    state_sha256: str


@dataclass(frozen=True)
class Result2:
    verified_rounds: int
    adopted_head: str | None
    adopted_round: int | None
    initial_loss_e6: int
    final_loss_e6: int | None
    continued_rounds: int
    lineage: int | None


def _speed(profile, t: int) -> int:
    speed = profile[0][1] if profile else 1
    for start, s in profile:
        if start <= t:
            speed = s
    return speed


def _sleep_in(profile, after: int, end: int):
    """First time in (after, end) where an awake worker falls asleep, or None."""
    for start, s in profile:
        if s == 0 and after < start < end and _speed(profile, after) > 0:
            return start
    return None


def _negated(t):
    return {n: (tuple(sh), array("f", (-x for x in arr))) for n, (sh, arr) in t.items()}


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _check_workers(workers) -> None:
    """Refuse a worker list that `_Run.entry` or the profile lookup would read silently wrong (the module docstring's
    rule)."""
    for w in workers:
        if w.fault not in FAULTS:
            raise ValueError(f"unknown fault {w.fault!r} for worker {w.worker_id!r}; known: {', '.join(FAULTS)}")
    for wid in dict.fromkeys(w.worker_id for w in workers):
        entries = [w for w in workers if w.worker_id == wid]
        if len(entries) < 2:
            continue
        if not all(e.fault_rounds for e in entries):
            raise ValueError(f"worker {wid!r} has {len(entries)} entries: each needs a non-empty fault_rounds")
        seen: set[int] = set()
        for e in entries:
            both = seen & set(e.fault_rounds)
            if both:
                raise ValueError(f"worker {wid!r}: the fault_rounds of its entries overlap in rounds {sorted(both)}")
            seen |= set(e.fault_rounds)
        if any(e.profile != entries[0].profile for e in entries):
            raise ValueError(f"worker {wid!r}: its entries have different profiles")


class _Run:
    def __init__(self, sc: Scenario, restart_rule: bool, no_verification: bool, spot_draw: bool):
        _check_workers(sc.workers)
        self.sc, self.m = sc, sc.manifest
        self.spot_draw = spot_draw
        self.restart_rule, self.bypass = restart_rule, no_verification
        self.backend = fake_backend.Backend()
        self.job_b = records.encode(self.m)
        self.seed = bytes.fromhex(self.m.seed)
        self.train = tuple(tensorfile.Example(i, i % 2, (1, 2, 3 + i % 5)) for i in range(N_TRAIN))
        mk = lambda base: tuple(tensorfile.Example(base + i, i % 2, (1, 2, 3)) for i in range(N_SET))
        self.sets = {"probe": mk(0), "canary": mk(100), "regress": mk(200)}
        self.ids = sorted({w.worker_id for w in sc.workers})
        self.profile = {i: next(w.profile for w in sc.workers if w.worker_id == i) for i in self.ids}
        self.genesis = tensorfile.zeros_like(sc.layout)
        self.head, self.velocity = self.genesis, tensorfile.zeros_like(sc.layout)
        self.prev_rolled_back = False
        self.last: dict[str, tuple[bytes, bytes]] = {}
        self.trace: list[str] = []
        self.rejected: list[tuple[int, str, str]] = []
        self.spots: list[tuple[int, str, int, int, bool]] = []
        self.counts = {"committed": 0, "rolled_back": 0, "abandoned": 0}
        self.on_commit = None

    # ---- scoring (the fake backend measures the state itself)
    def score(self, candidates, sets=("probe", "canary", "regress")):
        out = self.backend.evaluate(None, self.m, {}, candidates, {k: self.sets[k] for k in sets})
        return [records.CandidateScore(**{**s, "heldout_pass": tuple(s["heldout_pass"])}) for s in out]

    # ---- one event through the real state machine, logging each kind it returns
    def feed(self, ev: RoundEvent, worker: str = "", reason: str = "") -> None:
        before = self.rd.slots
        out = rounds.step(self.rd, ev, deadline_ms=self.m.round_deadline_ms, min_accept=self.m.min_accept,
                          enforce=self.m.enforce)
        self.rd = out.round
        dropped = [s.slot for s, b in zip(out.round.slots, before)
                   if s.state == SlotState.DROPPED and b.state != SlotState.DROPPED]
        for kind in out.log:
            slot = ev.slot
            if kind == "slot_dropped" and ev.kind == REv.TICK:
                slot = dropped.pop(0)
            tag = ""
            if slot >= 0:
                tag = f" slot={slot} worker={worker or ev.worker_id or _slot(before, slot).worker_id}"
            tag += f" reason={reason}" if reason and kind in ("slot_rejected", "slot_rejected_would", "slot_replaced",
                                                            "slot_replaced_would") else ""
            self.trace.append(f"r{self.rd.round:02d} {kind}{tag}")

    def fill(self, now: int) -> None:
        busy = {s.worker_id for s in self.rd.slots
                if s.state in (SlotState.LEASED, SlotState.DELIVERED, SlotState.SCREENED, SlotState.ACCEPTED)}
        for w in self.ids:
            free = [s for s in self.rd.slots if s.state == SlotState.OPEN and w not in s.excluded]
            if not free or w in busy or _speed(self.profile[w], now) == 0:
                continue
            s = free[0]
            self.feed(RoundEvent(REv.ASSIGN, now, slot=s.slot, worker_id=w,
                                 lease_job_id=f"lease-{self.rd.round}-{s.slot}-{s.attempt + 1}"))
            self.leased_at[s.slot] = now
            busy.add(w)

    # ---- what a worker returns
    def entry(self, worker: str, r: int):
        for w in self.sc.workers:
            if w.worker_id == worker and (not w.fault_rounds or r in w.fault_rounds):
                return w
        return None

    def deliver(self, r: int, slot) -> tuple:
        """(delta bytes, receipt bytes, round spec, its hash, the honest run, shard) for the leased worker."""
        m = self.m
        window = seeds.slot_window(self.seed, N_TRAIN, round=r, slot=slot.slot, slots=m.slots, steps_h=m.steps_h,
                                   batch=m.batch)
        examples = tensorfile.select(self.train, sorted(window))      # an HTK1 file lists ascending ids
        spec = records.RoundSpec(job=_sha(self.job_b), base_checkpoint=_sha(b"head:%d" % (r - 1)),
                                 state=_sha(tensorfile.encode(self.head)),
                                 shard=_sha(tensorfile.encode_tokens({"train": examples})), round=r, slot=slot.slot,
                                 attempt=slot.attempt - 1, steps_h=m.steps_h, shard_examples=len(examples), salt=0)
        spec_hash = _sha(records.encode(spec))
        e = self.entry(slot.worker_id, r)
        fault = e.fault if e else "none"
        honest = self.run_train(self.head, examples)
        if fault == "label_flip":
            flipped = self.run_train(_negated(self.head), examples)
            res = flipped
            delta = aggregate.sub(_negated(flipped["b"]), self.head)
        else:
            res = honest
            delta = aggregate.sub(honest["b"], self.head)
        if fault == "nan":
            first = sorted(delta, key=lambda n: n.encode("ascii"))[0]
            delta[first][1][0] = float("nan")
        elif fault == "flip10":
            delta = aggregate.scale(delta, -10.0)
        elif fault == "scale10":
            delta = aggregate.scale(delta, 10.0)
        elif fault == "zero":
            delta = tensorfile.zeros_like(self.sc.layout)
        if fault == "replay" and slot.worker_id in self.last:
            data, receipt = self.last[slot.worker_id]
        else:
            data = tensorfile.encode(delta)
            receipt = records.encode(records.TrainReceipt(
                job=_sha(self.job_b), round_spec=spec_hash, state=spec.state, delta=_sha(data), round=r,
                slot=slot.slot, steps_done=res["steps_done"], examples=res["examples"], tok_count=res["tok_count"],
                loss_first_e6=res["loss_first_e6"], loss_last_e6=res["loss_last_e6"], wall_ms=0, peak_mem_mb=1,
                backend="fake", compute_dtype="fp32", trainer_version="1", yielded=False))
        self.last[slot.worker_id] = (data, receipt)
        return data, receipt, spec, spec_hash, honest, examples

    def run_train(self, state, examples):
        return self.backend.train(None, self.m, {}, state, examples, lambda: "")

    # ---- one round
    def play(self, r: int) -> None:
        m = self.m
        start, end = r * ROUND_MS, (r + 1) * ROUND_MS
        self.rd = rounds.Round(round=r, state=RoundState.PLANNED,
                               slots=tuple(rounds.Slot(i, SlotState.OPEN) for i in range(m.slots)))
        self.leased_at: dict[int, int] = {}
        self.feed(RoundEvent(REv.START, start))
        self.fill(start)
        while True:                                                       # a worker falling asleep loses its lease
            due = [(t, s.slot) for s in self.rd.slots if s.state == SlotState.LEASED
                   for t in [_sleep_in(self.profile[s.worker_id], self.leased_at[s.slot], end)] if t is not None]
            if not due:
                break
            t, idx = min(due)
            s = _slot(self.rd.slots, idx)
            self.feed(RoundEvent(REv.LEASE_ENDED, t, slot=idx, status="expired", lease_job_id=s.lease_job_id),
                      s.worker_id)
            self.fill(t)
        held = {}
        for s in self.rd.slots:
            if s.state == SlotState.LEASED:
                held[s.slot] = self.deliver(r, s)
                self.feed(RoundEvent(REv.DELIVERED, end - 1, slot=s.slot), s.worker_id)
        self.feed(RoundEvent(REv.TICK, end))
        self.finish(r, end, held)

    def finish(self, r: int, now: int, held: dict) -> None:
        m = self.m
        layout_ = self.sc.layout
        size = tensorfile.expected_size(layout_, 0)
        for s in [x for x in self.rd.slots if x.state == SlotState.DELIVERED]:         # layer 1: screening
            data, receipt, spec, spec_hash, _h, _e = held[s.slot]
            v = (verify.Verdict(True) if self.bypass else
                 verify.screen(data, receipt, round_spec_hash=spec_hash, round_spec=spec, manifest=m,
                               layout_=layout_, expected_size=size))
            self.verdict(RoundEvent(REv.SCREEN, now, slot=s.slot, status="ok" if v.ok else "reject",
                                    reason=v.reason), s)
        screened = [x for x in self.rd.slots if x.state == SlotState.SCREENED]
        deltas = {x.slot: tensorfile.decode(held[x.slot][0])[0] for x in screened}
        if screened:                                                                   # layer 2: the probe
            cands = [_add(self.head, deltas[x.slot]) for x in screened]
            scores = self.score([self.head, *cands], ("probe", "canary"))
            for x, sc_ in zip(screened, scores[1:]):
                v = verify.Verdict(True) if self.bypass else verify.probe_verdict(sc_, scores[0], m)
                self.verdict(RoundEvent(REv.PROBE, now, slot=x.slot, status="ok" if v.ok else "reject",
                                        reason=v.reason), x)
        ok = [x for x in self.rd.slots if x.state == SlotState.ACCEPTED]               # layer 3: the spot check
        if ok and (self.sc.enforce_spot_all or self.spot_draw):
            drawn = ([x.slot for x in ok] if self.sc.enforce_spot_all else
                     [d for d in [seeds.spot_draw(SPOT_KEY, m.job_id, r, [x.slot for x in ok], m.spot_num,
                                                  m.spot_den)] if d is not None])
            for idx in drawn:
                x = _slot(self.rd.slots, idx)
                evaluator = held[idx][4]                                               # an honest fake run
                evaluator_delta = aggregate.sub(evaluator["b"], self.head)
                v, rel = verify.spot_verdict(deltas[idx], evaluator_delta, m)
                self.spots.append((r, x.worker_id, aggregate.to_e6(aggregate.norm(evaluator_delta)), rel, v.ok))
                self.verdict(RoundEvent(REv.SPOT, now, slot=idx, status="ok" if v.ok else "reject", reason=v.reason),
                             x)
                if not v.ok and m.enforce:
                    deltas[idx] = evaluator_delta
        self.feed(RoundEvent(REv.EVAL1_DONE, now))
        state = self.rd.state
        if state == RoundState.ABANDONED:
            self.counts["abandoned"] += 1
            return
        accepted = {x.slot: deltas[x.slot] for x in self.rd.slots if x.state == SlotState.ACCEPTED}
        reset = self.restart_rule and self.prev_rolled_back
        velocity = tensorfile.zeros_like(layout_) if reset else self.velocity
        theta, vel, _info = aggregate.aggregate_round(self.head, velocity, accepted, m)
        head_s, new_s = self.score([self.head, theta])
        v = (verify.Verdict(True) if self.bypass else
             gate.round_gate(new_s, head_s, self.genesis_regress, aggregate.to_e6(aggregate.norm(theta)), m))
        self.feed(RoundEvent(REv.GATE, now, status="ok" if v.ok else "reject", reason=v.reason))
        state = self.rd.state
        self.prev_rolled_back = state == RoundState.ROLLED_BACK
        if state == RoundState.COMMITTED:
            self.head, self.velocity = theta, vel
            self.counts["committed"] += 1
            if self.on_commit is not None:
                self.on_commit(accepted, reset)
        else:
            self.counts["rolled_back"] += 1

    def verdict(self, ev: RoundEvent, slot) -> None:
        self.feed(ev, slot.worker_id, ev.reason)
        now = _slot(self.rd.slots, slot.slot)
        if now.state == SlotState.REJECTED:
            self.rejected.append((self.rd.round, slot.worker_id, ev.reason))
        elif now.worker_id == "local" and slot.worker_id != "local":
            self.rejected.append((self.rd.round, slot.worker_id, "spot"))


def _slot(slots, idx: int):
    return next(s for s in slots if s.slot == idx)


def _add(theta, delta):
    return {n: (tuple(theta[n][0]), array("f", (fl32(a + b) for a, b in zip(theta[n][1], delta[n][1]))))
            for n in theta}


def simulate(sc: Scenario, *, restart_rule: bool = True, no_verification: bool = False,
             spot_draw: bool = False) -> Result:
    """Run `sc`. The keyword flags are for tests: `restart_rule=False` drops the zero-momentum restart after a
    rolled-back round; `no_verification=True` skips screening, the probe and the gate (clipping stays on);
    `spot_draw=True` also runs the keyed spot-check draw (`SPOT_KEY`, the manifest's ratio) in scenarios that do not
    check every slot every round. Off by default: see the T29 question in docs/dev-notes/DACP-LEDGER.md."""
    run = _Run(sc, restart_rule, no_verification, spot_draw)
    scores = run.score([run.genesis])
    initial = scores[0].probe_loss_e6
    run.genesis_regress = scores[0].regress_loss_e6
    losses = []
    for r in range(1, sc.rounds + 1):
        run.play(r)
        losses.append(run.score([run.head])[0].probe_loss_e6)
    run.sets["heldout"] = tuple(tensorfile.Example(300 + i, 0, (1, 2, 3)) for i in range(N_HELDOUT))
    base, new = run.score([run.genesis, run.head], ("probe", "heldout"))
    ids = [f"h{i:02d}" for i in range(N_HELDOUT)]
    decision = gate.final_gate(list(new.heldout_pass), list(base.heldout_pass), ids, _sha(b"heldout:" + run.job_b))
    return Result(trace=tuple(run.trace), losses_e6=tuple(losses), losses_e6_initial=initial,
                  rejected=tuple(run.rejected), spots=tuple(run.spots), committed=run.counts["committed"],
                  rolled_back=run.counts["rolled_back"], abandoned=run.counts["abandoned"], final_decision=decision,
                  state_sha256=_sha(tensorfile.encode(run.head)))


class _MemoryStore:
    def __init__(self):
        self.objects: dict[str, bytes] = {}

    def put(self, data: bytes) -> str:
        key = _sha(data)
        self.objects[key] = data
        return key

    def get(self, key: str) -> bytes:
        if key not in self.objects:
            raise ArtifactNotFound(key)
        data = self.objects[key]
        if _sha(data) != key:
            raise ArtifactCorrupt(key)
        return data

    def has(self, key: str) -> bool:
        return key in self.objects


def simulate_takeover(sc: Scenario, *, takeover_round: int, tamper: str = "none") -> Result2:
    if type(takeover_round) is not int or not 2 <= takeover_round <= sc.rounds:
        raise ValueError("takeover_round must be between 2 and the scenario round count")
    if tamper not in ("none", "state", "poison"):
        raise ValueError("unknown takeover tampering")
    if tamper == "poison" and takeover_round < 3:
        raise ValueError("poison needs a prior honest round")
    objects = _MemoryStore()
    initial_state = objects.put(tensorfile.encode(tensorfile.zeros_like(sc.layout)))
    a_file = objects.put(tensorfile.encode(seeds.make_a(bytes.fromhex(sc.manifest.seed), sc.layout)))
    manifest = replace(sc.manifest, genesis_state=initial_state, a_file=a_file)
    sc = replace(sc, manifest=manifest)
    job_hash = objects.put(records.encode(manifest))
    initial = records.CheckpointManifest(job=job_hash, state=initial_state, momentum=initial_state,
        round=0, lineage=0, steps_total=0, wire_bytes_total=0, probe_loss_e6=0, momentum_reset=False,
        accepted_slots=(), rejected_slots=(), coordinator_id=manifest.coordinator_id, salt=0)
    heads = [objects.put(records.encode(initial))]
    evaluator = _Run(sc, True, False, False)
    genesis_score = evaluator.score([evaluator.genesis])[0]
    evaluator.genesis_regress = genesis_score.regress_loss_e6
    report = objects.put(b"simulated evaluation")
    first_window = seeds.slot_window(evaluator.seed, N_TRAIN, round=1, slot=0, slots=manifest.slots,
                                     steps_h=manifest.steps_h, batch=manifest.batch)
    first_examples = tensorfile.select(evaluator.train, sorted(first_window))
    first_run = evaluator.run_train(evaluator.genesis, first_examples)
    poison_delta = aggregate.scale(aggregate.sub(first_run["b"], evaluator.genesis), -10.0)

    def save(run, accepted, reset, lineage):
        bundle = objects.put(tensorfile.encode(checkpoints.bundle_encode(accepted)))
        state = objects.put(tensorfile.encode(run.head))
        momentum = objects.put(tensorfile.encode(run.velocity))
        checkpoint = records.CheckpointManifest(job=job_hash, state=state, momentum=momentum,
            predecessor=heads[-1], bundle=bundle, eval_report=report,
            round=checkpoints.load(objects, heads[-1]).round + 1, lineage=lineage,
            steps_total=0, wire_bytes_total=0, probe_loss_e6=0, momentum_reset=reset,
            accepted_slots=tuple(sorted(accepted)), rejected_slots=(),
            coordinator_id=manifest.coordinator_id if lineage == 0 else "coord-b",
            salt=0)
        heads.append(objects.put(records.encode(checkpoint)))

    evaluator.on_commit = lambda accepted, reset: save(evaluator, accepted, reset, 0)
    honest_rounds = takeover_round - 2 if tamper == "poison" else takeover_round
    for r in range(1, honest_rounds + 1):
        evaluator.play(r)
    if tamper == "poison":
        for _ in range(2):
            poisoned = {0: poison_delta}
            evaluator.head, evaluator.velocity, _ = aggregate.aggregate_round(
                evaluator.head, evaluator.velocity, poisoned, manifest)
            save(evaluator, poisoned, False, 0)
    if tamper == "state":
        rec = checkpoints.load(objects, heads[len(heads) // 2])
        changed = aggregate.scale(tensorfile.decode(objects.get(rec.state))[0], -1.0)
        objects.objects[rec.state] = tensorfile.encode(changed)

    def local_gate(state_hash):
        state = tensorfile.decode(objects.get(state_hash))[0]
        score = evaluator.score([state])[0]
        return gate.round_gate(score, genesis_score, genesis_score.regress_loss_e6,
                               aggregate.to_e6(aggregate.norm(state)), manifest)

    adopted, matched = checkpoints.verify_chain(objects, heads[-1], manifest, evaluate=local_gate)
    if adopted is None:
        return Result2(matched, None, None, genesis_score.probe_loss_e6, None, 0, None)
    record = checkpoints.load(objects, adopted)
    b_sc = replace(sc, workers=(SimTrainWorker("b1"), SimTrainWorker("b2")), enforce_spot_all=False)
    b = _Run(b_sc, True, False, False)
    b.head = tensorfile.decode(objects.get(record.state))[0]
    b.velocity = tensorfile.decode(objects.get(record.momentum))[0]
    b.genesis_regress = genesis_score.regress_loss_e6
    heads.append(adopted)
    b.on_commit = lambda accepted, reset: save(b, accepted, reset, 1)
    for r in range(takeover_round + 1, sc.rounds + 1):
        b.play(r)
    final_loss = b.score([b.head])[0].probe_loss_e6
    return Result2(matched, adopted, record.round, genesis_score.probe_loss_e6, final_loss,
                   sc.rounds - takeover_round, 1)


def _cycle(worker_id: str, rounds_: int) -> tuple[SimTrainWorker, ...]:
    order = ("nan", "scale10", "label_flip", "replay")
    return tuple(SimTrainWorker(worker_id, f, tuple(r for r in range(1, rounds_ + 1) if (r - 1) % 4 == k))
                 for k, f in enumerate(order))


def scenarios() -> dict[str, Scenario]:
    def sc(name, workers, *, enforce=True, spot_all=False):
        job = records.example_job(slots=3, n_tensors=2, n_params=64, round_deadline_ms=1000, enforce=enforce)
        return Scenario(name, tuple(workers), job, 30, LAYOUT, spot_all)

    honest = [SimTrainWorker("w1"), SimTrainWorker("w2")]
    corrupt = [*honest, SimTrainWorker("w3", "flip10")]
    return {s.name: s for s in (
        sc("dacp-honest", [*honest, SimTrainWorker("w3")]),
        sc("dacp-corrupt", corrupt),
        sc("dacp-mixed", [*honest, *_cycle("w3", 30)]),
        sc("dacp-lazy", [*honest, SimTrainWorker("w3", "zero")], spot_all=True),
        sc("dacp-churn", [SimTrainWorker("w1"), SimTrainWorker("w2", profile=((0, 1000), (5000, 0), (10000, 1000))),
                          SimTrainWorker("w3", profile=((0, 1000), (12500, 0), (12600, 1000), (20500, 0),
                                                        (20600, 1000)))]),
        sc("dacp-calibration", corrupt, enforce=False),
    )}


def summary(name: str, r: Result) -> str:
    kinds: dict[str, int] = {}
    for _, _, why in r.rejected:
        kinds[why] = kinds.get(why, 0) + 1
    return (f"scenario {name} (SIMULATED): {len(r.losses_e6)} rounds, committed {r.committed}, rolled back "
            f"{r.rolled_back}, abandoned {r.abandoned}\n"
            f"probe loss {r.losses_e6_initial} -> {r.losses_e6[-1]} (millionths)\n"
            f"rejected {len(r.rejected)}: " + (", ".join(f"{k} {v}" for k, v in sorted(kinds.items())) or "none") + "\n"
            f"final gate {r.final_decision.action}; state sha256 {r.state_sha256}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m hera.dacp.sim", description="DACP training simulation (SIMULATED).")
    ap.add_argument("--scenario", help="scenario name")
    ap.add_argument("--trace", action="store_true", help="print the event trace too")
    a = ap.parse_args(argv)
    known = scenarios()
    if not a.scenario:
        for n in known:
            print(n)
        return 0
    if a.scenario not in known:
        print(f"unknown scenario {a.scenario!r}; known: {', '.join(known)}")
        return 2
    r = simulate(known[a.scenario])
    print(summary(a.scenario, r))
    if a.trace:
        print("\n".join(r.trace))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
