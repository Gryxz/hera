"""Worker runtime: run one job locally, in the sandbox, in a disposable workspace (DHCA v2 sections 4, 7, 8).

`LocalWorkerRuntime.run(argv, cwd_artifact=..., limits=...)` implements `interfaces.WorkerRuntime`:

1. Refuse when the sandbox mechanism is `none`, unless the runtime was built with
   `allow_unsandboxed=True` (DHCA section 8: a worker runs bwrap; `none` is only for local tests).
2. With a `LeaseSlot`, run only while the slot holds a live lease (checked by the worker's own
   monotonic clock, through `dhca.leases.worker_step`); otherwise the job is fenced and never starts.
3. Fetch the input tree by hash and verify it before anything runs: the manifest must hash to
   `cwd_artifact` and parse, every member must be present, and every member is re-hashed while it is
   copied into the workspace (`artifacts.manifest.materialize`). Any mismatch refuses the job.
4. Run `argv` through `hera.sandbox.run` with the workspace as its only writable directory.
5. Store the workspace afterwards as a tree artifact, and stdout and stderr as artifacts, and return
   their hashes. The workspace is deleted whatever happens.
6. Self-fence: if the lease ran out (or was superseded or released) while the job ran, the output is
   discarded and nothing is returned but `status: fenced`. A fence takes effect when the sandbox call
   returns: `sandbox.run` offers no cancel, so a fenced job runs until it exits or hits `wall_s`.

Every result dict has the same keys:
`status` (`ok` | `failed` | `refused` | `fenced`), `reason` (`none`, or for `failed`/`refused` one of
`timeout`, `sandbox_error`, `internal`, `sandbox_unavailable`, `hash_mismatch`, `input_missing`, the
names `dhca.protocol` uses), `exit_code`, `timed_out`, `truncated`, `wall_s`, `mechanism`,
`input_hash`, `output_manifest_hash`, `outputs` (list of `{path, hash, size}`), `stdout_hash`,
`stderr_hash`. Only `ok` carries outputs. A nonzero exit code is still `ok`: the command ran and its
result (for example failing visible checks) is the output; the verdict is never the worker's (D5).
Caller mistakes (bad argv, bad limits, a malformed hash) raise `ValueError`.

This module calls `hera.sandbox.run` directly rather than `agent.tools.run_sandboxed`: importing
`agent/tools.py` loads `privacy/gateway.py` and with it a network library, and the worker runtime
imports none (test). It resolves `{python}` in `argv[0]` the way `run_sandboxed` does."""
from __future__ import annotations

import dataclasses
import os
import shutil
import stat
import sys
import tempfile
import threading
import time
from typing import Callable, Mapping, Sequence

from .. import sandbox
from ..artifacts import manifest
from ..artifacts.store import ArtifactCorrupt, ArtifactNotFound, check_id
from ..dhca.leases import WEv, WorkerEvent, WorkerLease, WorkerStep, WState, worker_step

WORKSPACE_PREFIX = "hera-job-"
MAX_ARGV = 1000
MECHANISMS = ("sandbox-exec", "bwrap", "none")
_LIMIT_FIELDS = frozenset(f.name for f in dataclasses.fields(sandbox.Limits))
_NULLABLE_LIMITS = frozenset({"memory_mb", "max_procs", "max_file_mb"})


def _monotonic_ms() -> int:
    return time.monotonic_ns() // 1_000_000


# ================================================================ lease slot

class LeaseSlot:
    """The worker's single job slot. Every change goes through `leases.worker_step`, under a lock, with
    the time read from `clock_ms` (monotonic milliseconds) inside the lock, so the listener thread
    (offers, polls, releases) and the running job see one ordered history."""

    def __init__(self, clock_ms: Callable[[], int] = _monotonic_ms) -> None:
        self._clock = clock_ms
        self._lock = threading.Lock()
        self._lease = WorkerLease()

    @property
    def lease(self) -> WorkerLease:
        with self._lock:
            return self._lease

    def apply(self, kind: WEv, **fields) -> WorkerStep:
        """Apply one worker event (offer, poll, result, release, tick, restart) stamped with now."""
        with self._lock:
            step = worker_step(self._lease, WorkerEvent(kind, self._clock(), **fields))
            self._lease = step.lease
            return step

    # -- used by the runtime ------------------------------------------------------------------
    def _token(self, lease: WorkerLease) -> tuple[str, int, str]:
        return (lease.job_id, lease.epoch, lease.lease_nonce)

    def current(self) -> tuple[str, int, str] | None:
        """Tick, then the running lease's (job_id, epoch, nonce), or None when no live lease is held."""
        with self._lock:
            step = worker_step(self._lease, WorkerEvent(WEv.TICK, self._clock()))
            self._lease = step.lease
            return self._token(step.lease) if step.lease.state is WState.RUNNING else None

    def holds(self, token: tuple[str, int, str]) -> bool:
        """Tick, then whether the lease `token` names is still the running one."""
        with self._lock:
            step = worker_step(self._lease, WorkerEvent(WEv.TICK, self._clock()))
            self._lease = step.lease
            return step.lease.state is WState.RUNNING and self._token(step.lease) == token

    def finish(self, token: tuple[str, int, str], ok: bool) -> bool:
        """Report the job finished. False (emit nothing) when the lease ran out, was superseded or
        was released meanwhile."""
        with self._lock:
            now = self._clock()
            lease = worker_step(self._lease, WorkerEvent(WEv.TICK, now)).lease
            if lease.state is not WState.RUNNING or self._token(lease) != token:
                self._lease = lease
                return False
            step = worker_step(lease, WorkerEvent(WEv.FINISHED, now, ok=ok))
            self._lease = step.lease
            return (step.lease.state in (WState.DONE, WState.FAILED)
                    and "discard_output" not in step.actions)


# ================================================================ argument checks

def _check_argv(argv: Sequence[str]) -> list[str]:
    if isinstance(argv, (str, bytes)) or not isinstance(argv, Sequence):
        raise ValueError("argv must be a list of strings")
    out = list(argv)
    if not 1 <= len(out) <= MAX_ARGV:
        raise ValueError(f"argv must have 1 to {MAX_ARGV} elements")
    for a in out:
        if not isinstance(a, str) or "\0" in a:
            raise ValueError("argv elements must be strings without NUL")
    if not out[0] or out[0].startswith("-"):
        raise ValueError("argv must start with a program name")
    if out[0] == "{python}":
        out[0] = sys.executable
    return out


_MAX_LIMIT = 2 ** 62


def _check_limits(limits: Mapping) -> sandbox.Limits:
    if not isinstance(limits, Mapping):
        raise ValueError("limits must be a mapping")
    unknown = set(limits) - _LIMIT_FIELDS
    if unknown:
        raise ValueError(f"unknown limits: {sorted(map(str, unknown))}")
    for k, v in limits.items():
        if v is None and k in _NULLABLE_LIMITS:
            continue
        kinds = (int, float) if k == "wall_s" else (int,)
        if isinstance(v, bool) or not isinstance(v, kinds) or not v > 0:
            raise ValueError(f"limit {k} must be a positive number")
        if k != "wall_s" and v > _MAX_LIMIT:             # sandbox.run refuses limits setrlimit cannot take
            raise ValueError(f"limit {k} is too large")
    return sandbox.Limits(**limits)


# ================================================================ workspace helpers

def _open_up(root: str, *, dirs: int, files: int) -> None:
    """Add permission bits to every directory and regular file under `root` (never via a symlink),
    so a job that chmodded its workspace cannot stop it being stored or deleted."""
    def add(p: str, bits: int) -> None:
        try:
            st = os.lstat(p)
            if stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode):
                os.chmod(p, stat.S_IMODE(st.st_mode) | bits)
        except OSError:
            pass
    add(root, dirs)
    for dirpath, dirnames, filenames in os.walk(root):   # top-down: opened before it is entered
        for d in dirnames:
            add(os.path.join(dirpath, d), dirs)
        for f in filenames:
            add(os.path.join(dirpath, f), files)


def _remove_tree(path: str) -> None:
    try:
        if not stat.S_ISDIR(os.lstat(path).st_mode):
            os.unlink(path)
            return
    except FileNotFoundError:
        return
    _open_up(path, dirs=0o700, files=0)
    shutil.rmtree(path, ignore_errors=True)


# ================================================================ runtime

class LocalWorkerRuntime:
    """`interfaces.WorkerRuntime` over a local artifact store and `hera.sandbox`.

    `store`: a `StreamingArtifactStore` (inputs are fetched from it, outputs put into it).
    `mechanism`: sandbox mechanism (default `sandbox.detect_mechanism()`).
    `allow_unsandboxed`: run even when the mechanism is `none` (NO network or filesystem isolation).
    `lease`: the worker's `LeaseSlot`; None for a local run with no lease (no fencing).
    `workspace_root`: where per-job workspaces are made (default: the system temp directory). When
    given, workspaces left there by an earlier process are deleted on construction (worker restart),
    so one runtime owns one `workspace_root`.

    Under a lease, every outcome after the lease check (refusals included) is reported to the slot as
    `finished`, so the coordinator's next poll sees `done` or `failed` rather than `running`."""

    def __init__(self, store, *, mechanism: str | None = None, allow_unsandboxed: bool = False,
                 lease: LeaseSlot | None = None, workspace_root: str | os.PathLike | None = None) -> None:
        self.store = store
        self.mechanism = sandbox.detect_mechanism() if mechanism is None else mechanism
        if self.mechanism not in MECHANISMS:
            raise ValueError(f"unknown sandbox mechanism: {self.mechanism!r}")
        self.allow_unsandboxed = bool(allow_unsandboxed)
        self.lease = lease
        self.workspace_root = None if workspace_root is None else os.fspath(workspace_root)
        if self.workspace_root is not None:
            os.makedirs(self.workspace_root, exist_ok=True)
            self.discard_workspaces()

    def discard_workspaces(self) -> None:
        """Delete every workspace under `workspace_root` (only call when no job is running)."""
        if self.workspace_root is None:
            return
        with os.scandir(self.workspace_root) as it:
            stale = [e.path for e in it if e.name.startswith(WORKSPACE_PREFIX)
                     and e.is_dir(follow_symlinks=False)]
        for p in stale:
            _remove_tree(p)

    # -- results ------------------------------------------------------------------------------
    def _result(self, status: str, reason: str, input_hash: str, **fields) -> dict:
        out = {"status": status, "reason": reason, "exit_code": None, "timed_out": False,
               "truncated": False, "wall_s": None, "mechanism": self.mechanism,
               "input_hash": input_hash, "output_manifest_hash": None, "outputs": [],
               "stdout_hash": None, "stderr_hash": None}
        out.update(fields)
        return out

    # -- the protocol method ------------------------------------------------------------------
    def run(self, argv: Sequence[str], *, cwd_artifact: str, limits: dict,
            gpu: str | None = None, read_only: Sequence[str] = (),
            limits_obj: sandbox.Limits | None = None) -> dict:
        argv = _check_argv(argv)
        lim = _check_limits(limits) if limits_obj is None else limits_obj
        check_id(cwd_artifact)
        if self.lease is None:
            return self._execute(argv, cwd_artifact, lim, None, read_only, gpu, limits_obj is not None)
        token = self.lease.current()
        if token is None:                                # no live lease: never start
            return self._result("fenced", "none", cwd_artifact)
        try:
            result = self._execute(argv, cwd_artifact, lim, token, read_only, gpu, limits_obj is not None)
        except BaseException:
            self.lease.finish(token, ok=False)           # never leave the slot RUNNING
            raise
        if result["status"] == "fenced" or not self.lease.finish(token, ok=result["status"] == "ok"):
            return self._result("fenced", "none", cwd_artifact)
        return result

    # -- steps --------------------------------------------------------------------------------
    def _check_input(self, tree_id: str) -> str | None:
        """The input tree's manifest hashes to its id and parses, and every member is present."""
        try:
            data = self.store.get(tree_id)
        except ArtifactNotFound:
            return "input_missing"
        except ArtifactCorrupt:
            return "hash_mismatch"
        try:
            entries = manifest.parse_manifest(data)
        except manifest.TreeError:
            return "input_missing"                       # the object is not a tree
        if not all(self.store.has(e["sha256"]) for e in entries):
            return "input_missing"
        return None

    def _execute(self, argv: list[str], tree_id: str, lim: sandbox.Limits,
                 token: tuple[str, int, str] | None, read_only: Sequence[str], gpu: str | None,
                 train: bool) -> dict:
        if self.mechanism == "none" and not self.allow_unsandboxed:
            return self._result("refused", "sandbox_unavailable", tree_id)
        reason = self._check_input(tree_id)
        if reason is not None:
            return self._result("refused", reason, tree_id)
        ws = tempfile.mkdtemp(prefix=WORKSPACE_PREFIX, dir=self.workspace_root)
        try:
            cwd = os.path.join(ws, "cwd")
            try:
                self.store.materialize(tree_id, cwd)     # re-hashes every member as it copies
            except ArtifactNotFound:
                return self._result("refused", "input_missing", tree_id)
            except (ArtifactCorrupt, manifest.TreeError):
                return self._result("refused", "hash_mismatch", tree_id)
            try:
                r = sandbox.run(argv, cwd=cwd, limits=lim, mechanism=self.mechanism,
                                allow_unsandboxed=self.allow_unsandboxed, read_only=read_only, gpu=gpu,
                                env={"PYTHONSAFEPATH": "1"} if train else None)
            except sandbox.SandboxUnavailable:
                return self._result("refused", "sandbox_unavailable", tree_id)
            except (ValueError, OSError):                # the program could not be started
                return self._result("failed", "sandbox_error", tree_id)
            ran = {"exit_code": r.returncode, "timed_out": r.timed_out, "truncated": r.truncated,
                   "wall_s": r.wall_s, "mechanism": r.mechanism}
            if token is not None and not self.lease.holds(token):
                return self._result("fenced", "none", tree_id)    # discard: store nothing
            if r.timed_out:
                return self._result("failed", "timeout", tree_id, **ran)
            try:
                _open_up(cwd, dirs=0o700, files=0o400)
                out_tree = self.store.put_tree(cwd)
                entries = manifest.load_tree(self.store, out_tree)
                stdout_hash = self.store.put(r.stdout)
                stderr_hash = self.store.put(r.stderr)
            except (manifest.TreeError, ArtifactCorrupt, ValueError, OSError):
                # e.g. the job left a symlink, FIFO or unstorable name in its workspace
                return self._result("failed", "internal", tree_id, **ran)
            outputs = [{"path": e["path"], "hash": e["sha256"], "size": e["size"]} for e in entries]
            return self._result("ok", "none", tree_id, output_manifest_hash=out_tree, outputs=outputs,
                                stdout_hash=stdout_hash, stderr_hash=stderr_hash, **ran)
        finally:
            _remove_tree(ws)
