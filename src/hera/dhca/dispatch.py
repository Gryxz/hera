"""The production DHCA dispatch driver (docs/DHCA-v2.md sections 3, 4, 5, 7; unit W4.D).

`Dispatcher.run_job(job)` sends one command job to a worker and brings its result home:

    snapshot -> assign -> PICK -> save_lease (before the offer) -> upload -> offer -> poll -> result
    -> download -> record_worker_output -> accept_result -> release

Every lease transition is `leases.coordinator_step`, fed with an injected monotonic clock (`clock_ms`,
integer milliseconds); the driver only performs the actions the pure machine returns, in order, and
feeds back what happened as events. Wall-clock time (`wall`) goes into audit columns only. The lease row
is persisted with `scheduler.save_lease` after every transition and before any action, so the bumped
epoch is on disk before the offer leaves; a coordinator restart reloads it (`load_lease`) and continues
with a `restart` event.

- **Workers.** Candidates are the configured workers (`workers` table) that have a destination in the
  gateway, each probed through the gateway when a snapshot is taken (a worker that does not answer has
  no capability record and is ineligible), plus the coordinator itself (`worker_id = "local"`) when a
  local runtime is given. `scheduler.assign` ranks them; remote workers are tried first, in the frozen
  order, and the coordinator last. A worker that dies mid-job is expired by the lease machine; the job
  is re-queued, a fresh snapshot is taken, and it is re-offered to another worker or run locally.
- **Random identifiers.** A lease nonce (and a `new_job_id`) is drawn again while the gateway's own
  scanners would block it: random hex or a UUID can hold a digit run the personal-data scanner reads
  as a card or tracking number (about 1 lease in 400), and every request of that lease would be
  refused. The scanners are unchanged; the coordinator only never picks such a value.
- **Network.** Only through `privacy/gateway.py`: every request is a labelled `Gateway.send` whose
  control header is labelled by `protocol.label_control`; slices go through `transfer.upload` and
  `transfer.download`. This module imports no network library.
- **Allowed hashes.** Every allowed set is `transfer.allowed_hashes`, computed fresh for the request,
  the offer included; a download's set adds the worker's `ResultReply` (`reported=`).
- **Results are claims (D5).** Acceptance is integrity only. A result is a `mismatch` when: its job or
  epoch differs; a reported hash is not allowed for this worker; a reported hash is already in the
  local store but not indexed (never relabelled: it may be anything that lives here); bytes do not
  verify; the output record is malformed or its `exit` and `tree` differ from the `ResultReply`'s; the
  record's `tree` is not fetched and verified like every other output (taken from `outputs` when listed
  there, else its size is asked of the worker with `blob/has`). Only the tree's manifest object is
  fetched, never the members it names: the accepted result is the record, its stdout and stderr, and
  that manifest; the output files themselves stay on the worker. The accepted payload is the output
  record (docs/INFERENCE.md section 5), which names exit code, stdout, stderr and output tree. Nothing
  here writes a receipt or a verdict; `run_visible_checks` gives advisory per-check results only, and
  the oracle's own `verify` always runs on the coordinator.
- **Staging.** Downloads land in a per-job staging store (`paths.dhca_staging_dir()/<job_id>`), never
  in the artifact store. Only at acceptance are they copied into the store and indexed (an `adopting`
  journal names the objects being copied, so a crash between the copy and the index is rolled back:
  an object the journal names that is still unindexed is removed). Each copy gets an owner marker in
  staging (the store file's device and inode, synced right after the copy), and rollback removes only
  a file that still matches its marker: an unindexed object that was already in the store, one that
  appears there during the adoption (the result is then refused, censored) or one replaced since is
  never deleted. A crash in the instant between a copy and its marker leaves that one object unindexed
  rather than risk deleting someone else's. Staging is discarded on a rejected
  result, at acceptance, when the job ends, and when a `Dispatcher` starts (for every job not being
  collected). So a rejected result or a crash never leaves unindexed objects that would turn a later
  honest result naming the same bytes into a `mismatch`.
- **Lineage.** An output recorded for the first time derives from the job's spec and inputs; an output
  already indexed (the same bytes from an earlier job) only has its class raised and findings united:
  its `derived_from` is not extended, so it stays stable however many jobs produce it.
- **Release.** A held lease that ends in a failed attempt (the worker reported `failed`, or the result
  was a `mismatch`) is released at once, so the worker is not `busy` until its ttl.
- **Hidden checks never leave.** `run_visible_checks` builds jobs from visible contract checks only,
  and `transfer.upload` refuses any artifact holding hidden-check or receipt bytes before any byte.
  After the first job that is BLOCKED it sends no further check.
- **Measured outcomes (W4.2b).** Every attempt a remote worker held that ends in an acceptance, a
  `mismatch` or a lost lease gets one `worker_outcome` event (`reliability.record_outcome`), in the same
  transaction as the acceptance (`accept_result`) or as the lease row's move to FAILED_ATTEMPT / EXPIRED.
  Only what the coordinator measured decides it, never what the worker reported. An epoch the
  coordinator itself may have spoiled (a transfer it refused, a gateway refusal, its own restart, a
  local store error) gets no failure outcome. The coordinator's own runs (`local`) get none.
- **Known limit: existence of a guessed hash.** A worker can learn whether an object it names exists
  on the coordinator: a result naming a hash already indexed here (and reusable, or allowed for it) is
  accepted without a transfer, while an unknown one is fetched or refused. It learns one bit per guess
  and never the bytes; a sensitive object or one with a hidden-check or receipt lineage is a `mismatch`
  either way, but the difference in outcome still confirms that the hash exists. Guessing needs the
  hash first, so this matters only for content the worker can already predict.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import math
import os
import secrets
import shutil
import sqlite3
import stat
import sys
import tempfile
import time
import uuid
import warnings
from collections import deque
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable, Mapping, Sequence

from .. import paths
from ..artifacts import index, manifest
from ..artifacts.store import ArtifactCorrupt, LocalArtifactStore, check_id
from ..inference import InferenceRefused, JobSpec, encode_job_spec, label_parents, parse_job_spec
from ..privacy.gateway import Destination, Gateway, Segment, WorkerEndpoint
from ..privacy.labels import LabelStore
from ..privacy.scanners import BLOCKING, default_scanners
from ..types import CheckStatus, Label, RepoClass
from . import protocol as P
from . import reliability as R
from . import scheduler as S
from . import transfer as T
from .leases import TERMINAL, Ev, Event, Lease, LeaseConfig, State, Step, coordinator_step

LOCAL = S.LOCAL_WORKER_ID
WORKER_PROGRAM_VERSIONS = ("1",)            # what `hera.worker.server` reports (WORKER_PROGRAM_VERSION)
DEFAULT_VERSIONS = S.Versions(schema_version=1, protocol_version=P.PROTOCOL_VERSION,
                              worker_program_versions=WORKER_PROGRAM_VERSIONS)
COORDINATOR_CERT = "coordinator.crt"
COORDINATOR_KEY = "coordinator.key"
RECORD_CAP_BYTES = 64 * 1024
MAX_RESULT_OBJECT_BYTES = 512 * 2 ** 20      # one output object; equals sandbox.Limits.max_file_mb's default
MAX_RESULT_TOTAL_BYTES = 2 * 2 ** 30         # everything one result may make this computer download
MAX_TREE_MANIFEST_BYTES = 64 << 20           # same number as artifacts.manifest.MAX_MANIFEST_BYTES
FIRST_POLL_MS = 250                         # first poll after an accepted offer; doubles up to the interval
RECORD_KEYS = frozenset({"exit", "stderr", "stdout", "timed_out", "tree", "truncated"})
_ORIGIN = "local:dispatch"
_REPLAY_RELEASE_TIMEOUT_S = 1.0
_RELEASE_REASON = {State.ACCEPTED: "accepted", State.EXPIRED: "expired", State.FAILED_ATTEMPT: "failed",
                   State.FAILED: "failed", State.BUDGET_CENSORED: "budget"}
ABSENT_KIND = "worker_absent"                          # event kind: a worker missed the ready poll (R9.4)
_SELF_LOGGED = frozenset({"result_accepted", "result_rejected_stale"})   # accept_result writes these
_HELD = frozenset({State.OFFERED, State.OFFERED_UNSURE, State.RUNNING, State.COLLECTING})
ADOPTING = "adopting"                       # staging journal: objects being copied into the store
OWNED = "owned"                             # staging: one owner marker per copy the adoption made
_POSIX_MODES = os.name == "posix"           # can this computer read owner/group/world permission bits?


class DispatchError(Exception):
    """The driver cannot continue (a caller mistake, or the lease changed under it)."""


class CredentialError(DispatchError):
    """The coordinator's certificate or key is missing or unsafe; the message says how to fix it."""


class CredentialWarning(UserWarning):
    """The coordinator's key could not be checked on this computer (no POSIX permission bits)."""


# ================================================================ credentials

def coordinator_credentials(certs_dir: str | os.PathLike | None = None, *, cert: str | os.PathLike | None = None,
                            key: str | os.PathLike | None = None,
                            warn: Callable[[str], None] | None = None) -> tuple[str, str]:
    """Paths of this computer's client certificate and key (`<HERA_HOME>/certs/coordinator.{crt,key}`,
    or `cert` / `key` when given, as `hera worker probe --client-cert/--client-key` does).

    Refuses a missing file, and a key that other users can read (any group or world permission bit):
    it is the coordinator's identity to every worker. The message names the one command that fixes it.
    Off POSIX the bits cannot be read: that is reported through `warn` (default: a `CredentialWarning`),
    never skipped silently."""
    root = Path(certs_dir) if certs_dir is not None else paths.certs_dir()
    cert_p = Path(cert) if cert is not None else root / COORDINATOR_CERT
    key_p = Path(key) if key is not None else root / COORDINATOR_KEY
    for p in (cert_p, key_p):
        if not p.is_file():
            if cert is None and key is None:
                raise CredentialError(f"this computer's {p.name} is missing; put {COORDINATOR_CERT} and "
                                      f"{COORDINATOR_KEY} in {root}")
            raise CredentialError(f"the file {p} is missing")
    if _POSIX_MODES:
        mode = stat.S_IMODE(os.stat(key_p).st_mode)
        if mode & 0o077:
            raise CredentialError(f"the key {key_p} can be read by other users of this computer; "
                                  f"fix it with: chmod 600 {key_p}")
    else:
        msg = (f"this computer cannot check who may read the key {key_p} (its file permissions are not "
               "POSIX ones); make sure only your own account can read it")
        if warn is None:
            warnings.warn(msg, CredentialWarning, stacklevel=2)
        else:
            warn(msg)
    return str(cert_p), str(key_p)


def worker_destination(conn: sqlite3.Connection, worker_id: str, *, client_cert: str, client_key: str,
                       timeout_s: float = 60) -> Destination:
    """The gateway destination for one configured worker: its address and pinned certificate come
    from the `workers` table only."""
    row = conn.execute("SELECT endpoint_url, cert_fingerprint FROM workers WHERE worker_id=?",
                       (worker_id,)).fetchone()
    if row is None:
        raise DispatchError(f"no worker named {worker_id!r}")
    return Destination(worker_id, row[0], worker=WorkerEndpoint(fingerprint=row[1], client_cert=client_cert,
                                                                client_key=client_key, timeout_s=timeout_s))


# ================================================================ jobs and outcomes

_DRAWS = 64                                 # redraws of a random identifier the scanners would block


def _blocked_by(value: str, scanners: Sequence[Callable], blocking: Callable) -> bool:
    """Would `scanners` (with `blocking`) refuse a control header for `value` as it appears there (a
    JSON string)? A random hex string or UUID can hold a digit run that the personal-data scanner
    reads as a payment card or tracking number: about 1 random lease nonce in 550 and 1 job id in
    1100. Every request naming it would then be refused (`restricted data finding`)."""
    data = json.dumps(value).encode("ascii")
    found = [str(n) for s in scanners for n in s(data)]
    return bool(found) and bool(blocking(found))


def _draw(draw: Callable[[], str], scanners: Sequence[Callable], blocking: Callable) -> str:
    """A fresh random identifier that `scanners` do not block: drawn again while they would. The
    scanners are never relaxed; the coordinator only avoids choosing a value its own gateway refuses."""
    value = draw()
    for _ in range(_DRAWS):
        if not _blocked_by(value, scanners, blocking):
            break
        value = draw()
    return value


def new_job_id() -> str:
    """A random UUID job id that the default scanners do not block (see `_blocked_by`)."""
    return _draw(lambda: str(uuid.UUID(bytes=secrets.token_bytes(16), version=4)), default_scanners(), BLOCKING)


def wire_task_id(task_id: str) -> str:
    """The `task_id` an offer carries (a UUID): the task's own id if it is one, else derived from it.

    The offer's `task_id` field is typed `protocol.TASK_ID`, which the gateway never replaces by a
    placeholder (W4.G), because a UUID task id is the user's own text carried verbatim: a card-shaped
    one is scanned and refused. A derived id is coordinator-made, so it is derived again (with a
    counter, deterministically) while the default scanners would block it."""
    try:
        P.TASK_ID.check(task_id, "task_id")
        return task_id
    except P.ProtocolError:
        pass
    value = ""
    for n in range(_DRAWS):
        seed = task_id if n == 0 else f"{task_id}\x00{n}"
        value = str(uuid.UUID(bytes=hashlib.sha256(seed.encode("utf-8")).digest()[:16], version=4))
        if not _blocked_by(value, default_scanners(), BLOCKING):
            break
    return value


@dataclass(frozen=True)
class Job:
    """One unit of remote work. `spec_hash` is a stored, indexed command job spec; `uploads` are the
    other artifacts the worker needs (tree members, then the tree), all indexed. `task_id` is the HERA
    task the job serves: its lease rows and events are filed under it."""
    job_id: str
    task_id: str
    spec_hash: str
    uploads: tuple[str, ...] = ()
    pin_worker: str = ""                  # the one worker this job may go to ("" = any); never "local"
    expect_sizes: tuple[int, ...] = ()    # `train`: sizes of outputs beyond the first three; -N = up to N

    def __post_init__(self) -> None:
        P.UUID.check(self.job_id, "job_id")
        if not isinstance(self.task_id, str) or not self.task_id or len(self.task_id) > 128:
            raise ValueError("task_id must be a short non-empty string")
        check_id(self.spec_hash)
        object.__setattr__(self, "uploads", tuple(check_id(h) for h in self.uploads))
        if self.pin_worker:
            P.WORKER_ID.check(self.pin_worker, "pin_worker")
            if self.pin_worker == LOCAL:
                raise ValueError("a job cannot be pinned to the coordinator")
        sizes = tuple(self.expect_sizes)
        if any(type(n) is not int or n == 0 for n in sizes):
            raise ValueError("expect_sizes: non-zero integers only")
        object.__setattr__(self, "expect_sizes", sizes)


@dataclass(frozen=True)
class JobOutcome:
    """`state`: ACCEPTED, FAILED, BUDGET_CENSORED, or BLOCKED (no worker could take it; the lease, if
    any, stays QUEUED and `run_job` may be called again). For ACCEPTED, `record` is the output record
    (exit, stdout, stderr, timed_out, tree, truncated) stored under `record_hash`. A claim: never a
    verdict."""
    job_id: str
    state: str
    worker_id: str | None = None
    epoch: int = 0
    record_hash: str | None = None
    record: dict | None = None
    reason: str = ""


@dataclass
class _Run:
    job: Job
    spec: JobSpec
    parents: tuple[str, ...]
    labels: tuple[str, ...]
    lease: Lease
    persisted: tuple | None = None
    snapshot_hash: str | None = None
    order: tuple[str, ...] | None = None          # frozen candidate order of the current snapshot
    blocked_reason: str | None = None
    tried: set = field(default_factory=set)
    excluded: set = field(default_factory=set)
    rounds: int = 0
    next_poll_ms: int = 0
    poll_gap_ms: int = FIRST_POLL_MS
    next_fetch_ms: int = 0
    local_result: dict | None = None
    last_reason: str = ""
    accepted_record: str | None = None
    replay_release: bool = False
    censored: set = field(default_factory=set)    # epochs never counted against the worker
    pick_wait_ms: int = 0                         # set by `_pick` when it wants a look-again pause


class _Lost(Exception):
    def __init__(self, may_have_arrived: bool) -> None:
        super().__init__("transport error")
        self.may_have_arrived = may_have_arrived


class _Refused(Exception):
    """The gateway or a privacy rule refused the request: nothing was sent."""


def _sizes_expected(sizes: Sequence[int], expect: Sequence[int]) -> bool:
    """Can every size be matched to a distinct entry of `expect`? A positive entry is an exact size, a
    `-N` entry means any size up to N. Exact entries are used first."""
    if len(sizes) > len(expect):
        return False
    exact = list(n for n in expect if n > 0)
    rest = []
    for z in sizes:
        if z in exact:
            exact.remove(z)
        else:
            rest.append(z)
    caps = sorted((-n for n in expect if n < 0), reverse=True)
    rest.sort(reverse=True)
    return len(rest) <= len(caps) and all(z <= cap for z, cap in zip(rest, caps))


def _file_identity(st: os.stat_result) -> str:
    return f"{st.st_dev}:{st.st_ino}"


def _monotonic_ms() -> int:
    return time.monotonic_ns() // 1_000_000


def _nonce() -> str:
    return secrets.token_hex(32)


def _canonical(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def parse_record(data: bytes) -> dict:
    """The command output record (docs/INFERENCE.md section 5), strictly: canonical JSON with exactly
    its six keys and their types. Anything else raises `ValueError`."""
    if type(data) is not bytes or len(data) > RECORD_CAP_BYTES:
        raise ValueError("output record too large")
    try:
        obj = json.loads(data.decode("ascii"))
    except RecursionError:                         # worker-made bytes nested past the parser's depth
        raise ValueError("output record nested too deeply") from None
    if type(obj) is not dict or set(obj) != RECORD_KEYS:
        raise ValueError("output record has other fields")
    if not (obj["exit"] is None or type(obj["exit"]) is int):
        raise ValueError("output record: exit")
    for k in ("stdout", "stderr"):
        check_id(obj[k])
    if obj["tree"] is not None:
        check_id(obj["tree"])
    if type(obj["timed_out"]) is not bool or type(obj["truncated"]) is not bool:
        raise ValueError("output record: flags")
    if _canonical(obj) != data:
        raise ValueError("output record is not canonical")
    return obj


# ================================================================ the driver

def _reply_epoch(reply, lease) -> int:
    """The worker answers `unknown_job` with epoch 0 (it knows no epoch for the job). That reply answers
    the request just sent for `lease.epoch` on the pinned connection, so it is about the current epoch."""
    if reply.status == "unknown_job" and reply.epoch == 0:
        return lease.epoch
    return reply.epoch


class Dispatcher:
    """Runs jobs on workers through `gateway`, recording leases and results in `conn`.

    `local_runtime`: an `interfaces.WorkerRuntime` over the same artifact store, with a `mechanism`
    attribute, that makes the coordinator a last-resort candidate (the scheduler admits it only with a
    sandbox); None for remote only. `destinations`: worker id -> gateway destination name (default: the same name). `clock_ms`
    is the monotonic clock every lease decision reads; `wall` is audit time only; `sleep` waits
    (seconds); `nonce` draws lease nonces. `staging_dir`: where downloads wait for acceptance (default
    `paths.dhca_staging_dir()`); a new `Dispatcher` discards what it finds there for every job that is
    not being collected."""

    def __init__(self, conn: sqlite3.Connection, gateway: Gateway, artifacts, *,
                 local_runtime=None, destinations: Mapping[str, str] | None = None,
                 clock_ms: Callable[[], int] = _monotonic_ms, wall: Callable[[], float] = time.time,
                 sleep: Callable[[float], None] = time.sleep, nonce: Callable[[], str] = _nonce,
                 lease_config: LeaseConfig = LeaseConfig(), versions: S.Versions = DEFAULT_VERSIONS,
                 max_rounds: int = 3, staging_dir: str | os.PathLike | None = None) -> None:
        if gateway.conn is not conn:
            raise ValueError("the gateway must write to the same store")
        self.conn, self.gateway, self.artifacts = conn, gateway, artifacts
        self.local_runtime = local_runtime
        self.destinations = dict(destinations or {})
        self.clock_ms, self.wall, self.sleep, self.nonce = clock_ms, wall, sleep, nonce
        self.cfg, self.versions, self.max_rounds = lease_config, versions, max_rounds
        self.staging_root = Path(staging_dir) if staging_dir is not None else paths.dhca_staging_dir()
        self._clean_staging()

    # ---------------------------------------------------------------- staging (downloads before acceptance)
    def _staging_path(self, job_id: str) -> Path:
        P.UUID.check(job_id, "job_id")
        return self.staging_root / job_id

    def _staging(self, job_id: str) -> LocalArtifactStore:
        return LocalArtifactStore(self._staging_path(job_id))

    def _clean_staging(self) -> None:
        """At start: discard the staging of every job that is not being collected (a crash or a rejected
        result left it), rolling back any half-done adoption it records."""
        try:
            entries = sorted(self.staging_root.iterdir())
        except (FileNotFoundError, NotADirectoryError):
            return
        for p in entries:
            try:
                P.UUID.check(p.name, "job_id")
            except P.ProtocolError:
                continue                                  # not ours: left alone
            lease = S.load_lease(self.conn, p.name)
            if lease is None or lease.state is not State.COLLECTING:
                self._discard_staging(p.name)

    def _rollback_adoption(self, job_id: str) -> None:
        """Remove from the store every object the `adopting` journal names that is still unindexed (a
        crash came between copying it in and indexing it) and that is still the very file this adoption
        copied in (its owner marker, see `_mark_owned`), then drop the journal. An object without a
        marker, or whose file is not the marked one, is never deleted: it is not ours."""
        journal = self._staging_path(job_id) / ADOPTING
        try:
            names = json.loads(journal.read_text(encoding="ascii"))
        except FileNotFoundError:
            return
        except (OSError, ValueError, UnicodeDecodeError):
            names = []
        object_path = getattr(self.artifacts, "object_path", None)
        for h in names if isinstance(names, list) else []:
            try:
                check_id(h)
            except (ValueError, TypeError):
                continue
            if object_path is None or index.get(self.conn, h) is not None:
                continue
            mark = self._owner_mark(job_id, h)
            try:
                st = os.lstat(object_path(h))
            except FileNotFoundError:
                continue
            if mark is not None and _file_identity(st) == mark:
                try:
                    os.unlink(object_path(h))
                except FileNotFoundError:
                    pass
        journal.unlink(missing_ok=True)

    def _owner_path(self, job_id: str, h: str) -> Path:
        return self._staging_path(job_id) / OWNED / check_id(h)

    def _owner_mark(self, job_id: str, h: str) -> str | None:
        try:
            return self._owner_path(job_id, h).read_text(encoding="ascii")
        except (OSError, UnicodeDecodeError):
            return None

    def _mark_owned(self, job_id: str, h: str) -> None:
        """The owner marker of a copy this adoption just made: the store file's identity (device and
        inode), written to staging and synced before the object is indexed."""
        object_path = getattr(self.artifacts, "object_path", None)
        if object_path is None:                           # a store whose files cannot be removed here
            return
        p = self._owner_path(job_id, h)
        p.parent.mkdir(exist_ok=True)
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, _file_identity(os.lstat(object_path(h))).encode("ascii"))
            os.fsync(fd)
        finally:
            os.close(fd)

    def _discard_staging(self, job_id: str) -> None:
        self._rollback_adoption(job_id)
        shutil.rmtree(self._staging_path(job_id), ignore_errors=True)

    def _write_journal(self, job_id: str, hashes: Sequence[str]) -> None:
        journal = self._staging_path(job_id) / ADOPTING
        fd = os.open(journal, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, json.dumps(list(hashes)).encode("ascii"))
            os.fsync(fd)
        finally:
            os.close(fd)

    # ---------------------------------------------------------------- public entry point
    def run_job(self, job: Job) -> JobOutcome:
        """Run `job` to a terminal outcome (or BLOCKED). Re-entrant across restarts: an existing lease
        row for `job.job_id` is reloaded and continued. Resuming accepted remote work may send
        one bounded release request for its saved lease before returning the stored result."""
        run = self.start(job)
        while True:
            res = self.advance(run)
            if isinstance(res, JobOutcome):
                return res
            self.sleep(res / 1000)

    def start(self, job: Job) -> _Run:
        """Everything `run_job` does before its loop: read the spec, reload a lease row, and return the
        run state to pass to `advance`."""
        try:
            spec = parse_job_spec(self.artifacts.get(job.spec_hash))
        except InferenceRefused as e:
            raise DispatchError(f"bad job spec: {e}") from None
        if spec.workload not in ("command", "train") or not spec.inputs:
            raise DispatchError("only command and train jobs with an input tree are dispatched")
        if spec.workload == "train" and not job.pin_worker:
            raise DispatchError("a train job must be pinned to a worker")
        labels = tuple(sorted({index.label_of(self.conn, h).value for h in (job.spec_hash, *job.uploads)}))
        run = _Run(job, spec, label_parents(spec, job.spec_hash), labels, Lease(job.job_id))
        if (self._staging_path(job.job_id) / ADOPTING).exists():
            self._discard_staging(job.job_id)             # a crash during adoption: start the fetch afresh
        back = S.load_lease(self.conn, job.job_id)
        if back is not None:
            run.lease = back
            run.persisted = self._key(back)
            if back.state is State.ACCEPTED and back.worker_id not in ("", LOCAL):
                run.replay_release = self.conn.execute(
                    "SELECT 1 FROM job_leases WHERE job_id=? AND task_id=? AND NOT EXISTS ("
                    "SELECT 1 FROM task_events WHERE task_id=job_leases.task_id AND kind='accepted_release_observed' "
                    "AND json_extract(detail_json, '$.job_id')=job_leases.job_id "
                    "AND json_extract(detail_json, '$.epoch')=job_leases.epoch)",
                    (job.job_id, job.task_id)).fetchone() is not None
            if back.state not in TERMINAL:
                run.censored.add(back.epoch)              # this coordinator was down during the lease
                self._feed(run, Event(Ev.RESTART, self.clock_ms()))
        return run

    def advance(self, run: _Run) -> JobOutcome | int:
        """Do all the work that is due now. Returns a `JobOutcome` when the job is terminal or BLOCKED,
        else the milliseconds the caller may wait before calling again. Never sleeps."""
        job = run.job
        while True:
            L = run.lease
            if L.state in TERMINAL:
                self._discard_staging(job.job_id)
            if L.state is State.ACCEPTED:
                if run.replay_release:
                    run.replay_release = False
                    self._release(run, L, replay=True)
                return self._accepted(run)
            if L.state in TERMINAL:
                return JobOutcome(job.job_id, L.state.value, L.worker_id or None, L.epoch,
                                  reason=run.last_reason or L.state.value.lower())
            now = self.clock_ms()
            if L.state is State.QUEUED:
                picked = self._pick(run, now)
                if picked is None:
                    return JobOutcome(job.job_id, "BLOCKED", None, L.epoch,
                                      reason=run.blocked_reason or "no worker took the job")
                if picked is False:
                    return run.pick_wait_ms
                self._feed(run, picked)
                continue
            if L.worker_id == LOCAL and L.state is State.RUNNING and run.local_result is None:
                self._feed(run, self._run_local(run))
                continue
            elif L.state in (State.RUNNING, State.OFFERED_UNSURE) and now >= run.next_poll_ms:
                self._poll(run)
                continue
            elif L.state is State.COLLECTING and now >= run.next_fetch_ms:
                self._fetch(run)
                continue
            before = run.lease
            self._feed(run, Event(Ev.TICK, now))
            if run.lease.state is not before.state:
                continue
            return self._wait_ms(run, now)

    def censor(self, run: _Run) -> None:
        """End a held lease as BUDGET_CENSORED and release the worker (rule 7): the round driver calls
        this when a round deadline passes."""
        self._feed(run, Event(Ev.BUDGET, self.clock_ms()))

    # ---------------------------------------------------------------- the machine
    @staticmethod
    def _key(lease: Lease) -> tuple:
        return (lease.state, lease.epoch, lease.attempt_no, lease.worker_id, lease.lease_nonce)

    def _persist(self, run: _Run, polled: bool) -> None:
        lease = run.lease
        if lease.epoch == 0 or lease.state is State.ACCEPTED:
            return
        key = self._key(lease)
        if run.persisted == key and not (polled and lease.state not in TERMINAL):
            return
        new_epoch = run.persisted is None or run.persisted[1] != lease.epoch
        if new_epoch and run.snapshot_hash is None:
            raise DispatchError("a new offer needs its snapshot")
        S.save_lease(self.conn, lease, task_id=run.job.task_id, at=self.wall(),
                     snapshot_hash=run.snapshot_hash if new_epoch else None, polled=polled)
        run.persisted = key

    def _log(self, run: _Run, kinds: Sequence[str], lease: Lease) -> None:
        for kind in kinds:
            if kind in _SELF_LOGGED:
                continue
            detail = {"job_id": lease.job_id, "epoch": lease.epoch, "worker_id": lease.worker_id or None,
                      "attempt": lease.attempt_no, "state": lease.state.value}
            self.conn.execute("INSERT INTO task_events(task_id, seq, at, kind, detail_json) "
                              "SELECT ?, COALESCE(MAX(seq), 0) + 1, ?, ?, ? FROM task_events WHERE task_id=?",
                              (run.job.task_id, self.wall(), kind, S.canonical_json(detail), run.job.task_id))

    def _feed(self, run: _Run, first: Event, *, polled: bool = False) -> None:
        """Apply events to the machine in order: persist, log, then perform its actions (which may
        produce further events)."""
        queue = deque([(first, polled)])
        while queue:
            ev, polled_ev = queue.popleft()
            prev = run.lease
            step: Step = coordinator_step(prev, ev, self.cfg)
            run.lease = step.lease
            with S._Tx(self.conn):                          # the row, its events and its outcome together
                self._persist(run, polled_ev)
                self._log(run, step.log, step.lease)
                self._record_outcome(run, step)
            now = ev.now_ms
            if "job_requeued" in step.log:                  # a fresh snapshot for the next attempt
                run.order, run.tried, run.rounds, run.local_result = None, set(), 0, None
            if step.lease.state is State.RUNNING and prev.state is not State.RUNNING:
                run.poll_gap_ms = FIRST_POLL_MS
                run.next_poll_ms = now + run.poll_gap_ms
            if step.lease.state is State.COLLECTING and prev.state is not State.COLLECTING:
                run.next_fetch_ms = now
            for action in step.actions:
                if action == "send_offer":
                    queue.append((self._offer(run, now), False))
                elif action == "poll":
                    run.next_poll_ms = now
                elif action == "fetch_result":
                    run.next_fetch_ms = now
                elif action == "send_release":
                    self._release(run, step.lease)
                elif action == "next_worker":
                    run.tried.add(prev.worker_id)
            if (step.lease.state is State.FAILED_ATTEMPT and prev.state in _HELD
                    and "send_release" not in step.actions):
                self._release(run, step.lease)            # failed or mismatched: free the worker now

    def _record_outcome(self, run: _Run, step: Step) -> None:
        """The coordinator-measured outcome of a remote attempt that just ended without acceptance: a
        `mismatch` (the machine's `count_worker_fault`) or a lease that ended with no result."""
        L = step.lease
        if not L.worker_id or L.worker_id == LOCAL or L.epoch in run.censored:
            return
        if "count_worker_fault" in step.actions:
            outcome = R.FAULT
        elif "lease_expired" in step.log or "attempt_failed" in step.log:
            outcome = R.LOST
        else:
            return
        R.record_outcome(self.conn, task_id=run.job.task_id, job_id=L.job_id, epoch=L.epoch,
                         worker_id=L.worker_id, attempt=L.attempt_no, outcome=outcome, at=self.wall())

    def _wait_ms(self, run: _Run, now: int) -> int:
        L, cfg = run.lease, self.cfg
        due = [now + cfg.poll_interval_ms]
        if L.state in (State.RUNNING, State.OFFERED_UNSURE):
            due.append(run.next_poll_ms)
        if L.state is State.COLLECTING:
            due.append(run.next_fetch_ms)
        if L.deadline_ms is not None:
            due.append(L.deadline_ms)
        if L.started_ms is not None:
            due.append(L.started_ms + cfg.max_lease_total_ms)
        if L.retry_at_ms is not None:
            due.append(L.retry_at_ms)
        return max(1, min(due) - now)

    # ---------------------------------------------------------------- snapshot, assign, pick
    def _remote_ids(self) -> list[str]:
        return [c.worker_id for c in S.load_worker_configs(self.conn)
                if self._dest(c.worker_id) in self.gateway.destinations]

    def _dest(self, worker_id: str) -> str:
        return self.destinations.get(worker_id, worker_id)

    def _probe(self, worker_id: str) -> dict | None:
        """The worker's capability record (a claim), or None when it does not answer properly."""
        try:
            reply = self._call(worker_id, P.ProbeRequest(worker_id=worker_id), P.ProbeReply, task_id=None)
        except (_Lost, _Refused):
            return None
        if reply.worker_id != worker_id:
            return None
        return {k: v for k, v in dataclasses.asdict(reply).items() if v is not None}

    def _local_record(self) -> dict:
        mech = str(getattr(self.local_runtime, "mechanism", "none") or "none")
        os_name = {"linux": "linux", "darwin": "darwin"}.get(sys.platform, sys.platform)
        machine = os.uname().machine.lower() if hasattr(os, "uname") else ""
        arch = {"amd64": "x86_64", "aarch64": "arm64"}.get(machine, machine)

        def pages(name: str) -> int:
            try:
                return max(0, int(os.sysconf(name)) * int(os.sysconf("SC_PAGE_SIZE")))
            except (ValueError, OSError, AttributeError):
                return 0
        body = {"worker_id": LOCAL, "schema_version": self.versions.schema_version,
                "protocol_version": self.versions.protocol_version,
                "worker_program_version": (self.versions.worker_program_versions or ("1",))[0],
                "os": os_name, "arch": arch or "unknown", "sandbox_mechanism": mech, "sandbox_ok": mech != "none",
                "cpu_cores": max(1, min(4096, os.cpu_count() or 1)), "total_ram_bytes": pages("SC_PHYS_PAGES"),
                "free_ram_bytes_at_probe": pages("SC_AVPHYS_PAGES"), "backends": ["cpu"], "gpus": [],
                "runtimes": [], "mode": "jobs", "max_concurrent": 1}
        body["probe_hash"] = hashlib.sha256(_canonical(body)).hexdigest()
        body["probe_time_ms"] = int(self.wall() * 1000)
        return body

    def _snapshot(self, run: _Run) -> None:
        configs = list(S.load_worker_configs(self.conn))
        remote = set(self._remote_ids())
        configs = [c for c in configs if c.worker_id in remote]
        records = {}
        for c in configs:
            if c.enabled:
                r = self._probe(c.worker_id)
                if r is not None:
                    records[c.worker_id] = r
                else:                                     # asleep is not broken: an event, never an outcome
                    self._absent(run, c.worker_id, "snapshot")
        if self.local_runtime is not None:
            configs.append(S.WorkerConfig(LOCAL, "", "", S.LABELS, True))
            records[LOCAL] = self._local_record()
        req = S.JobRequirements(job_id=run.job.job_id, labels=run.labels)
        snap = S.build_snapshot(req, configs, records, S.in_flight_counts(self.conn, now=self.wall()), self.versions)
        assignment = S.assign(snap)
        run.snapshot_hash = S.record_snapshot(self.conn, snap, self.wall())
        ranked = assignment.ranked
        run.order = tuple(w for w in ranked if w != LOCAL) + ((LOCAL,) if LOCAL in ranked else ())
        pin = run.job.pin_worker
        if pin:                                           # a pinned job has one candidate, never local
            run.order = (pin,) if pin in ranked else ()
        run.blocked_reason = assignment.blocked_reason
        run.tried = set()

    def _absent(self, run: _Run, worker_id: str, stage: str) -> None:
        """Record that `worker_id` did not answer the ready poll. An event only: it is not a lease, not an
        epoch, and never reaches `reliability.record_outcome` (neither availability nor correctness)."""
        with S._Tx(self.conn):
            S._event(self.conn, run.job.task_id, ABSENT_KIND,
                     {"job_id": run.job.job_id, "worker_id": worker_id, "stage": stage}, self.wall())

    def _needed(self, run: _Run) -> set[str]:
        return {*run.job.uploads, run.job.spec_hash}

    def _pick(self, run: _Run, now: int):
        """A PICK event; False to wait and look again; None when the job is blocked."""
        if run.order is None:
            self._snapshot(run)
            if not run.order:
                if run.job.pin_worker:
                    run.blocked_reason = f"pinned worker {run.job.pin_worker} is not eligible"
                return None
        for wid in run.order:
            if wid in run.tried or wid in run.excluded:
                continue
            if wid != LOCAL and not self._needed(run) <= self._allowed(wid):
                run.excluded.add(wid)                     # a privacy rule keeps the job from this worker
                run.blocked_reason = f"privacy: {wid} may not receive this job's inputs"
                continue
            if wid != LOCAL and self._probe(wid) is None:     # the ready poll: the existing probe message
                run.excluded.add(wid)                          # skipped for this job; no lease, no outcome
                self._absent(run, wid, "ready_poll")
                run.blocked_reason = f"no worker ready: {wid} did not answer"
                continue
            run.local_result = None
            nonce = _draw(self.nonce, self.gateway.scanners, self.gateway.blocking)
            return Event(Ev.PICK, now, worker_id=wid, lease_nonce=nonce)
        if run.job.pin_worker:                            # never wait for, or move away from, the pinned worker
            run.blocked_reason = run.blocked_reason or f"pinned worker {run.job.pin_worker} did not take the job"
            return None
        run.rounds += 1
        if run.rounds >= self.max_rounds or all(w in run.excluded for w in run.order):
            run.blocked_reason = run.blocked_reason or "every candidate declined the job"
            return None
        run.order = None                                  # look again after a poll interval
        run.pick_wait_ms = self.cfg.poll_interval_ms
        return False

    # ---------------------------------------------------------------- requests through the gateway
    def _allowed(self, worker_id: str, reported: Sequence[P.ResultReply] = ()) -> frozenset[str]:
        return T.allowed_hashes(self.conn, self.gateway, worker_id, destination=self._dest(worker_id),
                                reported=reported)

    def _call(self, worker_id: str, msg, reply_type, *, task_id: str | None, allowed=None,
              worker_timeout_cap_s: float | None = None):
        header = P.encode(msg)
        if allowed is None:
            allowed = self._allowed(worker_id)
        try:
            control = P.label_control(self.gateway.labels, header, allowed_hashes=allowed)
        except P.HashNotAllowed:
            raise _Refused() from None
        timeout = {} if worker_timeout_cap_s is None else {"worker_timeout_cap_s": worker_timeout_cap_s}
        r = self.gateway.send(self._dest(worker_id), [Segment(control.artefact_id, header)],
                              purpose="dhca:" + msg.KIND, task_id=task_id, envelope=P.envelope, **timeout)
        if not r.sent:
            if r.transport_error:
                raise _Lost(r.may_have_arrived)
            raise _Refused()
        if r.status != 200:
            raise _Lost(True)
        try:
            reply, _ = P.unframe(r.body)
        except P.ProtocolError:
            raise _Lost(True) from None
        if type(reply) is not reply_type:
            raise _Lost(True)
        return reply

    def _offer(self, run: _Run, now: int) -> Event:
        L = run.lease
        if L.worker_id == LOCAL:
            ok = self.local_runtime is not None and not run.spec.params.get("env")
            return Event(Ev.OFFER_REPLY, self.clock_ms(), status="accepted" if ok else "refused", epoch=L.epoch)
        lost = Event(Ev.TRANSPORT_ERROR, self.clock_ms(), epoch=L.epoch, may_have_arrived=False)
        try:
            allowed = self._allowed(L.worker_id)
            for h in (*run.job.uploads, run.job.spec_hash):
                T.upload(self.gateway, self.artifacts, h, destination=self._dest(L.worker_id), allowed=allowed)
        except T.TransferInterrupted:
            return replace(lost, now_ms=self.clock_ms())   # the offer was never sent
        except T.TransferError as e:
            run.excluded.add(L.worker_id)
            run.censored.add(L.epoch)                     # refused here: not the worker's availability
            run.last_reason = f"transfer refused: {e.reason}"
            return replace(lost, now_ms=self.clock_ms())
        msg = P.OfferRequest(job_id=run.job.job_id, task_id=wire_task_id(run.job.task_id), worker_id=L.worker_id,
                             epoch=L.epoch, lease_nonce=L.lease_nonce, attempt_no=min(L.attempt_no, 1000),
                             ttl_ms=self.cfg.ttl_ms, job_spec_hash=run.job.spec_hash)
        try:
            reply = self._call(L.worker_id, msg, P.OfferReply, task_id=run.job.task_id)
        except _Lost as e:
            return Event(Ev.TRANSPORT_ERROR, self.clock_ms(), epoch=L.epoch, may_have_arrived=e.may_have_arrived)
        except _Refused:
            run.excluded.add(L.worker_id)
            run.censored.add(L.epoch)
            return replace(lost, now_ms=self.clock_ms())
        if reply.job_id != run.job.job_id:
            return Event(Ev.TRANSPORT_ERROR, self.clock_ms(), epoch=L.epoch, may_have_arrived=True)
        if reply.status == "refused":
            run.last_reason = f"refused: {reply.reason}"
        return Event(Ev.OFFER_REPLY, self.clock_ms(), status=reply.status, epoch=reply.epoch)

    def _poll(self, run: _Run) -> None:
        L = run.lease
        run.poll_gap_ms = min(run.poll_gap_ms * 2, self.cfg.poll_interval_ms)
        if L.worker_id == LOCAL:                          # after a restart this process holds no local run
            self._feed(run, Event(Ev.POLL_REPLY, self.clock_ms(), status="unknown_job", epoch=L.epoch))
            return
        msg = P.PollRequest(job_id=L.job_id, epoch=L.epoch, lease_nonce=L.lease_nonce)
        try:
            reply = self._call(L.worker_id, msg, P.PollReply, task_id=run.job.task_id)
        except (_Lost, _Refused) as e:
            if isinstance(e, _Refused):
                run.censored.add(L.epoch)
            run.next_poll_ms = self.clock_ms() + run.poll_gap_ms
            self._feed(run, Event(Ev.TRANSPORT_ERROR, self.clock_ms(), epoch=L.epoch,
                                  may_have_arrived=getattr(e, "may_have_arrived", False)))
            return
        run.next_poll_ms = self.clock_ms() + run.poll_gap_ms
        if reply.job_id != L.job_id:
            return
        if reply.status == "failed":
            run.last_reason = reply.reason
        self._feed(run, Event(Ev.POLL_REPLY, self.clock_ms(), status=reply.status, epoch=_reply_epoch(reply, L)),
                   polled=True)

    def _release(self, run: _Run, lease: Lease, *, replay: bool = False) -> None:
        """Best effort: a lost release only means the worker self-fences at its ttl."""
        if not lease.worker_id or lease.worker_id == LOCAL or not lease.lease_nonce:
            return
        msg = P.ReleaseRequest(job_id=lease.job_id, epoch=lease.epoch, lease_nonce=lease.lease_nonce,
                               reason=_RELEASE_REASON.get(lease.state, "superseded"))
        try:
            reply = self._call(lease.worker_id, msg, P.ReleaseReply, task_id=run.job.task_id,
                               worker_timeout_cap_s=_REPLAY_RELEASE_TIMEOUT_S if replay else None)
        except (_Lost, _Refused):
            return
        if lease.state is State.ACCEPTED and (reply.job_id, reply.epoch) == (lease.job_id, lease.epoch):
            # An exact reply confirms that this lease was released or is no longer held.
            self._log(run, ("accepted_release_observed",), lease)

    # ---------------------------------------------------------------- collecting a remote result
    def _fetch(self, run: _Run) -> None:
        L = run.lease
        if L.worker_id == LOCAL:                          # the coordinator's own run: nothing to transfer
            if run.local_result is None:                  # after a restart the local run is gone
                self._feed(run, Event(Ev.RESULT_REPLY, self.clock_ms(), status="unknown_job", epoch=L.epoch))
            else:
                self._verified(run, self._collect_local(run))
            return
        msg = P.ResultRequest(job_id=L.job_id, epoch=L.epoch, lease_nonce=L.lease_nonce)
        try:
            reply = self._call(L.worker_id, msg, P.ResultReply, task_id=run.job.task_id)
        except (_Lost, _Refused) as e:
            if isinstance(e, _Refused):
                run.censored.add(L.epoch)
            run.next_fetch_ms = self.clock_ms() + run.poll_gap_ms
            self._feed(run, Event(Ev.TRANSPORT_ERROR, self.clock_ms(), epoch=L.epoch,
                                  may_have_arrived=getattr(e, "may_have_arrived", False)))
            return
        if reply.job_id != L.job_id:
            run.next_fetch_ms = self.clock_ms() + run.poll_gap_ms
            return
        self._feed(run, Event(Ev.RESULT_REPLY, self.clock_ms(), status=reply.status, epoch=_reply_epoch(reply, L)))
        if run.lease.state is not State.COLLECTING:
            return
        if reply.status != "ok":
            run.next_fetch_ms = self.clock_ms() + run.poll_gap_ms
            return
        outcome = self._verify(run, reply)
        if outcome == "lost":
            run.next_fetch_ms = self.clock_ms() + run.poll_gap_ms
            return
        self._verified(run, outcome)

    def _verified(self, run: _Run, outcome: str) -> None:
        if outcome == "mismatch":
            run.last_reason = "the result did not verify"
            self._discard_staging(run.job.job_id)        # nothing of a rejected result is kept
        self._feed(run, Event(Ev.VERIFIED, self.clock_ms(), status=outcome))
        if outcome == "stale":                            # the row moved under us: believe the store
            back = S.load_lease(self.conn, run.job.job_id)
            if back is None or back.state is not State.ACCEPTED:
                raise DispatchError("the job's lease changed under the driver")
            run.lease = replace(back, last_now_ms=run.lease.last_now_ms)
            run.accepted_record = None

    def _verify(self, run: _Run, reply: P.ResultReply) -> str:
        """Integrity acceptance of one `ResultReply` (never a verdict): download, check, record, accept."""
        L, wid = run.lease, run.lease.worker_id
        if reply.job_id != L.job_id or reply.epoch != L.epoch or not reply.outputs:
            return "mismatch"
        sizes: dict[str, int] = {}
        for o in reply.outputs:
            if sizes.setdefault(o.hash, o.size) != o.size:
                return "mismatch"
        if reply.outputs[0].size > RECORD_CAP_BYTES:          # the output record: capped before any download
            return "mismatch"
        if any(o.size < 0 or o.size > MAX_RESULT_OBJECT_BYTES for o in reply.outputs) \
                or sum(sizes.values()) > MAX_RESULT_TOTAL_BYTES:
            return "mismatch"
        if run.spec.workload == "train" and (len(reply.outputs) < 3 or not _sizes_expected(
                [o.size for o in reply.outputs[3:]], run.job.expect_sizes)):
            # a train result always lists record, stdout, stderr first (equal hashes are listed twice), so
            # the outputs after them are sized before any download and can never start one place early
            return "mismatch"
        allowed = self._allowed(wid, reported=[reply])
        tree = reply.output_manifest_hash
        if tree not in sizes:                             # the record's tree is fetched and verified too
            here = index.get(self.conn, tree) if self.artifacts.has(tree) else None
            if here is not None:
                sizes[tree] = here["size"]                # checked below like any object already here
            elif self.artifacts.has(tree) or tree not in allowed:
                return "mismatch"
            else:
                try:
                    size = self._remote_size(wid, tree, allowed, run.job.task_id)
                except _Lost:
                    return "lost"
                except _Refused:
                    run.censored.add(L.epoch)
                    return "mismatch"
                if size is None or size > MAX_TREE_MANIFEST_BYTES:
                    return "mismatch"
                sizes[tree] = size
                if sum(sizes.values()) > MAX_RESULT_TOTAL_BYTES:
                    return "mismatch"
        staging = self._staging(L.job_id)
        for h, size in sizes.items():
            if self.artifacts.has(h):
                row = index.get(self.conn, h)
                if row is None:                           # here already, unindexed: never relabelled
                    return "mismatch"
                if row["size"] != size or not (h in allowed or self._reusable(h, row)):
                    return "mismatch"
                continue
            if h not in allowed:
                return "mismatch"
            try:                                          # into staging, never into the store
                T.download(self.gateway, staging, h, size, destination=self._dest(wid), allowed=allowed)
            except T.TransferInterrupted:
                return "lost"
            except T.TransferRefused:
                run.censored.add(L.epoch)                 # refused here, not a bad result
                return "mismatch"
            except T.TransferError:
                return "mismatch"
        record_hash = reply.outputs[0].hash
        try:
            src = staging if staging.has(record_hash) else self.artifacts
            record = parse_record(src.get(record_hash))
        except (ValueError, UnicodeDecodeError, KeyError, OSError):
            return "mismatch"
        if (record["exit"] != reply.exit_code or record["tree"] != tree or record["tree"] not in sizes
                or record["stdout"] not in sizes or record["stderr"] not in sizes):
            return "mismatch"
        # accepted by integrity: copy into the store and index, under the adoption journal
        known = {h for h in sizes if self.artifacts.has(h) and index.get(self.conn, h) is not None}
        new = [h for h in sizes if h not in known]
        if new:
            self._write_journal(L.job_id, new)
            try:
                for h in new:
                    if self.artifacts.has(h):             # appeared since it was checked: not ours, and
                        raise ValueError("an object appeared in the store")  # never relabelled
                    self.artifacts.put_file(staging.object_path(h), expected=h)
                    self._mark_owned(L.job_id, h)
            except (OSError, ValueError, ArtifactCorrupt):
                self._rollback_adoption(L.job_id)
                run.censored.add(L.epoch)                 # this store failed, not the worker
                return "mismatch"
        for h in sizes:
            if h in known:
                self._rerecord(h, wid, run.parents)
            else:
                T.record_worker_output(self.conn, self.artifacts, h, worker_id=wid, label_inputs=run.parents)
        with S._Tx(self.conn):                            # acceptance and its measured outcome together
            accepted = S.accept_result(self.conn, job_id=L.job_id, epoch=L.epoch,
                                       output_manifest_hash=record_hash, at=self.wall())
            if accepted and wid != LOCAL:
                R.record_outcome(self.conn, task_id=run.job.task_id, job_id=L.job_id, epoch=L.epoch,
                                 worker_id=wid, attempt=L.attempt_no, outcome=R.ACCEPTED, at=self.wall())
        self._discard_staging(L.job_id)                   # every object is indexed now: nothing rolls back
        if not accepted:
            return "stale"
        run.accepted_record = record_hash
        return "accepted"

    def _remote_size(self, wid: str, h: str, allowed, task_id: str) -> int | None:
        """The size of an object the worker holds, by `blob/has` (None: it does not hold it)."""
        reply = self._call(wid, P.BlobHasRequest(hash=h), P.BlobHasReply, task_id=task_id, allowed=allowed)
        if reply.hash != h or not reply.present:
            return None
        return reply.size

    def _rerecord(self, h: str, worker_id: str, parents: Sequence[str]) -> None:
        """An output already indexed here, produced again by a job: its class is raised to the job's
        strictest input class if that is stricter and the inputs' findings are united, but its
        `derived_from` is left as it is, so its lineage does not grow with every job."""
        labels = LabelStore(self.conn)
        ps = [labels.get(p) for p in parents]
        if not ps or any(p is None or p.repo_class is None for p in ps):
            raise T.TransferRefused("unlabelled input")
        cls = max((p.repo_class for p in ps), key=index.STRICTNESS.__getitem__)
        lid = index.label_id(h)

        def body() -> None:
            row = index.record(self.conn, self.artifacts, h, kind="worker-output", label=cls,
                               origin=f"worker:{worker_id}")
            old = labels.get(lid)
            have = set(old.restricted_findings if old else ())
            findings = have.union(*(p.restricted_findings for p in ps))
            if findings != have:
                labels.put(Label(lid, RepoClass(row["label"]), h, tuple(sorted(findings)),
                                 tuple(old.derived_from if old else ())))
        T._transaction(self.conn, "dhca_rerecord", body)

    def _reusable(self, h: str, row) -> bool:
        """An identical object already indexed here (for example an empty stderr): no transfer is
        needed, and recording it only ever raises its label. Never one that is sensitive or derives
        from a hidden check or a receipt."""
        if row["label"] == RepoClass.SENSITIVE.value:
            return False
        labels = LabelStore(self.conn)
        lab = labels.get(index.label_id(h))
        return lab is not None and not T._never_leaves_lineage(labels, lab)

    # ---------------------------------------------------------------- the coordinator as a worker
    def _run_local(self, run: _Run) -> Event:
        L, spec = run.lease, run.spec
        try:
            result = self.local_runtime.run(list(spec.params["argv"]), cwd_artifact=spec.inputs[0],
                                            limits=dict(spec.limits))
        except Exception:                                 # never leave the lease RUNNING
            result = {"status": "failed", "reason": "internal"}
        run.local_result = result
        if result.get("status") == "ok":
            return Event(Ev.POLL_REPLY, self.clock_ms(), status="done", epoch=L.epoch)
        run.last_reason = str(result.get("reason") or "internal")
        return Event(Ev.POLL_REPLY, self.clock_ms(), status="failed", epoch=L.epoch)

    def _collect_local(self, run: _Run) -> str:
        r = run.local_result or {}
        record = _canonical({"exit": r.get("exit_code"), "stderr": r.get("stderr_hash"),
                             "stdout": r.get("stdout_hash"), "timed_out": bool(r.get("timed_out")),
                             "tree": r.get("output_manifest_hash"), "truncated": bool(r.get("truncated"))})
        try:
            parse_record(record)
            outs = (r["stdout_hash"], r["stderr_hash"], r["output_manifest_hash"])
            if not all(self.artifacts.has(h) for h in outs):
                return "mismatch"
            record_hash = self.artifacts.put(record)
            for h in dict.fromkeys((record_hash, *outs)):     # the tree too: never left unindexed here
                if index.get(self.conn, h) is not None:
                    self._rerecord(h, LOCAL, run.parents)
                else:
                    T.record_worker_output(self.conn, self.artifacts, h, worker_id=LOCAL,
                                           label_inputs=run.parents)
        except (ValueError, KeyError, OSError, TypeError, T.TransferError):
            return "mismatch"
        if not S.accept_result(self.conn, job_id=run.lease.job_id, epoch=run.lease.epoch,
                               output_manifest_hash=record_hash, at=self.wall()):
            return "stale"
        run.accepted_record = record_hash
        return "accepted"

    def _accepted(self, run: _Run) -> JobOutcome:
        L = run.lease
        h = run.accepted_record
        if h is None:
            row = self.conn.execute("SELECT output_manifest_hash FROM job_results WHERE job_id=?",
                                    (L.job_id,)).fetchone()
            h = row[0] if row else None
        try:
            record = parse_record(self.artifacts.get(h)) if h else None
        except (ValueError, UnicodeDecodeError, KeyError, OSError):
            record = None
        return JobOutcome(L.job_id, State.ACCEPTED.value, L.worker_id or None, L.epoch, h, record)


# ================================================================ visible checks on a worker (advisory)

@dataclass(frozen=True)
class WorkerCheck:
    """One visible check run as a worker job. `status` is None when it did not run on a worker (see
    `note`). Advisory only: it never enters a receipt or a verdict."""
    check_id: str
    status: CheckStatus | None
    worker_id: str | None
    output_digest: str = ""
    note: str = ""


def _local_only(cc) -> str:
    """Why a contract check cannot be expressed as a worker job (empty: it can)."""
    if cc.env:
        return "needs environment variables"
    if cc.stdin:
        return "needs standard input"
    if cc.needs_node:
        return "needs Node"
    if cc.files_equal or cc.files_contain:
        return "checks files the program writes"
    return ""


def run_visible_checks(dispatcher: Dispatcher, repo, checkset, commit: str, *, repo_class: RepoClass,
                       task_id: str | None = None) -> tuple[WorkerCheck, ...]:
    """Run the visible contract checks of `checkset` on candidate `commit` as worker jobs and compare
    each output with the check's expectations here. Hidden checks are never read. The results are
    advice: the caller still runs the oracle's own `verify`."""
    from ..oracle import checkstore
    from ..oracle.adapters import get_adapter
    from ..oracle.contract import OWNED_DIRS, evaluate, load_contract_file
    from ..sandbox import RunResult
    from ..workspace import find_escaping_symlinks
    if repo_class is RepoClass.SENSITIVE:
        raise DispatchError("this task's code is sensitive (or has no class in policy.toml) and never "
                            "goes to a worker")
    checkstore.verify_integrity(checkset)
    drafts = sorted((d for d in checkset.checks if d.runner == "contract" and d.visibility == "visible"),
                    key=lambda d: d.check_id)
    defs = {}
    root = checkstore.visible_dir(checkset)
    for rel in sorted({d.relpath for d in drafts}):
        data = (root / rel).read_bytes()
        if hashlib.sha256(data).hexdigest() != checkset.files[rel]:
            raise checkstore.CheckStoreTampered("a contract file does not match its hash")
        for cc in load_contract_file(data, rel):
            defs[(rel, cc.node)] = cc
    conn, store, gw = dispatcher.conn, dispatcher.artifacts, dispatcher.gateway
    adapter = get_adapter(checkset.adapter)
    base_tree = repo.read_tree(repo.base_commit, adapter.is_protected)
    base_links = repo.read_links(repo.base_commit, adapter.is_protected)
    out: list[WorkerCheck] = []
    co = repo.verification_checkout(commit)
    tmp = Path(tempfile.mkdtemp(prefix="hera-dispatch-"))
    try:
        adapter.prepare(co, checkset, base_tree=base_tree, include_hidden=False, base_links=base_links)
        real = os.path.realpath(co)
        empty = tmp / "no-files"
        empty.mkdir()
        blocked = ""                                      # after the first BLOCKED job, nothing more is sent
        for n, d in enumerate(drafts):
            cc = defs[(d.relpath, d.node)]
            why = _local_only(cc)
            if why:
                out.append(WorkerCheck(d.check_id, None, None, note=f"runs only on this computer ({why})"))
                continue
            if blocked:
                out.append(WorkerCheck(d.check_id, None, None,
                                       note=f"not sent: an earlier check was blocked ({blocked})"))
                continue
            src = tmp / f"tree-{n}"
            shutil.copytree(co, src, symlinks=True, ignore=lambda s, names: [
                x for x in names if x in OWNED_DIRS or x == ".git"] if os.path.realpath(s) == real else [])
            for rel in find_escaping_symlinks(src):
                os.unlink(src / rel)
            for rel, text in cc.files:
                (src / rel).parent.mkdir(parents=True, exist_ok=True)
                (src / rel).write_text(text, encoding="utf-8")
            try:
                tree = store.put_tree(src)
                members = list(dict.fromkeys(e["sha256"] for e in manifest.load_tree(store, tree)))
            except (manifest.TreeError, ValueError, OSError) as e:
                out.append(WorkerCheck(d.check_id, None, None, note=f"not sent: {type(e).__name__}"))
                continue
            spec = encode_job_spec(JobSpec(workload="command", model_ref=None, inputs=(tree,),
                                           params={"argv": list(cc.argv), "env": {}}, requires={},
                                           limits={"wall_s": max(1, math.ceil(cc.timeout_s))},
                                           determinism="nondeterministic"))
            spec_h = store.put(spec)
            for h, kind in [*((m, "dataset") for m in members), (tree, "manifest"), (spec_h, "config")]:
                row = index.record(conn, store, h, kind=kind, label=repo_class, origin=_ORIGIN)
                if row["scanned_at"] is None:
                    T.scan_artifact(conn, store, h, scanners=gw.scanners, blocking=gw.blocking, clock=gw.clock)
            job = Job(new_job_id(), task_id or repo.task_id, spec_h, (*members, tree))
            res = dispatcher.run_job(job)
            if res.state == State.ACCEPTED.value and res.record is not None:
                rec = res.record
                stdout, stderr = store.get(rec["stdout"]), store.get(rec["stderr"])
                rr = RunResult(rec["exit"], stdout, stderr, rec["timed_out"], rec["truncated"], 0.0, "none")
                status, _failed = evaluate(cc, rr, empty)
                digest = hashlib.sha256(stdout + stderr).hexdigest() if status is not CheckStatus.PASS else ""
                out.append(WorkerCheck(d.check_id, status, res.worker_id, digest))
            elif res.state == State.FAILED.value and res.reason == "timeout":
                out.append(WorkerCheck(d.check_id, CheckStatus.TIMEOUT, res.worker_id, note="timed out"))
            else:
                out.append(WorkerCheck(d.check_id, None, res.worker_id,
                                       note=f"not run on a worker: {res.state.lower()} ({res.reason})"))
                if res.state == "BLOCKED":
                    blocked = res.reason or "no worker took the job"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        repo.cleanup_verification(co)
    return tuple(out)


__all__ = ["COORDINATOR_CERT", "COORDINATOR_KEY", "CredentialError", "CredentialWarning", "DispatchError",
           "Dispatcher", "Job",
           "JobOutcome", "WorkerCheck", "coordinator_credentials", "new_job_id", "parse_record",
           "run_visible_checks", "wire_task_id", "worker_destination"]
