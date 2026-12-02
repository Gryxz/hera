"""Deterministic job scheduler and exactly-once acceptance (DHCA v2 sections 3 and 4).

Two halves, kept apart:

**Pure half** (`build_snapshot`, `snapshot_hash`, `assign`, `next_candidate`). At assignment time the
caller freezes the coordinator's worker config, each worker's capability record (the `probe` reply, a
claim), its own in-flight counts and the job's requirements into one snapshot. `assign(snapshot)` is a
pure function of that snapshot: hard filter in the section 3 order, each refusal named, then ranking by
`policies.tuple_rank` (the simulator's function, so the two cannot drift), tie-break `worker_id`. Same
snapshot, same assignment; no clock, no randomness, no I/O, inputs never mutated.

**`E[C]` ranking (W4.2c), behind a flag that is off by default.** The flag is the `ec_ranking` argument of
`build_snapshot`, which the coordinator sets from an explicit argument or from its own config
(`ec_ranking_enabled`, table `[dhca]`, key `ec_ranking`). It is never read from a worker: probe records keep
known capability fields only. Flag off: nothing is added to the snapshot, so snapshot, hash and assignment
are exactly W4.2's. Flag on: the snapshot gains a `ranking` table (`w_j`, `b_j`, `D`, `v`) and per worker an
`ec` table (`r_i` per-mille from `reliability.py`, backlog `Q_i`, latency `L_i`, bandwidth `B_i`, all
coordinator-measured, passed in `EcInputs`), and the filtered set is ordered by `policies.ec_rank`
(architecture section 5.1). The hard filter is unchanged, so the flag changes the order, never the set.
- Fallback to `tuple_rank` for the whole job (named in `Assignment.fallback`) when the inputs are missing,
  when an eligible remote worker has no reliability estimate, or when bytes must move and an eligible
  remote worker has no measured bandwidth. Latency and backlog default to 0 when not given.
- An estimate of 0 per-mille counts as 1 (rank last, never a division by zero).
- The coordinator itself (`local`, no endpoint) is not estimated: `r = 1`, no latency, no transfer, no
  extra verify, so its `E[C]` is `C_local = Q_0 + w / s_0`. It wins a tie: section 5.3 offloads only iff
  `C_remote < C_local`. Among remote workers ties go to `worker_id`.
- `offload_break_even` is section 5.3's `w*`, exact (a `Fraction` of reference ms); `offloads` applies it.

- Trust fields (`endpoint_url`, `cert_fingerprint`, `allowed_labels`, `enabled`) come from the
  coordinator's config only. A worker that puts them in its probe record has them dropped, never read.
- A required capability field that is missing or malformed makes the worker ineligible (default-deny);
  an unknown or optional field never does. Unknown fields are not copied into the snapshot.
- `sensitive` content never goes to a remote worker, whatever its config says (DHCA section 5);
  only the coordinator itself (`worker_id = "local"`, no endpoint) may take it, and only if its config
  allows. The `workers` table can hold neither a `local` row nor a `sensitive` label.
- `enabled` counts only when it is exactly `True`; any other value means disabled.
- Memory: free RAM at probe for `cpu` and `metal` (unified memory), the largest discrete GPU's
  `vram_bytes` for `cuda`, `rocm` and `vulkan`. The backend is the best-ranked one in the job's set
  that fits; `policies.eligible` applies the 15% headroom. Benchmarks are coordinator-measured
  per-mille speeds; a worker without one counts as the reference machine (1000).

**Store half** (`record_snapshot`, `save_lease`, `load_lease`, `in_flight_counts`,
`load_worker_configs`, `accept_result`), over the schema v12 tables. Callers pass wall-clock `at`
values (audit only); nothing here reads a clock. `accept_result` is the section 4 compare-and-set: one
`BEGIN IMMEDIATE` transaction moves the lease COLLECTING -> ACCEPTED only at the caller's epoch, inserts
the `job_results` row and the `task_events` row; zero rows changed means the result is stale and only
its payload hash is kept (event `result_rejected_stale`). Schema triggers back every rule."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from fractions import Fraction
from typing import Any

from . import policies
from .leases import Lease, LeaseConfig, LeaseError, State
from .protocol import PROTOCOL_VERSION

SNAPSHOT_VERSION = 1
LOCAL_WORKER_ID = "local"
LABELS = ("public", "personal", "proprietary", "sensitive")
TRUST_FIELDS = frozenset({"endpoint_url", "cert_fingerprint", "allowed_labels", "enabled"})
BACKENDS = ("metal", "cuda", "rocm", "vulkan", "cpu")
_UNIFIED_BACKENDS = frozenset({"cpu", "metal"})
_HEX64 = re.compile(r"[0-9a-f]{64}")
WORKER_ID = re.compile(r"[a-z0-9-]{1,32}", re.ASCII)       # DHCA section 5, as protocol.WORKER_ID
_HELD = (State.OFFERED, State.OFFERED_UNSURE, State.RUNNING, State.COLLECTING)


def _is_int(v: Any, lo: int = 0) -> bool:
    return type(v) is int and v >= lo


def _is_text(v: Any) -> bool:
    return type(v) is str and 0 < len(v) <= 128 and v.isprintable()


def _is_gpu(v: Any) -> bool:
    return (isinstance(v, Mapping) and set(v) == {"vendor", "vram_bytes", "unified_memory"}
            and _is_text(v["vendor"]) and _is_int(v["vram_bytes"]) and type(v["unified_memory"]) is bool)


def _is_runtime(v: Any) -> bool:
    return isinstance(v, Mapping) and set(v) == {"name", "version"} and _is_text(v["name"]) and _is_text(v["version"])


def _is_list(check):
    return lambda v: isinstance(v, (list, tuple)) and len(v) <= 32 and all(check(x) for x in v)


# Section 3, "Req. = yes" rows whose source is the probe (the trust rows come from config instead).
REQUIRED_FIELDS: dict[str, Any] = {
    "worker_id": _is_text,
    "schema_version": _is_int,
    "protocol_version": _is_int,
    "worker_program_version": _is_text,
    "probe_time_ms": _is_int,
    "probe_hash": lambda v: type(v) is str and _HEX64.fullmatch(v) is not None,
    "os": _is_text,
    "arch": _is_text,
    "sandbox_mechanism": _is_text,
    "sandbox_ok": lambda v: type(v) is bool,
    "cpu_cores": lambda v: _is_int(v, 1),
    "total_ram_bytes": _is_int,
    "free_ram_bytes_at_probe": _is_int,
    "backends": _is_list(lambda b: b in BACKENDS),
    "gpus": _is_list(_is_gpu),
    "runtimes": _is_list(_is_runtime),
    "mode": lambda v: v in ("jobs", "serve", "mirror"),
}
OPTIONAL_FIELDS: dict[str, Any] = {
    "max_concurrent": lambda v: _is_int(v, 1),
    "disk_free_bytes": _is_int,
    "power_class": lambda v: v in ("laptop", "desktop"),
}


# ---------------------------------------------------------------- inputs

@dataclass(frozen=True)
class WorkerConfig:
    """The coordinator's own record of a worker (`workers` table): the only source of trust fields."""
    worker_id: str
    endpoint_url: str
    cert_fingerprint: str
    allowed_labels: tuple[str, ...]
    enabled: bool


@dataclass(frozen=True)
class Versions:
    """What the coordinator accepts; any other value in a probe record makes the worker ineligible."""
    schema_version: int = 1
    protocol_version: int = PROTOCOL_VERSION
    worker_program_versions: tuple[str, ...] = ()


@dataclass(frozen=True)
class JobRequirements:
    """Requirements are data (section 3, step 2). Empty `os` / `arch` / `runtime` mean "any"."""
    job_id: str
    labels: tuple[str, ...]
    backends: tuple[str, ...] = BACKENDS
    family: str = "llama"
    min_mem_bytes: int = 0
    os: tuple[str, ...] = ()
    arch: tuple[str, ...] = ()
    runtime: str = ""
    runtime_version: str = ""
    mode: str = "jobs"


@dataclass(frozen=True)
class EcInputs:
    """Coordinator-measured inputs for `E[C]` ranking (architecture section 5.1); never from a worker.
    `reliability` maps worker_id to a `reliability.Estimate` (its `r_permille` is used) or to `r_i` as
    per-mille int. Times are integer ms, work in reference ms, bandwidth in bytes per second."""
    work_ms: int                                  # w_j
    lease_detect_ms: int                          # D
    bytes_moved: int = 0                          # b_j (0 on a cache hit)
    verify_ms: int = 0                            # v: verify work a local run would skip
    reliability: Mapping[str, Any] = field(default_factory=dict)
    backlog_ms: Mapping[str, int] = field(default_factory=dict)       # Q_i
    latency_ms: Mapping[str, int] = field(default_factory=dict)       # L_i
    bandwidth_bps: Mapping[str, int] = field(default_factory=dict)    # B_i


@dataclass(frozen=True)
class Assignment:
    job_id: str
    snapshot_hash: str
    ranked: tuple[str, ...]                       # eligible worker ids, best first (frozen order)
    rejected: tuple[tuple[str, str], ...]         # (worker_id, reason), by worker_id
    policy: str = "tuple_rank"                    # the ranking actually used
    fallback: str = ""                            # why the E[C] flag fell back to tuple_rank, if it did
    expected_ms: tuple[tuple[str, int], ...] = () # (worker_id, E[C_ij]) in ranked order, E[C] only

    @property
    def worker_id(self) -> str | None:
        return self.ranked[0] if self.ranked else None

    @property
    def blocked_reason(self) -> str | None:
        """Empty set -> the job is blocked with the named reasons, never silently downgraded."""
        if self.ranked:
            return None
        return "no eligible worker" + "".join(f"; {w}: {r}" for w, r in self.rejected)


# ---------------------------------------------------------------- snapshot (pure)

def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def snapshot_hash(snapshot: Mapping) -> str:
    return hashlib.sha256(canonical_json(snapshot).encode("ascii")).hexdigest()


def _plain(v: Any) -> Any:
    if isinstance(v, Mapping):
        return {k: _plain(v[k]) for k in sorted(v)}
    if isinstance(v, (list, tuple)):
        return [_plain(x) for x in v]
    return v


def _record_view(record: Mapping | None) -> dict | None:
    """Known capability fields that pass their check; trust and unknown fields dropped; a failing
    field is listed under `invalid` instead of copied (so the snapshot is always plain JSON)."""
    if record is None:
        return None
    out: dict[str, Any] = {}
    invalid: list[str] = []
    for name, check in (*REQUIRED_FIELDS.items(), *OPTIONAL_FIELDS.items()):
        if name not in record:
            continue
        if check(record[name]):
            out[name] = _plain(record[name])
        else:
            invalid.append(name)
    out["invalid"] = sorted(invalid)
    return out


def _check_job(job: JobRequirements) -> None:
    if not _is_text(job.job_id):
        raise ValueError("job_id must be a short printable string")
    for name in ("labels", "backends", "os", "arch"):
        v = getattr(job, name)
        if not isinstance(v, tuple) or not all(type(x) is str for x in v):
            raise ValueError(f"{name} must be a tuple of strings")
    if not job.labels:
        raise ValueError("labels: a job with no privacy label is never scheduled")
    if not _is_int(job.min_mem_bytes):
        raise ValueError("min_mem_bytes must be a non-negative int")


def ec_ranking_enabled(coordinator_config: Mapping | None) -> bool:
    """The flag from the coordinator's own parsed config (`[dhca] ec_ranking = true`); off when absent.
    A value that is not a bool is refused rather than guessed."""
    table = (coordinator_config or {}).get("dhca", {})
    if not isinstance(table, Mapping):
        raise ValueError("dhca: must be a table")
    v = table.get("ec_ranking", False)
    if type(v) is not bool:
        raise ValueError("dhca.ec_ranking: must be true or false")
    return v


def _r_permille(v: Any) -> int | None:
    r = getattr(v, "r_permille", v)
    if r is None:
        return None
    if type(r) is not int or not 0 <= r <= 1000:
        raise ValueError("reliability estimates must be per-mille ints in [0, 1000]")
    return r


def _ec_tables(ec: EcInputs | None, worker_ids: Sequence[str]) -> tuple[dict, dict[str, dict]]:
    if ec is None:
        return {"policy": "ec_rank"}, {}
    for name in ("work_ms", "lease_detect_ms", "bytes_moved", "verify_ms"):
        if not _is_int(getattr(ec, name)):
            raise ValueError(f"ec.{name} must be a non-negative int")
    per = {}
    for wid in worker_ids:
        vals = {"backlog_ms": ec.backlog_ms.get(wid, 0), "latency_ms": ec.latency_ms.get(wid, 0),
                "bandwidth_bps": ec.bandwidth_bps.get(wid, 0)}
        if not all(_is_int(v) for v in vals.values()):
            raise ValueError(f"{wid}: backlog, latency and bandwidth must be non-negative ints")
        per[wid] = {"r_permille": _r_permille(ec.reliability.get(wid)), **vals}
    return {"policy": "ec_rank", "work_ms": ec.work_ms, "bytes_moved": ec.bytes_moved,
            "lease_detect_ms": ec.lease_detect_ms, "verify_ms": ec.verify_ms}, per


def build_snapshot(job: JobRequirements, configs: Sequence[WorkerConfig],
                   records: Mapping[str, Mapping], in_flight: Mapping[str, int],
                   versions: Versions = Versions(), benchmarks: Mapping[str, int] | None = None, *,
                   ec_ranking: bool = False, ec_inputs: EcInputs | None = None) -> dict:
    """Freeze everything `assign` may read into one plain, canonical-JSON-able dict. Only workers in the
    coordinator's config are candidates; a probe record for an unconfigured worker is ignored.
    `ec_ranking` (exactly True, from the coordinator) turns on `E[C]` ranking; off, `ec_inputs` is ignored."""
    _check_job(job)
    if type(ec_ranking) is not bool:
        raise ValueError("ec_ranking must be True or False")
    benchmarks = benchmarks or {}
    seen: set[str] = set()
    workers = []
    for cfg in configs:
        if type(cfg.worker_id) is not str or not WORKER_ID.fullmatch(cfg.worker_id):
            raise ValueError(f"worker_id {cfg.worker_id!r} is not [a-z0-9-]{{1,32}}")
    for cfg in sorted(configs, key=lambda c: c.worker_id):
        if cfg.worker_id in seen:
            raise ValueError(f"duplicate worker config: {cfg.worker_id}")
        seen.add(cfg.worker_id)
        bench = benchmarks.get(cfg.worker_id, 1000)
        n = in_flight.get(cfg.worker_id, 0)
        if not _is_int(bench, 1) or not _is_int(n):
            raise ValueError(f"{cfg.worker_id}: benchmark must be a positive int, in-flight a non-negative int")
        workers.append({
            "worker_id": cfg.worker_id,
            "config": {"endpoint_url": cfg.endpoint_url, "cert_fingerprint": cfg.cert_fingerprint,
                       "allowed_labels": sorted(set(cfg.allowed_labels)), "enabled": cfg.enabled is True},
            "record": _record_view(records.get(cfg.worker_id)),
            "bench_permille": bench,
            "in_flight": n,
        })
    out = {
        "v": SNAPSHOT_VERSION,
        "job": {"job_id": job.job_id, "labels": sorted(set(job.labels)), "backends": list(job.backends),
                "family": job.family, "min_mem_bytes": job.min_mem_bytes, "os": sorted(job.os),
                "arch": sorted(job.arch), "runtime": job.runtime, "runtime_version": job.runtime_version,
                "mode": job.mode},
        "versions": {"schema_version": versions.schema_version, "protocol_version": versions.protocol_version,
                     "worker_program_versions": sorted(set(versions.worker_program_versions))},
        "workers": workers,
    }
    if ec_ranking:
        out["ranking"], per = _ec_tables(ec_inputs, [w["worker_id"] for w in workers])
        for w in workers:
            if w["worker_id"] in per:
                w["ec"] = per[w["worker_id"]]
    return out


# ---------------------------------------------------------------- assignment (pure)

def _memory_for(record: Mapping, backend: str) -> int:
    if backend in _UNIFIED_BACKENDS:
        return record["free_ram_bytes_at_probe"]
    return max((g["vram_bytes"] for g in record["gpus"] if not g["unified_memory"]), default=0)


def _view(job: Mapping, w: Mapping) -> tuple[policies.WorkerView | None, str]:
    """Hard filter (section 3, step 3) in order; returns the policy view or the named reason."""
    cfg, rec = w["config"], w["record"]
    for label in job["labels"]:                                   # 1. privacy, from config only
        if label not in LABELS or label not in cfg["allowed_labels"]:
            return None, f"privacy:{label}"
        if label == "sensitive" and (w["worker_id"] != LOCAL_WORKER_ID or cfg["endpoint_url"]):
            return None, "privacy:sensitive"
    if cfg["enabled"] is not True:                                # 2. enabled, from config only
        return None, "disabled"
    if rec is None:                                               # default-deny on the record
        return None, "no_capability_record"
    for name in REQUIRED_FIELDS:
        if name in rec["invalid"]:
            return None, f"invalid:{name}"
        if name not in rec:
            return None, f"missing:{name}"
    if rec["worker_id"] != w["worker_id"]:
        return None, "worker_id_mismatch"
    v = job["versions"]
    if (rec["schema_version"] != v["schema_version"] or rec["protocol_version"] != v["protocol_version"]
            or rec["worker_program_version"] not in v["worker_program_versions"]):
        return None, "version_mismatch"                           # 3. versions
    if (job["os"] and rec["os"] not in job["os"]) or (job["arch"] and rec["arch"] not in job["arch"]):
        return None, "os_arch"                                    # 4. OS / arch
    rank = policies.BACKEND_RANK.get(job["family"], {})
    offered = sorted((b for b in job["backends"] if b in rec["backends"]), key=lambda b: (-rank.get(b, 0), b))
    if not offered:
        return None, "backend"                                    # 5. backend
    if job["runtime"] and not any(r["name"] == job["runtime"]
                                  and (not job["runtime_version"] or r["version"] == job["runtime_version"])
                                  for r in rec["runtimes"]):
        return None, "runtime"                                    # 6. runtime
    spec = _spec(job)
    for b in offered:                                             # 7. memory with headroom (policies)
        view = policies.WorkerView(worker_id=w["worker_id"], backend=b, free_ram_bytes=_memory_for(rec, b),
                                   bench_permille=w["bench_permille"])
        if policies.eligible(spec, view):
            break
    else:
        return None, "memory"
    if rec["sandbox_mechanism"] == "none" or rec["sandbox_ok"] is not True:
        return None, "sandbox"                                    # 8. sandbox_ok
    if rec["mode"] != job["mode"]:
        return None, "mode"                                       # 9. mode (tiers 1 and 2 exclusive)
    if w["in_flight"] >= rec.get("max_concurrent", 1):
        return None, "at_max_concurrent"                          # 10. not at max_concurrent
    return view, ""


def _spec(job: Mapping) -> policies.JobSpec:
    return policies.JobSpec(job_id=job["job_id"], work_ms=1, min_mem_bytes=job["min_mem_bytes"],
                            backends=tuple(job["backends"]), family=job["family"])


def _is_local(w: Mapping) -> bool:
    return w["worker_id"] == LOCAL_WORKER_ID and not w["config"]["endpoint_url"]


def _ec_order(job: Mapping, views: list[policies.WorkerView], workers: Mapping[str, Mapping],
              ranking: Mapping) -> tuple[list[tuple[int, str]] | None, str]:
    """`policies.ec_rank` over the filtered views, or (None, reason) to fall back to `tuple_rank`."""
    if "work_ms" not in ranking:
        return None, "no_ec_inputs"
    remote, local, backlog = [], [], {}
    for v in views:
        w = workers[v.worker_id]
        ec = w.get("ec")
        if ec is None:
            return None, f"missing_estimate:{v.worker_id}"
        backlog[v.worker_id] = ec["backlog_ms"]
        if _is_local(w):                                          # not estimated: r = 1, nothing to move
            local.append(replace(v, latency_ms=0, bandwidth_bps=0, alpha=1000, beta=0))
            continue
        r = ec["r_permille"]
        if r is None:
            return None, f"missing_estimate:{v.worker_id}"
        if ranking["bytes_moved"] > 0 and ec["bandwidth_bps"] <= 0:
            return None, f"missing_bandwidth:{v.worker_id}"
        r = max(1, r)
        remote.append(replace(v, latency_ms=ec["latency_ms"], bandwidth_bps=ec["bandwidth_bps"],
                              alpha=r, beta=1000 - r))
    spec = replace(_spec(job), work_ms=ranking["work_ms"], bytes_moved=ranking["bytes_moved"])
    d = ranking["lease_detect_ms"]
    scored = [(e, 1, wid) for e, wid in policies.ec_rank(spec, remote, backlog, d, ranking["verify_ms"])]
    scored += [(e, 0, wid) for e, wid in policies.ec_rank(replace(spec, bytes_moved=0), local, backlog, d, 0)]
    if len(scored) != len(views):                                 # the flag never changes the set
        return None, "ec_filter_mismatch"
    return [(e, wid) for e, _, wid in sorted(scored)], ""


def assign(snapshot: Mapping) -> Assignment:
    """Filter, then rank with `policies.tuple_rank`, or with `policies.ec_rank` when the snapshot carries
    the coordinator's `ranking` table. A pure function of the snapshot."""
    if snapshot.get("v") != SNAPSHOT_VERSION:
        raise ValueError("unknown snapshot version")
    job = {**snapshot["job"], "versions": snapshot["versions"]}
    views, rejected = [], []
    for w in sorted(snapshot["workers"], key=lambda w: w["worker_id"]):
        view, reason = _view(job, w)
        if view is None:
            rejected.append((w["worker_id"], reason))
        else:
            views.append(view)
    ranking = snapshot.get("ranking")
    if ranking is not None:
        if ranking.get("policy") != "ec_rank":
            raise ValueError("unknown ranking policy")
        order, fallback = _ec_order(job, views, {w["worker_id"]: w for w in snapshot["workers"]}, ranking)
        if order is not None:
            return Assignment(job_id=job["job_id"], snapshot_hash=snapshot_hash(snapshot),
                              ranked=tuple(wid for _, wid in order), rejected=tuple(rejected),
                              policy="ec_rank", expected_ms=tuple((wid, e) for e, wid in order))
    else:
        fallback = ""
    ranked = tuple(policies.tuple_rank(_spec(job), views))
    return Assignment(job_id=job["job_id"], snapshot_hash=snapshot_hash(snapshot), ranked=ranked,
                      rejected=tuple(rejected), fallback=fallback)


def offload_break_even(local_bench_permille: int, remote_bench_permille: int, *, latency_ms: int,
                       bytes_moved: int = 0, bandwidth_bps: int = 0, verify_ms: int = 0) -> Fraction | None:
    """Architecture section 5.3, ignoring queues and failures: `w* = (L + b/B + v) / (1/s_0 - 1/s_j)`,
    in reference ms, exact. Speeds are per-mille (1000 = reference), so a task of `w` reference ms takes
    `w * 1000 / s` ms. None when the remote worker is not faster (offloading never pays). A cache hit is
    `bytes_moved = 0`, which lowers `w*`; `v` is only verify work a local run would skip."""
    for name, v in (("latency_ms", latency_ms), ("bytes_moved", bytes_moved),
                    ("bandwidth_bps", bandwidth_bps), ("verify_ms", verify_ms)):
        if not _is_int(v):
            raise ValueError(f"{name} must be a non-negative int")
    if not (_is_int(local_bench_permille, 1) and _is_int(remote_bench_permille, 1)):
        raise ValueError("speeds must be positive per-mille ints")
    if bytes_moved and not bandwidth_bps:
        raise ValueError("bytes to move need a bandwidth")
    if remote_bench_permille <= local_bench_permille:
        return None
    overhead = latency_ms + verify_ms + (Fraction(bytes_moved * 1000, bandwidth_bps) if bytes_moved else 0)
    return Fraction(overhead) * local_bench_permille * remote_bench_permille / (
        1000 * (remote_bench_permille - local_bench_permille))


def offloads(work_ms: int, break_even: Fraction | None) -> bool:
    """Offload iff `C_remote < C_local`, that is iff `w > w*`; tasks with `w <= w*` stay local."""
    return break_even is not None and work_ms > break_even


def next_candidate(assignment: Assignment, tried: Sequence[str] | set[str]) -> str | None:
    """Busy at dispatch (section 3, step 6): the next worker in the frozen ranked list, or None."""
    return next((w for w in assignment.ranked if w not in tried), None)


# ---------------------------------------------------------------- store half (schema v12)

class _Tx:
    """`BEGIN IMMEDIATE` unless the caller already holds a transaction (then theirs is used)."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn, self.own = conn, not conn.in_transaction

    def __enter__(self):
        if self.own:
            self.conn.execute("BEGIN IMMEDIATE")
        return self.conn

    def __exit__(self, exc_type, exc, tb):
        if self.own:
            self.conn.execute("COMMIT" if exc_type is None else "ROLLBACK")
        return False


class _Savepoint:
    """All-or-nothing inside any transaction, the caller's included: on an error every statement since
    the savepoint is undone, so a failed insert never leaves a half-written acceptance behind."""

    def __init__(self, conn: sqlite3.Connection, name: str):
        self.conn, self.name = conn, name

    def __enter__(self):
        self.conn.execute(f"SAVEPOINT {self.name}")
        return self.conn

    def __exit__(self, exc_type, exc, tb):
        if exc_type is not None:
            self.conn.execute(f"ROLLBACK TO {self.name}")
        self.conn.execute(f"RELEASE {self.name}")
        return False


def _event(conn: sqlite3.Connection, task_id: str, kind: str, detail: Mapping, at: float) -> None:
    conn.execute("INSERT INTO task_events(task_id, seq, at, kind, detail_json) "
                 "SELECT ?, COALESCE(MAX(seq), 0) + 1, ?, ?, ? FROM task_events WHERE task_id=?",
                 (task_id, at, kind, canonical_json(dict(detail)), task_id))


def record_snapshot(conn: sqlite3.Connection, snapshot: Mapping, at: float) -> str:
    """Store the snapshot under its hash (the same content again is a no-op) and return the hash."""
    h = snapshot_hash(snapshot)
    conn.execute("INSERT INTO capability_snapshots(hash, snapshot_json, created_at) VALUES (?, ?, ?)",
                 (h, canonical_json(snapshot), at))
    return h


def load_reliability(conn: sqlite3.Connection, worker_ids: Sequence[str] = ()) -> dict[str, int]:
    """`r_i` per-mille for `EcInputs.reliability`, from `reliability.py` over the coordinator's own records."""
    from . import reliability                       # lazy: reliability imports this module
    return {w: e.r_permille for w, e in reliability.estimates(conn, worker_ids).items()}


def load_worker_configs(conn: sqlite3.Connection) -> tuple[WorkerConfig, ...]:
    return tuple(WorkerConfig(worker_id=r[0], endpoint_url=r[1], cert_fingerprint=r[2],
                              allowed_labels=tuple(json.loads(r[3])), enabled=bool(r[4]))
                 for r in conn.execute("SELECT worker_id, endpoint_url, cert_fingerprint, allowed_labels_json, "
                                       "enabled FROM workers ORDER BY worker_id"))


# No live dispatcher holds a lease longer than max_lease_total plus the ack and collect windows.
ORPHAN_AFTER_S = (LeaseConfig().max_lease_total_ms + 2 * LeaseConfig().ttl_ms) / 1000


def in_flight_counts(conn: sqlite3.Connection, *, now: float | None = None,
                     orphan_after_s: float = ORPHAN_AFTER_S) -> dict[str, int]:
    """The coordinator's own in-flight assignments per worker (held leases), from SQLite.

    With `now` (wall-clock seconds): a held row granted more than `orphan_after_s` ago is not counted.
    Such a row was left behind by a coordinator that stopped mid-job. The row itself is never changed."""
    marks = ",".join("?" * len(_HELD))
    args: list = [s.value for s in _HELD]
    extra = ""
    if now is not None:
        extra = " AND granted_at >= ?"
        args.append(now - orphan_after_s)
    return {r[0]: r[1] for r in conn.execute(
        f"SELECT worker_id, count(*) FROM job_leases WHERE state IN ({marks}){extra} "
        "GROUP BY worker_id ORDER BY worker_id", args)}


def save_lease(conn: sqlite3.Connection, lease: Lease, *, task_id: str, at: float,
               snapshot_hash: str | None = None, polled: bool = False) -> None:
    """Persist the pure machine's lease row (the `persist_epoch` action, and every later transition).
    The first row is written at the first offer and needs its snapshot hash; a new epoch needs one too.
    ACCEPTED is written only by `accept_result`."""
    if lease.state is State.ACCEPTED:
        raise LeaseError("ACCEPTED is written only by accept_result")
    worker, nonce = lease.worker_id or None, lease.lease_nonce or None
    if worker is not None and (type(worker) is not str or not WORKER_ID.fullmatch(worker)):
        raise LeaseError(f"worker_id {worker!r} is not [a-z0-9-]{{1,32}}")
    with _Tx(conn):
        row = conn.execute("SELECT task_id, epoch, snapshot_hash FROM job_leases WHERE job_id=?",
                           (lease.job_id,)).fetchone()
        if row is None:
            if snapshot_hash is None:
                raise LeaseError("the first lease row needs its snapshot hash")
            conn.execute("INSERT INTO job_leases(job_id, task_id, worker_id, epoch, attempt_no, state, lease_nonce, "
                         "snapshot_hash, granted_at, last_poll_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
                         (lease.job_id, task_id, worker, lease.epoch, lease.attempt_no, lease.state.value, nonce,
                          snapshot_hash, at))
            return
        if row[0] != task_id:
            raise LeaseError("job lease belongs to another task")
        new_epoch = lease.epoch != row[1]
        if new_epoch and snapshot_hash is None:
            raise LeaseError("a new offer needs its snapshot hash")
        conn.execute("UPDATE job_leases SET worker_id=?, epoch=?, attempt_no=?, state=?, lease_nonce=?, "
                     "snapshot_hash=?, granted_at=CASE WHEN ? THEN ? ELSE granted_at END, "
                     "last_poll_at=CASE WHEN ? THEN ? ELSE last_poll_at END WHERE job_id=?",
                     (worker, lease.epoch, lease.attempt_no, lease.state.value, nonce,
                      snapshot_hash if snapshot_hash is not None else row[2], new_epoch, at, polled, at,
                      lease.job_id))


def load_lease(conn: sqlite3.Connection, job_id: str) -> Lease | None:
    """The persisted part of a lease, for a coordinator restart: deadlines are in memory only, so the
    caller follows this with a `restart` event before anything else."""
    r = conn.execute("SELECT state, epoch, attempt_no, worker_id, lease_nonce FROM job_leases WHERE job_id=?",
                     (job_id,)).fetchone()
    if r is None:
        return None
    return Lease(job_id=job_id, state=State(r[0]), epoch=r[1], attempt_no=r[2], worker_id=r[3] or "",
                 lease_nonce=r[4] or "")


def accept_result(conn: sqlite3.Connection, *, job_id: str, epoch: int, output_manifest_hash: str,
                  at: float) -> bool:
    """Exactly-once acceptance (section 4): True iff this call accepted the job's result. A result under
    an expired, superseded or stale-epoch lease, or a second result for an accepted job, changes zero
    rows and returns False with a `result_rejected_stale` event holding the payload hash only."""
    if type(epoch) is not int or epoch < 1:
        raise ValueError("epoch must be a positive int")
    if type(output_manifest_hash) is not str or not _HEX64.fullmatch(output_manifest_hash):
        raise ValueError("output_manifest_hash must be SHA-256 hex")
    with _Tx(conn), _Savepoint(conn, "hera_accept_result"):
        lease = conn.execute("SELECT task_id, worker_id FROM job_leases WHERE job_id=?", (job_id,)).fetchone()
        if lease is None:
            return False                                 # no such job: nothing to accept, nowhere to log
        changed = conn.execute("UPDATE job_leases SET state='ACCEPTED' WHERE job_id=? AND epoch=? "
                               "AND state='COLLECTING'", (job_id, epoch)).rowcount
        if changed != 1:
            _event(conn, lease[0], "result_rejected_stale",
                   {"job_id": job_id, "epoch": epoch, "payload_hash": output_manifest_hash}, at)
            return False
        conn.execute("INSERT INTO job_results(job_id, epoch, output_manifest_hash, accepted_at) VALUES (?, ?, ?, ?)",
                     (job_id, epoch, output_manifest_hash, at))
        _event(conn, lease[0], "result_accepted",
               {"job_id": job_id, "epoch": epoch, "worker_id": lease[1],
                "output_manifest_hash": output_manifest_hash}, at)
        return True
