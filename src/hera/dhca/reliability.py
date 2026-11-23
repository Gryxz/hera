"""Worker reliability estimator (architecture section 5.4; R4 section 2.5, R8 section 7; unit W4.2b).

Two Beta posteriors per remote worker, both from records the coordinator itself wrote:

- `a_i`, availability: did an attempt the worker held end with a result the coordinator could check?
  Success: the result was collected and checked (accepted *or* rejected). Failure: the attempt ended
  with no result (the coordinator's lease expired, by its own monotonic clock, or the worker gave the
  attempt up).
- `c_i`, correctness: was a collected result accepted by the coordinator's integrity check? Success:
  accepted (`job_results` row). Failure: rejected as a `mismatch` (the lease machine's
  `count_worker_fault`). One collected result is one step on both axes; a lost attempt only on `a_i`.

`r_i = a_i * c_i` feeds `E[C_ij]` (section 5.1); `c_lower_permille` (mean minus two standard deviations)
is the conservative value R8 asks for when setting an audit rate.

**The event log.** No table change. `hera.dhca.dispatch` writes one `task_events` row of kind
`worker_outcome` per measured attempt, in the same transaction as the lease transition it describes
(acceptance: the same transaction as `scheduler.accept_result`'s `job_results` row; rejection or loss:
the same transaction as the `job_leases` row moving to FAILED_ATTEMPT / EXPIRED). Its detail is
`{job_id, epoch, worker_id, attempt, outcome, n}`, where `n` is a coordinator-wide sequence number that
orders outcomes for replay (wall-clock `at` is audit only and never read here). `load_records` reads
those rows plus `job_results` and `job_leases`; `outcomes_from_records` keeps only outcomes the
coordinator's own tables corroborate:

- `accepted` counts only with a `job_results` row at that epoch and the lease ACCEPTED at that epoch by
  that same worker;
- `fault` / `lost` count only for a lease row of the same task, at an epoch not after the lease's, not
  contradicting an acceptance at that epoch, and (at the lease's current epoch) not naming another worker;
- one outcome per (job, epoch): the first by `n` wins.

**Only coordinator-measured outcomes count.** No other event kind is read. A worker's own words
(`done`, `ok`, `failed`, an exit code, any field it sends) never make an outcome: success needs the
coordinator's acceptance, and a worker's claim of success that does not verify is a `fault`. An attempt
the coordinator itself may have spoiled (it refused to send, its gateway refused, it restarted
mid-lease, its own store failed) is never counted against the worker: dispatch writes no `fault` or
`lost` outcome for that epoch (an acceptance still counts). The coordinator (`local`) is not
estimated. Known limit: a job that fails on every worker (for example a timeout) counts as a lost
attempt for each worker that held it.

**Unmeasured defaults (the spec gives no numbers for the weights).** All are design choices:

- `A_PRIOR = Beta(8, 1)`: R4's optimistic scheduling prior for the owner's machines (a wrong guess
  costs time). There is no "friend" field in the worker table, so every worker gets it.
- `C_PRIOR = Beta(1, 3)`: R8's pessimistic reputation prior (a wrong guess costs integrity).
- `DECAY = 95/100` per outcome on each axis (R4 section 2.5 default gamma = 0.95), applied to the
  evidence only; the prior is never decayed. Exponential forgetting bounds a success streak's weight
  below `1 / (1 - DECAY) = 20`, however long the streak.
- `FAULT_WEIGHT = 25`: one failed check (mismatch) adds 25 to `beta` of `c_i`. Because 25 > 20, one
  mismatch outweighs *any* success streak: after it, `c_i` is below 500 per-mille whatever came before
  (R8: "treat any single failed audit as heavy evidence"; architecture section 5.4: "a single failed
  audit adds a heavy weight to beta"). It decays like any other evidence, so a worker can earn trust back.
- `LOST_WEIGHT = 1`: a lost attempt is ordinary evidence on `a_i` (sleeping laptops are normal).

**Pure and replayable.** `outcomes_from_records`, `estimate` and `estimate_all` read no clock, draw no
random number and do no I/O; inputs are never mutated. Evidence is kept as integers scaled by
`SCALE = 10**6` and decayed with floor division, so the same records always give the same per-mille
values, on every machine. Per-mille values are rounded down; the standard deviation is rounded up."""
from __future__ import annotations

import json
import math
import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from .scheduler import LOCAL_WORKER_ID, WORKER_ID, canonical_json

OUTCOME_KIND = "worker_outcome"
ACCEPTED, FAULT, LOST = "accepted", "fault", "lost"
OUTCOMES = (ACCEPTED, FAULT, LOST)
DETAIL_KEYS = frozenset({"job_id", "epoch", "worker_id", "attempt", "outcome", "n"})

SCALE = 1_000_000
A_PRIOR = (8, 1)                  # Beta(alpha0, beta0) for a_i, unmeasured (R4)
C_PRIOR = (1, 3)                  # Beta(alpha0, beta0) for c_i, unmeasured (R8)
DECAY = (95, 100)                 # gamma as a fraction, unmeasured
FAULT_WEIGHT = 25                 # one mismatch, on beta of c_i; must exceed 1 / (1 - gamma)
LOST_WEIGHT = 1                   # one lost attempt, on beta of a_i


@dataclass(frozen=True)
class Outcome:
    """One coordinator-measured attempt outcome, in replay order (`n`, then `task_id`, `seq`)."""
    n: int
    task_id: str
    seq: int
    job_id: str
    epoch: int
    worker_id: str
    outcome: str


@dataclass(frozen=True)
class Estimate:
    """Posterior means as integer per-mille (1000 = certain), plus the raw counts behind them."""
    worker_id: str
    a_permille: int
    c_permille: int
    r_permille: int
    c_lower_permille: int
    accepted: int = 0
    faults: int = 0
    lost: int = 0


# ---------------------------------------------------------------- records -> outcomes (pure)

def _is_int(v, lo: int = 1) -> bool:
    return type(v) is int and v >= lo


def _parse(detail_json) -> dict | None:
    """The detail of one `worker_outcome` row, strictly; anything else is None (skipped)."""
    if type(detail_json) is not str:
        return None
    try:
        d = json.loads(detail_json)
    except ValueError:
        return None
    if type(d) is not dict or set(d) != DETAIL_KEYS:
        return None
    if not (type(d["job_id"]) is str and d["job_id"] and _is_int(d["epoch"]) and _is_int(d["attempt"])
            and _is_int(d["n"]) and d["outcome"] in OUTCOMES and type(d["worker_id"]) is str
            and WORKER_ID.fullmatch(d["worker_id"]) and d["worker_id"] != LOCAL_WORKER_ID):
        return None
    return d


def outcomes_from_records(events: Iterable[tuple], results: Iterable[tuple],
                          leases: Iterable[tuple]) -> tuple[Outcome, ...]:
    """The measured outcomes, in replay order.

    `events`: `(task_id, seq, kind, detail_json)` rows of `task_events` (other kinds are ignored);
    `results`: `(job_id, epoch)` rows of `job_results`; `leases`: `(job_id, task_id, worker_id, epoch,
    state)` rows of `job_leases`. See the module docstring for what each outcome needs to count."""
    accepted = {(r[0], r[1]) for r in results}
    lease = {r[0]: (r[1], r[2], r[3], r[4]) for r in leases}
    cands = []
    for task_id, seq, kind, detail_json in events:
        if kind != OUTCOME_KIND or type(task_id) is not str or type(seq) is not int:
            continue
        d = _parse(detail_json)
        if d is None or d["job_id"] not in lease:
            continue
        l_task, l_worker, l_epoch, l_state = lease[d["job_id"]]
        key = (d["job_id"], d["epoch"])
        if l_task != task_id or d["epoch"] > l_epoch:
            continue
        if d["outcome"] == ACCEPTED:
            if not (key in accepted and l_state == "ACCEPTED" and l_epoch == d["epoch"]
                    and l_worker == d["worker_id"]):
                continue
        else:
            if key in accepted:
                continue
            if d["epoch"] == l_epoch and l_worker is not None and l_worker != d["worker_id"]:
                continue
        cands.append(Outcome(d["n"], task_id, seq, d["job_id"], d["epoch"], d["worker_id"], d["outcome"]))
    cands.sort(key=lambda o: (o.n, o.task_id, o.seq))
    seen: set[tuple[str, int]] = set()
    out = []
    for o in cands:
        if (o.job_id, o.epoch) in seen:
            continue
        seen.add((o.job_id, o.epoch))
        out.append(o)
    return tuple(out)


# ---------------------------------------------------------------- outcomes -> Beta estimates (pure)

def _decay(x: int) -> int:
    return x * DECAY[0] // DECAY[1]


def _mean_permille(prior: tuple[int, int], s: int, f: int) -> tuple[int, int, int]:
    """(per-mille mean, scaled alpha, scaled beta)."""
    a, b = prior[0] * SCALE + s, prior[1] * SCALE + f
    return (a * 1000) // (a + b), a, b


def _sd_permille_up(a: int, b: int) -> int:
    """Standard deviation of Beta(a/SCALE, b/SCALE) in per-mille, rounded up (integer arithmetic)."""
    n = a + b
    num, den = 10 ** 6 * a * b * SCALE, n * n * (n + SCALE)
    var = -(-num // den)
    s = math.isqrt(var)
    return s if s * s == var else s + 1


def estimate(outcomes: Iterable[Outcome], worker_id: str) -> Estimate:
    """Replay `outcomes` (in the order given: `outcomes_from_records` order) for one worker."""
    sa = fa = sc = fc = 0
    counts = {ACCEPTED: 0, FAULT: 0, LOST: 0}
    for o in outcomes:
        if o.worker_id != worker_id:
            continue
        counts[o.outcome] += 1
        sa, fa = _decay(sa), _decay(fa)
        if o.outcome == LOST:
            fa += LOST_WEIGHT * SCALE
            continue
        sa += SCALE                                   # a result came back: the worker was available
        sc, fc = _decay(sc), _decay(fc)
        if o.outcome == ACCEPTED:
            sc += SCALE
        else:
            fc += FAULT_WEIGHT * SCALE
    a_pm, aa, ab = _mean_permille(A_PRIOR, sa, fa)
    c_pm, ca, cb = _mean_permille(C_PRIOR, sc, fc)
    r_pm = (aa * ca * 1000) // ((aa + ab) * (ca + cb))
    return Estimate(worker_id=worker_id, a_permille=a_pm, c_permille=c_pm, r_permille=r_pm,
                    c_lower_permille=max(0, c_pm - 2 * _sd_permille_up(ca, cb)),
                    accepted=counts[ACCEPTED], faults=counts[FAULT], lost=counts[LOST])


def estimate_all(outcomes: Iterable[Outcome], worker_ids: Iterable[str] = ()) -> dict[str, Estimate]:
    """An estimate for every worker named in `outcomes` or `worker_ids` (a worker with no outcome gets
    the priors), keyed and ordered by worker_id."""
    outs = tuple(outcomes)
    ids = sorted({o.worker_id for o in outs} | {w for w in worker_ids if w != LOCAL_WORKER_ID})
    return {w: estimate(outs, w) for w in ids}


def prior_estimate(worker_id: str) -> Estimate:
    return estimate((), worker_id)


# ---------------------------------------------------------------- the store (I/O, no clock)

def load_records(conn: sqlite3.Connection) -> tuple[tuple, tuple, tuple]:
    """(events, results, leases) for `outcomes_from_records`, read from the existing tables."""
    events = tuple(tuple(r) for r in conn.execute(
        "SELECT task_id, seq, kind, detail_json FROM task_events WHERE kind=? ORDER BY task_id, seq",
        (OUTCOME_KIND,)))
    results = tuple(tuple(r) for r in conn.execute("SELECT job_id, epoch FROM job_results ORDER BY job_id"))
    leases = tuple(tuple(r) for r in conn.execute(
        "SELECT job_id, task_id, worker_id, epoch, state FROM job_leases ORDER BY job_id"))
    return events, results, leases


def estimates(conn: sqlite3.Connection, worker_ids: Iterable[str] = ()) -> dict[str, Estimate]:
    """`estimate_all` over the store's records."""
    return estimate_all(outcomes_from_records(*load_records(conn)), worker_ids)


def record_outcome(conn: sqlite3.Connection, *, task_id: str, job_id: str, epoch: int, worker_id: str,
                   attempt: int, outcome: str, at: float) -> None:
    """Append one `worker_outcome` event. The caller holds the transaction that moves the lease (or
    accepts the result), so the outcome and the transition commit together; `at` is audit time only.
    An `accepted` outcome needs the job's `job_results` row at that epoch to exist already."""
    if not conn.in_transaction:
        raise ValueError("record_outcome must run inside the transaction of the lease transition")
    if outcome not in OUTCOMES:
        raise ValueError(f"unknown outcome {outcome!r}")
    if type(worker_id) is not str or not WORKER_ID.fullmatch(worker_id) or worker_id == LOCAL_WORKER_ID:
        raise ValueError("outcomes are recorded for configured remote workers only")
    if not (_is_int(epoch) and _is_int(attempt)):
        raise ValueError("epoch and attempt must be positive ints")
    if outcome == ACCEPTED and conn.execute("SELECT 1 FROM job_results WHERE job_id=? AND epoch=?",
                                            (job_id, epoch)).fetchone() is None:
        raise ValueError("an accepted outcome needs its job_results row")
    n = conn.execute("SELECT COALESCE(MAX(CAST(json_extract(detail_json, '$.n') AS INTEGER)), 0) + 1 "
                     "FROM task_events WHERE kind=?", (OUTCOME_KIND,)).fetchone()[0]
    detail = {"job_id": job_id, "epoch": epoch, "worker_id": worker_id, "attempt": attempt,
              "outcome": outcome, "n": n}
    conn.execute("INSERT INTO task_events(task_id, seq, at, kind, detail_json) "
                 "SELECT ?, COALESCE(MAX(seq), 0) + 1, ?, ?, ? FROM task_events WHERE task_id=?",
                 (task_id, at, OUTCOME_KIND, canonical_json(detail), task_id))
