"""Deterministic discrete-event scheduler simulator (DHCA v2 section 3; architecture section 5).

Every number this module produces is SIMULATED from invented scenarios, never measured.

Model, kept small on purpose:
- All jobs arrive at t = 0. One attempt per worker at a time (`max_concurrent` = 1).
- A worker's true behaviour is a piecewise profile of (from_ms, speed_permille); speed 0 means
  asleep (no heartbeats, no progress). The coordinator only sees the snapshot (`WorkerView`):
  its benchmark, never the live speed.
- An attempt first spends L_i + b_j/B_i of awake time, then does `work_ms * 1000` units at the
  live speed. A silence (sleep or crash) of `lease_detect_ms` (D) loses the attempt: the lease
  expires D after the silence began. A shorter sleep only stalls it.
- A worker silent for D or longer is unreachable until it wakes; nothing is dispatched to it.
- A flaky worker crashes an attempt with probability `crash_permille`, at a point in its work;
  both are drawn from SHA-256 of (seed, job, worker, attempt number), so outcomes do not depend
  on the policy or on Python's hash seed, and the module needs no random generator.
- A returned result is accepted on arrival (no correctness failures in this model); the job
  completes `verify_ms` later. Other attempts of that job are cancelled at once.

Policies:
- `tuple_rank`: one global FIFO queue; at each event the head jobs go to the first idle worker
  in their DHCA section 3 ranked list (busy -> next in the frozen list).
- `ec_rank`: section 5.2 batch plan at t = 0 into per-worker queues by argmin E[C_ij]; a lost
  job, or a job queued on a worker that became unreachable, is re-ranked with the recorded
  backlog and the updated Beta posterior.
- `late_backup`: `ec_rank` plus section 5.6 LATE backups on idle workers, evaluated only at
  coordinator ticks every `tick_ms`.

Run `python -m hera.dhca.sim --scenario NAME` (or `--list`)."""
from __future__ import annotations

import argparse
import hashlib
import heapq
import sys
from dataclasses import dataclass, field

from . import policies as P
from .policies import GIB, JobSpec, WorkerView

POLICIES = ("tuple_rank", "ec_rank", "late_backup")

# event priorities within one timestamp: reachability first, then attempt ends, then ticks
_REACH, _END, _TICK = 0, 1, 2


@dataclass(frozen=True)
class SimWorker:
    view: WorkerView                              # what the coordinator sees (prior in alpha/beta)
    profile: tuple[tuple[int, int], ...] = ()     # true (from_ms, speed_permille); () = bench, always
    crash_permille: int = 0

    def segments(self) -> tuple[tuple[int, int], ...]:
        prof = self.profile or ((0, self.view.bench_permille),)
        if prof[0][0] != 0:
            raise ValueError(f"{self.view.worker_id}: profile must start at 0")
        for (a, s), (b, t) in zip(prof, prof[1:]):
            if b <= a or s == t:
                raise ValueError(f"{self.view.worker_id}: profile must be increasing, no repeats")
        return prof


@dataclass(frozen=True)
class Scenario:
    name: str
    description: str
    workers: tuple[SimWorker, ...]
    jobs: tuple[JobSpec, ...]
    lease_detect_ms: int = 30_000
    verify_ms: int = 0
    tick_ms: int = 5_000
    margin_ms: int = 5_000
    min_elapsed_ms: int = 10_000
    backup_percent: int = P.BACKUP_CAP_PERCENT
    seed: int = 1
    horizon_ms: int = 100_000_000


@dataclass
class Result:
    policy: str
    makespan_ms: int | None                       # None if some job never finished
    completions: dict[str, int]
    lost_attempts: int
    backups: int
    trace: list[str] = field(default_factory=list)

    @property
    def mean_ms(self) -> int | None:
        if self.makespan_ms is None or not self.completions:
            return None
        return sum(self.completions.values()) // len(self.completions)

    def trace_text(self) -> str:
        return "\n".join(self.trace) + "\n"


@dataclass
class _Attempt:
    aid: int
    job_id: str
    worker_id: str
    start: int
    overhead: int
    work_units: int
    crash_units: int | None
    end_kind: str                                 # "done" or "lost"
    end_time: int
    backup: bool
    live: bool = True


def draw_permille(seed: int, *parts: str) -> int:
    """Policy-independent, hash-seed-independent draw in [0, 1000)."""
    h = hashlib.sha256(":".join((str(seed),) + parts).encode()).digest()
    return int.from_bytes(h[:8], "big") % 1000


def _seg_index(prof: tuple[tuple[int, int], ...], t: int) -> int:
    i = 0
    while i + 1 < len(prof) and prof[i + 1][0] <= t:
        i += 1
    return i


def attempt_outcome(prof: tuple[tuple[int, int], ...], start: int, overhead: int,
                    work_units: int, crash_units: int | None, d_ms: int) -> tuple[str, int]:
    """Walk the true profile: ("done", arrival time) or ("lost", lease expiry time)."""
    target = work_units if crash_units is None else crash_units
    t, ov, done, i = start, overhead, 0, _seg_index(prof, start)
    while True:
        seg_end = prof[i + 1][0] if i + 1 < len(prof) else None
        speed = prof[i][1]
        if speed == 0:
            if seg_end is None or seg_end - t >= d_ms:
                return ("lost", t + d_ms)
            t, i = seg_end, i + 1
            continue
        if ov > 0:
            use = ov if seg_end is None else min(ov, seg_end - t)
            t, ov = t + use, ov - use
            if ov > 0:
                t, i = seg_end, i + 1  # type: ignore[assignment]
                continue
            if seg_end is not None and t >= seg_end:
                i += 1
                continue
        need = target - done
        dt = -(-need // speed) if need > 0 else 0
        if seg_end is None or t + dt <= seg_end:
            t += dt
            return ("lost", t + d_ms) if crash_units is not None else ("done", t)
        done += (seg_end - t) * speed
        t, i = seg_end, i + 1


def progress_at(prof: tuple[tuple[int, int], ...], start: int, overhead: int,
                target: int, now: int) -> int:
    """Work units done by `now` (what the last heartbeat reported); frozen while silent."""
    t, ov, done, i = start, overhead, 0, _seg_index(prof, start)
    while t < now and done < target:
        seg_end = prof[i + 1][0] if i + 1 < len(prof) else None
        stop = now if seg_end is None else min(now, seg_end)
        speed = prof[i][1]
        if speed > 0:
            span = stop - t
            if ov > 0:
                use = min(ov, span)
                ov, t, span = ov - use, t + use, span - use
            done = min(target, done + span * speed)
        t = stop
        if seg_end is not None and t >= seg_end:
            i += 1
    return done


def _reach_events(sw: SimWorker, d_ms: int) -> list[tuple[int, bool]]:
    prof = sw.segments()
    out = []
    for k, (a, s) in enumerate(prof):
        if s != 0:
            continue
        b = prof[k + 1][0] if k + 1 < len(prof) else None
        if b is None or b - a >= d_ms:
            out.append((a + d_ms, False))
            if b is not None:
                out.append((b, True))
    return out


class _Sim:
    def __init__(self, sc: Scenario, policy: str, seed: int):
        if policy not in POLICIES:
            raise ValueError(f"unknown policy {policy!r}")
        self.sc, self.policy, self.seed = sc, policy, seed
        self.workers = {sw.view.worker_id: sw for sw in sorted(sc.workers, key=lambda s: s.view.worker_id)}
        self.prof = {wid: sw.segments() for wid, sw in self.workers.items()}
        self.jobs = {j.job_id: j for j in sc.jobs}
        self.job_order = [j.job_id for j in sc.jobs]
        self.post = {wid: [sw.view.alpha, sw.view.beta] for wid, sw in self.workers.items()}
        self.reachable = {wid: True for wid in self.workers}
        self.running: dict[str, int | None] = {wid: None for wid in self.workers}
        self.queue: dict[str, list[str]] = {wid: [] for wid in self.workers}
        self.global_q: list[str] = []
        self.blocked: list[str] = []
        self.attempts: dict[int, _Attempt] = {}
        self.job_live: dict[str, list[int]] = {j: [] for j in self.jobs}
        self.tries: dict[tuple[str, str], int] = {}
        self.done: dict[str, int] = {}
        self.heap: list[tuple[int, int, int, str, object]] = []
        self.seq = 0
        self.trace: list[str] = []
        self.lost = 0
        self.backups = 0
        self.backed_up: dict[str, bool] = {}
        self.now = 0

    # -- helpers
    def log(self, msg: str) -> None:
        self.trace.append(f"{self.now:>9} {msg}")

    def push(self, t: int, prio: int, kind: str, data: object) -> None:
        self.seq += 1
        heapq.heappush(self.heap, (t, prio, self.seq, kind, data))

    def view(self, wid: str) -> WorkerView:
        v = self.workers[wid].view
        a, b = self.post[wid]
        return WorkerView(v.worker_id, v.backend, v.free_ram_bytes, v.bench_permille,
                          v.latency_ms, v.bandwidth_bps, a, b)

    def views(self, exclude: tuple[str, ...] = ()) -> list[WorkerView]:
        return [self.view(w) for w in self.workers if self.reachable[w] and w not in exclude]

    def backlog(self) -> dict[str, int]:
        """Coordinator-recorded backlog: planned remaining time of the running attempt plus
        the planned occupancy of every queued job (never live load)."""
        q = {}
        for wid in self.workers:
            v = self.view(wid)
            total = 0
            aid = self.running[wid]
            if aid is not None:
                a = self.attempts[aid]
                planned_end = a.start + P.occupancy_ms(self.jobs[a.job_id], v)
                total += max(0, planned_end - self.now)
            total += sum(P.occupancy_ms(self.jobs[j], v) for j in self.queue[wid])
            q[wid] = total
        return q

    # -- attempts
    def start(self, job_id: str, wid: str, backup: bool = False) -> None:
        job, sw = self.jobs[job_id], self.workers[wid]
        k = self.tries.get((job_id, wid), 0) + 1
        self.tries[(job_id, wid)] = k
        work_units = job.work_ms * 1000
        crash_units = None
        if sw.crash_permille and draw_permille(self.seed, "crash", job_id, wid, str(k)) < sw.crash_permille:
            crash_units = work_units * draw_permille(self.seed, "point", job_id, wid, str(k)) // 1000
        v = sw.view
        overhead = v.latency_ms + (-(-job.bytes_moved * 1000 // v.bandwidth_bps) if job.bytes_moved else 0)
        kind, t_end = attempt_outcome(self.prof[wid], self.now, overhead, work_units, crash_units,
                                      self.sc.lease_detect_ms)
        aid = len(self.attempts) + 1
        self.attempts[aid] = _Attempt(aid, job_id, wid, self.now, overhead, work_units, crash_units,
                                      kind, t_end, backup)
        self.running[wid] = aid
        self.job_live[job_id].append(aid)
        if backup:
            self.backups += 1
            self.backed_up[job_id] = True
        self.push(t_end, _END, kind, aid)
        self.log(f"{'backup' if backup else 'start'} job={job_id} worker={wid} attempt={k}")

    def free(self, a: _Attempt) -> None:
        a.live = False
        self.job_live[a.job_id].remove(a.aid)
        if self.running[a.worker_id] == a.aid:
            self.running[a.worker_id] = None

    def place(self, job_id: str) -> None:
        """Send a job back to scheduling after a loss or an unreachable worker."""
        if self.policy == "tuple_rank":
            self.global_q.append(job_id)
            self.global_q.sort(key=self.job_order.index)
            self.log(f"requeue job={job_id}")
            return
        ranked = P.ec_rank(self.jobs[job_id], self.views(), self.backlog(),
                           self.sc.lease_detect_ms, self.sc.verify_ms)
        if not ranked:
            self.blocked.append(job_id)
            self.log(f"blocked job={job_id} reason=no-reachable-eligible-worker")
            return
        e, wid = ranked[0]
        self.queue[wid].append(job_id)
        self.log(f"assign job={job_id} worker={wid} E={e}")

    # -- events
    def on_end(self, kind: str, aid: int) -> None:
        a = self.attempts[aid]
        if not a.live:
            return
        if kind == "done":
            self.free(a)
            self.post[a.worker_id][0] += 1
            self.done[a.job_id] = self.now + self.sc.verify_ms
            self.log(f"done job={a.job_id} worker={a.worker_id} complete={self.now + self.sc.verify_ms}")
            for other in list(self.job_live[a.job_id]):
                o = self.attempts[other]
                self.free(o)
                self.log(f"cancel job={o.job_id} worker={o.worker_id}")
            return
        self.free(a)
        self.lost += 1
        self.post[a.worker_id][1] += 1
        self.log(f"lost job={a.job_id} worker={a.worker_id} lease-expired")
        if not self.job_live[a.job_id] and a.job_id not in self.done:
            self.place(a.job_id)

    def on_reach(self, wid: str, up: bool) -> None:
        self.reachable[wid] = up
        self.log(f"{'reachable' if up else 'unreachable'} worker={wid}")
        if self.policy == "tuple_rank":
            return
        if not up:
            moved, self.queue[wid] = self.queue[wid], []
            for j in moved:
                self.place(j)
        else:
            moved, self.blocked = self.blocked, []
            for j in moved:
                self.place(j)

    def dispatch(self) -> None:
        if self.policy == "tuple_rank":
            for job_id in list(self.global_q):
                ranked = P.tuple_rank(self.jobs[job_id], self.views())
                for pos, wid in enumerate(ranked, 1):
                    if self.running[wid] is None:
                        self.global_q.remove(job_id)
                        if pos > 1:
                            self.log(f"busy-move job={job_id} to-rank={pos}")
                        self.start(job_id, wid)
                        break
            return
        for wid in self.workers:
            if self.reachable[wid] and self.running[wid] is None and self.queue[wid]:
                self.start(self.queue[wid].pop(0), wid)

    def backups_step(self) -> None:
        live_backups = sum(1 for a in self.attempts.values() if a.live and a.backup)
        cap = P.max_backups(len(self.workers), self.sc.backup_percent)
        running = []
        for wid in self.workers:
            aid = self.running[wid]
            if aid is None:
                continue
            a = self.attempts[aid]
            if len(self.job_live[a.job_id]) != 1 or a.job_id in self.backed_up:
                continue
            target = a.work_units if a.crash_units is None else a.crash_units
            done = progress_at(self.prof[wid], a.start, a.overhead, target, self.now)
            running.append((a.job_id, a.work_units, done, self.now - a.start))
        info = {r[0]: r for r in running}
        for job_id in P.late_order(running):
            idle = [w for w in self.workers if self.reachable[w] and self.running[w] is None
                    and not self.queue[w]]
            if not idle:
                return
            idle_views = [self.view(w) for w in idle]
            ranked = P.ec_rank(self.jobs[job_id], idle_views, {}, self.sc.lease_detect_ms,
                               self.sc.verify_ms)
            _, work, done, elapsed = info[job_id]
            pick = P.late_backup(work, done, elapsed, ranked, margin_ms=self.sc.margin_ms,
                                 min_elapsed_ms=self.sc.min_elapsed_ms,
                                 backups_running=live_backups, backup_cap=cap)
            if pick is not None:
                self.start(job_id, pick, backup=True)
                live_backups += 1

    # -- main loop
    def run(self) -> Result:
        d = self.sc.lease_detect_ms
        for wid, sw in self.workers.items():
            for t, up in _reach_events(sw, d):
                self.push(t, _REACH, "reach", (wid, up))
        if self.policy == "tuple_rank":
            self.global_q = list(self.job_order)
        else:
            for job_id, wid, e in P.plan_batch(list(self.jobs.values()), self.views(), {}, d,
                                               self.sc.verify_ms):
                if wid is None:
                    self.blocked.append(job_id)
                    self.log(f"blocked job={job_id} reason=no-eligible-worker")
                else:
                    self.queue[wid].append(job_id)
                    self.log(f"plan job={job_id} worker={wid} E={e}")
        if self.policy == "late_backup":
            self.push(self.sc.tick_ms, _TICK, "tick", None)
        self.dispatch()
        while self.heap and len(self.done) < len(self.jobs):
            t = self.heap[0][0]
            if t > self.sc.horizon_ms:
                break
            self.now = t
            tick = False
            while self.heap and self.heap[0][0] == t:
                _, _, _, kind, data = heapq.heappop(self.heap)
                if kind == "reach":
                    wid, up = data  # type: ignore[misc]
                    self.on_reach(wid, up)
                elif kind == "tick":
                    tick = True
                else:
                    self.on_end(kind, data)  # type: ignore[arg-type]
            self.dispatch()
            if tick and len(self.done) < len(self.jobs):
                self.backups_step()
                self.push(t + self.sc.tick_ms, _TICK, "tick", None)
        finished = len(self.done) == len(self.jobs)
        return Result(self.policy, max(self.done.values()) if finished else None, dict(self.done),
                      self.lost, self.backups, self.trace)


def simulate(sc: Scenario, policy: str, seed: int | None = None) -> Result:
    return _Sim(sc, policy, sc.seed if seed is None else seed).run()


# ---------------------------------------------------------------- invented scenarios

def _job(i: int, work_ms: int) -> JobSpec:
    return JobSpec(f"j{i:02d}", work_ms, bytes_moved=20_000_000, min_mem_bytes=8 * GIB)


_JOBS = tuple(_job(i, w) for i, w in enumerate(
    (120_000, 90_000, 90_000, 60_000, 60_000, 30_000, 30_000, 30_000), 1))


def _desk(bench: int, profile: tuple[tuple[int, int], ...] = (), crash: int = 0,
          ram_gib: int = 32) -> SimWorker:
    return SimWorker(WorkerView("desk", "cuda", ram_gib * GIB, bench, latency_ms=5,
                                bandwidth_bps=100_000_000), profile, crash)


def _lap(bench: int, profile: tuple[tuple[int, int], ...] = (), ram_gib: int = 16) -> SimWorker:
    return SimWorker(WorkerView("lap", "metal", ram_gib * GIB, bench, latency_ms=20,
                                bandwidth_bps=20_000_000), profile)


SCENARIOS: dict[str, Scenario] = {s.name: s for s in (
    Scenario("control", "two equal workers, nothing goes wrong",
             (_desk(1000, ram_gib=16), SimWorker(WorkerView("lap", "cuda", 16 * GIB, 1000, 5,
                                                            100_000_000))), _JOBS, verify_ms=2_000),
    Scenario("speed_gap", "desk is 3x the reference machine, lap 1x, old (cpu) 0.3x; no failures",
             (_desk(3000), _lap(1000),
              SimWorker(WorkerView("old", "cpu", 16 * GIB, 300, 5, 100_000_000))),
             _JOBS, verify_ms=2_000),
    Scenario("flaky_worker", "desk is 2x but crashes 35% of attempts; lap is 1x and reliable",
             (_desk(2000, crash=350), _lap(1000)), _JOBS, verify_ms=2_000),
    Scenario("straggler", "desk benchmarks 3x but runs at 0.4x from 20 s to 300 s (thermal or swap); "
             "lap is 1x", (_desk(3000, ((0, 3000), (20_000, 400), (300_000, 3000))), _lap(1000)),
             _JOBS, verify_ms=2_000),
    Scenario("sleeping_laptop", "lap (2.5x, most memory) naps 10 s at 10 s (lease survives), then "
             "sleeps from 45 s to 400 s; desk is 1.2x",
             (_desk(1200, ram_gib=16),
              _lap(2500, ((0, 2500), (10_000, 0), (20_000, 2500), (45_000, 0), (400_000, 2500)),
                   ram_gib=48)), _JOBS, verify_ms=2_000),
)}


def _fmt(v: int | None) -> str:
    return "unfinished" if v is None else str(v)


def report(sc: Scenario, seed: int | None = None) -> str:
    seed = sc.seed if seed is None else seed
    lines = [f"scenario {sc.name} (SIMULATED, seed {seed}): {sc.description}",
             f"{'policy':<12} {'makespan_ms':>12} {'mean_ms':>9} {'lost':>5} {'backups':>8}"]
    for pol in POLICIES:
        r = simulate(sc, pol, seed)
        lines.append(f"{pol:<12} {_fmt(r.makespan_ms):>12} {_fmt(r.mean_ms):>9} "
                     f"{r.lost_attempts:>5} {r.backups:>8}")
    return "\n".join(lines)


def report_seeds(sc: Scenario, n: int) -> str:
    lines = [f"scenario {sc.name} (SIMULATED, seeds 1..{n}): makespan_ms over seeds",
             f"{'policy':<12} {'mean':>9} {'min':>9} {'max':>9} {'lost':>5}"]
    for pol in POLICIES:
        rs = [simulate(sc, pol, s) for s in range(1, n + 1)]
        ms = [r.makespan_ms for r in rs]
        if any(m is None for m in ms):
            lines.append(f"{pol:<12} {'unfinished':>9}")
            continue
        vals = [m for m in ms if m is not None]
        lines.append(f"{pol:<12} {sum(vals) // n:>9} {min(vals):>9} {max(vals):>9} "
                     f"{sum(r.lost_attempts for r in rs):>5}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m hera.dhca.sim",
                                 description="Deterministic scheduler simulator (SIMULATED numbers).")
    ap.add_argument("--scenario", help="scenario name, or 'all'")
    ap.add_argument("--seed", type=int, help="override the scenario seed")
    ap.add_argument("--seeds", type=int, help="run seeds 1..N and summarise makespan")
    ap.add_argument("--trace", choices=POLICIES, help="print the event trace of one policy")
    ap.add_argument("--list", action="store_true", help="list scenarios")
    a = ap.parse_args(argv)
    if a.scenario and a.scenario.startswith("dacp-"):         # DACP training scenarios live in hera.dacp.sim
        from hera.dacp import sim as dacp_sim
        return dacp_sim.main(sys.argv[1:] if argv is None else argv)
    if a.list or not a.scenario:
        for s in SCENARIOS.values():
            print(f"{s.name:<16} {s.description}")
        return 0
    names = list(SCENARIOS) if a.scenario == "all" else [a.scenario]
    for n in names:
        if n not in SCENARIOS:
            print(f"unknown scenario {n!r}; known: {', '.join(SCENARIOS)}")
            return 2
    for k, n in enumerate(names):
        sc = SCENARIOS[n]
        if k:
            print()
        if a.trace:
            print(simulate(sc, a.trace, a.seed).trace_text(), end="")
        elif a.seeds:
            print(report_seeds(sc, a.seeds))
        else:
            print(report(sc, a.seed))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
