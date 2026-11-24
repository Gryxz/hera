"""Pure scheduling policies (DHCA v2 section 3; architecture section 5.1, 5.2, 5.6).

Every function here is pure: integers in, integers (or ordered lists) out, no clock, no
randomness, no I/O, inputs never mutated. Ties are always broken by lexicographic `worker_id`
(and `job_id` where jobs are ordered), never at random.

Units: times in integer milliseconds; work in milliseconds on a reference machine; speed and
reliability in per-mille (1000 = reference speed / certainty); bytes and bytes per second.
The backend table, the 15% memory headroom, the 25% backup cap and every prior are unmeasured
policy constants (DHCA section 3, architecture section 5.4, 5.6)."""
from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction

GIB = 1024 ** 3
MEMORY_HEADROOM_PERCENT = 15          # DHCA section 3, step 3 (unmeasured)
BACKUP_CAP_PERCENT = 25               # architecture section 5.6 (unmeasured)

# Fixed backend rank per model family (DHCA section 3, step 4). Invented placeholder values:
# higher is better; an unknown family or backend ranks 0.
BACKEND_RANK: dict[str, dict[str, int]] = {
    "llama": {"cuda": 4, "metal": 4, "rocm": 3, "vulkan": 2, "cpu": 1},
}


@dataclass(frozen=True)
class WorkerView:
    """The coordinator's frozen snapshot of one worker (capability record plus its own counts)."""
    worker_id: str
    backend: str
    free_ram_bytes: int
    bench_permille: int          # coordinator-measured speed, 1000 = reference machine
    latency_ms: int = 0
    bandwidth_bps: int = 0       # 0 means "no transfer path"; only valid with bytes_moved == 0
    alpha: int = 8               # Beta posterior for r_i: prior plus successes
    beta: int = 1                # prior plus failures


@dataclass(frozen=True)
class JobSpec:
    job_id: str
    work_ms: int                 # milliseconds on the reference machine (w_j)
    bytes_moved: int = 0         # b_j
    min_mem_bytes: int = 0
    backends: tuple[str, ...] = ("cuda", "metal", "rocm", "vulkan", "cpu")
    family: str = "llama"


def _ceil_div(a: int, b: int) -> int:
    return -(-a // b)


# ---------------------------------------------------------------- hard filter (DHCA section 3)

def eligible(job: JobSpec, w: WorkerView) -> bool:
    """The subset of the hard filter the simulator models: backend and memory with headroom."""
    if w.backend not in job.backends:
        return False
    if job.min_mem_bytes * (100 + MEMORY_HEADROOM_PERCENT) > w.free_ram_bytes * 100:
        return False
    if w.bench_permille <= 0:
        return False
    return not (job.bytes_moved > 0 and w.bandwidth_bps <= 0)


# ---------------------------------------------------------------- tuple rank (DHCA section 3)

def tuple_key(job: JobSpec, w: WorkerView, best_bench_permille: int) -> tuple[int, int, int, str]:
    """Integer score tuple, smaller sorts first: backend rank, headroom in 1 GiB buckets,
    benchmark in 10% bands of the best candidate, then worker_id."""
    backend = BACKEND_RANK.get(job.family, {}).get(w.backend, 0)
    headroom = max(0, w.free_ram_bytes - job.min_mem_bytes) // GIB
    band = (w.bench_permille * 10) // best_bench_permille if best_bench_permille > 0 else 0
    return (-backend, -headroom, -band, w.worker_id)


def tuple_rank(job: JobSpec, workers: tuple[WorkerView, ...] | list[WorkerView]) -> list[str]:
    """DHCA section 3: filter, then rank by the integer tuple; returns worker ids, best first."""
    cands = [w for w in workers if eligible(job, w)]
    if not cands:
        return []
    best = max(w.bench_permille for w in cands)
    return [w.worker_id for w in sorted(cands, key=lambda w: tuple_key(job, w, best))]


# ---------------------------------------------------------------- expected completion (5.1)

def reliability_permille(alpha: int, beta: int) -> int:
    """Posterior mean of Beta(alpha, beta) as integer per-mille, rounded down (section 5.4)."""
    if alpha <= 0 or beta < 0:
        raise ValueError("Beta posterior needs alpha > 0 and beta >= 0")
    return (alpha * 1000) // (alpha + beta)


def occupancy_ms(job: JobSpec, w: WorkerView) -> int:
    """Time the worker is busy with one attempt: L_i + b_j/B_i + w_j/s_i."""
    transfer = _ceil_div(job.bytes_moved * 1000, w.bandwidth_bps) if job.bytes_moved else 0
    return w.latency_ms + transfer + _ceil_div(job.work_ms * 1000, w.bench_permille)


def attempt_time_ms(job: JobSpec, w: WorkerView, backlog_ms: int, verify_ms: int) -> int:
    """T_ij = Q_i + L_i + b_j/B_i + w_j/s_i + v."""
    return backlog_ms + occupancy_ms(job, w) + verify_ms


def expected_completion_ms(t_ms: int, r_permille: int, lease_detect_ms: int) -> int:
    """E[C_ij] = (T_ij + (1 - r_i) D) / r_i, in integer ms rounded up."""
    if not 0 < r_permille <= 1000:
        raise ValueError("r must be in (0, 1000] per-mille")
    return _ceil_div(1000 * t_ms + (1000 - r_permille) * lease_detect_ms, r_permille)


def ec_rank(job: JobSpec, workers: tuple[WorkerView, ...] | list[WorkerView],
            backlog_ms: dict[str, int], lease_detect_ms: int,
            verify_ms: int = 0) -> list[tuple[int, str]]:
    """Architecture section 5.1: (E[C_ij], worker_id) for every eligible worker, best first."""
    out = []
    for w in workers:
        if not eligible(job, w):
            continue
        t = attempt_time_ms(job, w, backlog_ms.get(w.worker_id, 0), verify_ms)
        out.append((expected_completion_ms(t, reliability_permille(w.alpha, w.beta),
                                           lease_detect_ms), w.worker_id))
    return sorted(out)


def plan_batch(jobs: tuple[JobSpec, ...] | list[JobSpec],
               workers: tuple[WorkerView, ...] | list[WorkerView],
               backlog_ms: dict[str, int], lease_detect_ms: int,
               verify_ms: int = 0) -> list[tuple[str, str | None, int]]:
    """Architecture section 5.2: work descending (job_id tie-break), each to argmin E[C_ij], then
    Q_i grows by the attempt's occupancy. Returns (job_id, worker_id or None, E) in placement order."""
    q = dict(backlog_ms)
    by_id = {w.worker_id: w for w in workers}
    out: list[tuple[str, str | None, int]] = []
    for job in sorted(jobs, key=lambda j: (-j.work_ms, j.job_id)):
        ranked = ec_rank(job, workers, q, lease_detect_ms, verify_ms)
        if not ranked:
            out.append((job.job_id, None, 0))
            continue
        e, wid = ranked[0]
        q[wid] = q.get(wid, 0) + occupancy_ms(job, by_id[wid])
        out.append((job.job_id, wid, e))
    return out


# ---------------------------------------------------------------- LATE backup (5.6)

def max_backups(n_workers: int, percent: int = BACKUP_CAP_PERCENT) -> int:
    """Backups allowed at once: percent of the pool, rounded down, but at least one so the rule
    can act on a pool of two or three machines (a stated deviation, see docs/SIM.md)."""
    return max(1, (n_workers * percent) // 100) if n_workers > 0 else 0


def time_to_end(work_units: int, done_units: int, elapsed_ms: int) -> Fraction | None:
    """LATE estimate TTE = (1 - prog) / rate with rate = prog / elapsed; None means unbounded
    (no visible progress yet)."""
    if done_units <= 0:
        return None
    return Fraction((work_units - done_units) * elapsed_ms, done_units)


def late_order(running: list[tuple[str, int, int, int]]) -> list[str]:
    """Order running jobs (job_id, work_units, done_units, elapsed_ms) for backup consideration:
    longest time-to-end first, unbounded first of all, job_id tie-break."""
    def key(r: tuple[str, int, int, int]) -> tuple[int, Fraction, str]:
        tte = time_to_end(r[1], r[2], r[3])
        return (0, Fraction(0), r[0]) if tte is None else (1, -tte, r[0])
    return [r[0] for r in sorted(running, key=key)]


def late_backup(work_units: int, done_units: int, elapsed_ms: int,
                idle_ranked: list[tuple[int, str]], *, margin_ms: int, min_elapsed_ms: int,
                has_backup: bool = False, backups_running: int = 0,
                backup_cap: int = 1) -> str | None:
    """Architecture section 5.6: back up a running task on the best idle worker j iff
    TTE = (1 - prog)/rate > E[C_j] + margin. At most one backup per task, at most `backup_cap`
    at once, and not before the task has run `min_elapsed_ms`. `idle_ranked` is `ec_rank` over
    idle workers (backlog 0), so the choice is the lowest E with worker_id tie-break."""
    if has_backup or backups_running >= backup_cap or not idle_ranked:
        return None
    if elapsed_ms < min_elapsed_ms:
        return None
    e_j, wid = min(idle_ranked)
    if done_units <= 0:
        return wid
    # TTE > E + margin, cross-multiplied to stay in integers
    if (work_units - done_units) * elapsed_ms > (e_j + margin_ms) * done_units:
        return wid
    return None


# ---------------------------------------------------------------- tier 2 routing (R9 decision section 3, W4.8)
#
# Which worker serves one tier 2 chat request. Pure like everything above: the caller passes its own
# snapshot of each worker and the time (integer ms on its monotonic clock) and keeps the state.

TIER2_COOLDOWN_BASE_MS = 5_000        # the first transport error or 503 cools a worker down for 5 s
TIER2_COOLDOWN_MAX_MS = 320_000       # doubling on repeats, bounded (5 s x 2**6)
TIER2_WORKER, TIER2_LOCAL, TIER2_BUSY, TIER2_UNAVAILABLE = "worker", "local", "busy", "unavailable"
ALL_BUSY, NO_ELIGIBLE = "all_busy", "no_eligible_worker"


@dataclass(frozen=True)
class ServeView:
    """The coordinator's snapshot of one serve-mode worker for tier 2 routing."""
    worker_id: str
    paired: bool                 # a pinned certificate is on file (and the worker is enabled)
    ready: bool                  # the last ready poll answered
    models: tuple[str, ...] = () # the models the coordinator knows this worker serves
    in_flight: int = 0           # requests this coordinator has open on it now
    slots: int = 1               # requests it serves at once (v1 worker program: 1)
    cooldown_until_ms: int = 0   # no request before this time (tier2_cooldown)


@dataclass(frozen=True)
class Tier2Route:
    """`kind` is "worker" (send to `worker_id`), "local" (the configured local fallback; the caller
    must log it with `reason`), "busy" (every eligible worker is full) or "unavailable" (none is
    eligible). "busy" and "unavailable" are explicit errors: nothing is queued."""
    kind: str
    worker_id: str | None = None
    reason: str = ""             # "", "all_busy" or "no_eligible_worker"


def tier2_eligible(w: ServeView, model: str, now_ms: int) -> bool:
    """Paired, ready, the model present, not cooling down, and at least one slot."""
    return (w.paired and w.ready and model in w.models and now_ms >= w.cooldown_until_ms
            and w.slots >= 1)


def tier2_route(workers: tuple[ServeView, ...] | list[ServeView], model: str, now_ms: int, *,
                local_fallback: bool = False) -> Tier2Route:
    """R9 decision section 3: among eligible workers with a free slot, the lowest in-flight per slot,
    tie broken by `worker_id`. No free slot: "busy" if any worker is eligible, else "unavailable";
    with `local_fallback` (only when configured) "local" instead, carrying the same reason."""
    eligible = [w for w in workers if tier2_eligible(w, model, now_ms)]
    free = [w for w in eligible if w.in_flight < w.slots]
    if free:
        best = min(free, key=lambda w: (Fraction(max(0, w.in_flight), w.slots), w.worker_id))
        return Tier2Route(TIER2_WORKER, best.worker_id)
    reason = ALL_BUSY if eligible else NO_ELIGIBLE
    if local_fallback:
        return Tier2Route(TIER2_LOCAL, None, reason)
    return Tier2Route(TIER2_BUSY if eligible else TIER2_UNAVAILABLE, None, reason)


def tier2_should_cool(*, transport_error: bool, status: int | None) -> bool:
    """A transport error or HTTP 503 cools the worker down and the next one is tried; anything else
    (a privacy block, another HTTP status, a malformed reply) does not."""
    return bool(transport_error) or status == 503


def tier2_cooldown(strikes: int, now_ms: int) -> tuple[int, int]:
    """(cooldown_until_ms, strikes after this failure): 5 s after the first failure in a row, doubling
    on each repeat, at most TIER2_COOLDOWN_MAX_MS. A success resets `strikes` to 0 (the caller's)."""
    if type(strikes) is not int or strikes < 0:
        raise ValueError("strikes must be a non-negative integer")
    delay = min(TIER2_COOLDOWN_BASE_MS << min(strikes, 16), TIER2_COOLDOWN_MAX_MS)
    return now_ms + delay, strikes + 1
