"""Run untrusted candidate code with no network, limited resources and a narrow view of disk.

Mechanisms (``detect_mechanism``):

* ``sandbox-exec`` (macOS): a generated Seatbelt profile. Network denied entirely; writes
  denied except cwd, a private temp dir and ``writable``; file contents unreadable under the
  home directory and temp roots except for cwd, ``read_only``, ``writable`` and the Python
  installation; a built-in deny list (``~/.ssh``, ``~/.aws``, ``~/.config``, ``~/.gnupg``,
  ``~/.netrc``, the HERA policy and check directories, plus ``deny_read``) applied last. The
  unified log (``/private/var/db/diagnostics`` and ``uuidtext``) is never readable.
  mach-lookup is denied except a short list (``_MACH_ALLOW``), so no system service such as
  securityd can read for the child what it may not read itself.
  A process that left the process group (``setsid``) is still found after the run by the
  profile it carries, and killed.
* ``bwrap`` (Linux, bubblewrap): all namespaces unshared (so no network), an allow-list
  filesystem (system directories and the Python prefix read-only, cwd writable, tmpfs for
  /tmp and the home directory). Anything not bound does not exist inside.
* ``none``: **provides NO isolation of network or filesystem.** The child can open sockets
  and read or write anything the user can. Only the environment scrub, resource limits,
  timeout and output caps apply. It must be requested with ``allow_unsandboxed=True``.

Known limits are listed in docs/SANDBOX.md. This module deliberately imports no network
library; the network is cut off by the mechanism, not by this code.
"""
from __future__ import annotations

import contextlib
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Mapping, Sequence

try:                                     # not available on native Windows (use WSL2)
    import resource
except ImportError:                      # pragma: no cover
    resource = None                      # type: ignore[assignment]

from . import paths

_SAFE_PATH = ("/usr/local/bin", "/usr/bin", "/bin")
_MECHANISMS = ("sandbox-exec", "bwrap", "none")
_SANDBOX_EXEC = "/usr/bin/sandbox-exec"


class SandboxUnavailable(RuntimeError):
    """No sandbox mechanism is available (or the requested one is)."""


@dataclass(frozen=True)
class Limits:
    """wall_s: wall-clock seconds. cpu_s: CPU seconds per process. memory_mb: address space,
    enforced on Linux only (macOS does not enforce RLIMIT_AS reliably, so it is skipped
    there). max_procs: processes the child may start *in addition to* those the user already
    runs (RLIMIT_NPROC counts every process of the user). max_output_bytes: cap per stream.
    max_file_mb: largest file the child may write."""
    wall_s: float = 300
    cpu_s: int = 300
    memory_mb: int | None = 2048
    max_procs: int | None = 256
    max_output_bytes: int = 2_000_000
    max_file_mb: int | None = 512


@dataclass(frozen=True)
class RunResult:
    returncode: int | None
    stdout: bytes
    stderr: bytes
    timed_out: bool
    truncated: bool
    wall_s: float
    mechanism: str


@lru_cache(maxsize=1)
def detect_mechanism() -> str:
    if sys.platform == "darwin":
        return "sandbox-exec" if os.access(_SANDBOX_EXEC, os.X_OK) else "none"
    if sys.platform.startswith("linux"):
        exe = shutil.which("bwrap")
        if exe:
            try:
                r = subprocess.run([exe, "--unshare-all", "--ro-bind", "/", "/", "true"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   timeout=15)
                if r.returncode == 0:
                    return "bwrap"
            except (OSError, subprocess.SubprocessError):
                pass
    return "none"


# ---- environment -----------------------------------------------------------------------
def _scrubbed_env(tmp: str, extra: Mapping[str, str] | None) -> dict[str, str]:
    py_dir = os.path.dirname(sys.executable)
    env = {
        "PATH": os.pathsep.join(dict.fromkeys([py_dir, *_SAFE_PATH])),
        "HOME": tmp,
        "TMPDIR": tmp,
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONHASHSEED": "0",
    }
    for k, v in (extra or {}).items():
        if not k or "=" in k or "\0" in k or "\0" in str(v):
            raise ValueError(f"invalid environment entry: {k!r}")
        env[k] = str(v)
    return env


# ---- path sets -------------------------------------------------------------------------
def _real(p) -> str:
    return os.path.realpath(os.fspath(p))


def _python_prefixes() -> list[str]:
    cands = [sys.prefix, sys.base_prefix, sys.exec_prefix, sys.base_exec_prefix]
    exe = _real(sys.executable)
    cands += [os.path.dirname(exe), os.path.dirname(os.path.dirname(exe))]
    return [c for c in dict.fromkeys(_real(c) for c in cands) if os.path.isdir(c)
            and c not in ("/", "")]


def _home() -> str | None:
    try:
        return _real(Path.home())
    except (RuntimeError, KeyError):
        return None


def _default_deny(extra: Sequence) -> list[str]:
    out: list[str] = []
    home = _home()
    if home:
        for rel in (".ssh", ".aws", ".config", ".gnupg", ".netrc", ".hera/policy", ".hera/checks"):
            out.append(os.path.join(home, rel))
    out += [_real(paths.policy_dir()), _real(paths.checks_dir())]
    out += [_real(p) for p in extra]
    return list(dict.fromkeys(out))


def _is_under(p: str, root: str) -> bool:
    return p == root or p.startswith(root.rstrip(os.sep) + os.sep)


def _drop_allowed(deny: Sequence[str], allowed: Sequence[str]) -> list[str]:
    """An explicitly passed path (read_only/writable/cwd) lifts the built-in deny for itself."""
    return [d for d in deny if d not in allowed]


# ---- macOS: Seatbelt profile ------------------------------------------------------------
def _sb(p: str) -> str:
    if any(ord(c) < 32 for c in p):
        raise ValueError("control characters in path")
    return '"' + p.replace("\\", "\\\\").replace('"', '\\"') + '"'


# mach services a sandboxed child may look up. Everything else is denied (SANDBOX-1).
# Never add a name from _MACH_NEVER.
_MACH_ALLOW: tuple[str, ...] = (
    "com.apple.logd",
    "com.apple.system.logger",
    "com.apple.system.opendirectoryd.libinfo",
)
_MACH_NEVER: tuple[str, ...] = (
    "com.apple.SecurityServer", "com.apple.securityd", "com.apple.secd", "com.apple.security.agent",
    "com.apple.security.authhost", "com.apple.trustd", "com.apple.trustd.agent", "com.apple.ocspd",
    "com.apple.pasteboard.1", "com.apple.tccd", "com.apple.tccd.system", "com.apple.cfprefsd.daemon",
    "com.apple.cfprefsd.agent",
)
# The unified log: every app's log messages (diagnostics) and the format strings that decode them
# (uuidtext). An admin-group user may read both, and no child needs them: a process logs through
# logd over mach and never reads these files (SANDBOX-5).
_UNIFIED_LOG: tuple[str, ...] = ("/private/var/db/diagnostics", "/private/var/db/uuidtext")


def _mach_rules(extra: Sequence[str] = ()) -> list[str]:
    """Deny every mach-lookup, then allow the short list. Order matters: the last matching rule wins."""
    names = [*_MACH_ALLOW, *extra]
    bad = [n for n in names if n in _MACH_NEVER or any(ord(c) < 33 or c in '"\\' for c in n)]
    if bad:
        raise ValueError(f"mach service not allowed in a sandbox profile: {bad[0]}")
    return ["(deny mach-lookup)",
            "(allow mach-lookup " + " ".join(f'(global-name "{n}")' for n in names) + ")"]


def _sbpl_profile(*, cwd: str, tmp: str, read_only: Sequence[str], writable: Sequence[str],
                  deny_read: Sequence[str], marks: tuple[str, str] | None = None,
                  mach_extra: Sequence[str] = ()) -> str:
    """Rules are evaluated in order and the LAST matching rule wins, so: broad denies first,
    then the allowed exceptions, then the explicit deny list again at the end.

    ``marks`` = (ok, no): two empty files outside every writable path. The profile lets this run
    read ``ok`` and never ``no``; no other process has that pair, so after the run every process
    still carrying this profile can be found (``_kill_escaped``) even if it left the group."""
    home = _home()
    deny_roots = [r for r in dict.fromkeys(
        [*(h for h in (home, _real(paths.hera_home())) if h), "/Users", "/private/tmp", "/private/var/folders",
         "/private/var/tmp", "/Volumes"]) if r]
    tools = _python_prefixes()
    readable = [cwd, tmp, *read_only, *writable, *tools]
    write_ok = [cwd, tmp, *writable]
    lines = [
        "(version 1)",
        "(allow default)",
        "(deny network*)",
        # (allow default) leaves IPC that outlives a run or crosses runs: a POSIX shared-memory
        # segment, a mach service name, a user preference (cfprefsd writes it to disk for us) or
        # the pasteboard would carry what one run may read (hidden checks) to a later run that
        # may not. POSIX semaphores stay allowed: multiprocessing needs them.
        # mach-lookup is denied by default too: a service such as securityd reads what the file
        # rules deny (the login keychain) on the caller's behalf. Only _MACH_ALLOW stays reachable.
        "(deny ipc-posix-shm*)",
        "(deny mach-register)",
        "(deny user-preference-write)",
        *_mach_rules(mach_extra),
        "(deny file-write*)",
        "(allow file-write* " + " ".join(f"(subpath {_sb(p)})" for p in write_ok) + ")",
        '(allow file-write* (literal "/dev/null") (literal "/dev/zero") '
        '(literal "/dev/dtracehelper") (literal "/dev/stdout") (literal "/dev/stderr") '
        '(regex #"^/dev/fd/[0-9]+$"))',
        "(deny file-read-data " + " ".join(f"(subpath {_sb(r)})" for r in deny_roots) + ")",
        # Seatbelt looks up rules for the specific operation first and falls back to the
        # wildcard only when none match, so the exceptions to a file-read-data deny must be
        # file-read-data allows; a file-read* allow alone is never consulted.
        "(allow file-read-data " + " ".join(f"(subpath {_sb(p)})" for p in readable) + ")",
        "(allow file-read* " + " ".join(f"(subpath {_sb(p)})" for p in readable) + ")",
    ]
    # getcwd() and path resolution read the directories ABOVE an allowed path. Allow each
    # ancestor as a literal (the directory itself, not its contents): names of siblings become
    # listable, their contents stay unreadable.
    ancestors = _ancestors(readable)
    if ancestors:
        lines.append("(allow file-read-data " + " ".join(f"(literal {_sb(a)})" for a in ancestors)
                     + ")")
    # after every read allow, so no read_only or writable path can lift it
    lines.append("(deny file-read-data " + " ".join(f"(subpath {_sb(p)})" for p in _UNIFIED_LOG) + ")")
    final_deny = _drop_allowed(_default_deny(deny_read), [*read_only, *writable, cwd, tmp])
    if final_deny:
        lines.append("(deny file-read-data " + " ".join(f"(subpath {_sb(p)})" for p in final_deny)
                     + ")")
    if marks is not None:
        ok, no = marks
        lines.append(f"(allow file-read-data (literal {_sb(ok)}))")
        lines.append(f"(deny file-read-data (literal {_sb(no)}))")
    return "\n".join(lines) + "\n"


def _ancestors(paths: Sequence[str]) -> list[str]:
    out: dict[str, None] = {}
    for p in paths:
        parent = os.path.dirname(p.rstrip("/"))
        while parent and parent != "/":
            out.setdefault(parent)
            parent = os.path.dirname(parent)
    return [a for a in out if a not in paths]


# ---- Linux: bubblewrap ------------------------------------------------------------------
# Opt-in GPU access (DACP ticket T14a): one mode, set only by hera.dacp callers from their own config.
GPU_MODES = (None, "wsl-cuda")


def _bwrap_command(*, cwd: str, tmp: str, read_only: Sequence[str], writable: Sequence[str],
                   deny_read: Sequence[str], argv: Sequence[str], gpu: str | None = None) -> list[str]:
    if gpu not in (None, "wsl-cuda"):
        raise ValueError("unknown gpu mode")
    cmd = ["bwrap", "--unshare-all", "--die-with-parent", "--new-session"]
    system = [d for d in ("/usr", "/bin", "/sbin", "/lib", "/lib32", "/lib64", "/libx32")
              if os.path.exists(d)]
    for d in system:
        cmd += ["--ro-bind", d, d]
    if gpu == "wsl-cuda":
        cmd += ["--ro-bind-try", "/usr/lib/wsl", "/usr/lib/wsl"]
    for f in ("alternatives", "ld.so.cache", "ld.so.conf", "ld.so.conf.d", "localtime",
              "passwd", "group"):
        p = os.path.join("/etc", f)
        if os.path.exists(p):
            cmd += ["--ro-bind", p, p]
    cmd += ["--proc", "/proc", "--dev", "/dev"]
    if gpu == "wsl-cuda":
        cmd += ["--dev-bind-try", "/dev/dxg", "/dev/dxg"]
    cmd += ["--tmpfs", "/tmp"]
    home = _home()
    if home and home not in ("/", "/tmp"):
        cmd += ["--tmpfs", home]
    for pfx in _python_prefixes():
        if not any(_is_under(pfx, s) for s in system):
            cmd += ["--ro-bind", pfx, pfx]
    for p in read_only:
        cmd += ["--ro-bind", p, p]
    cmd += ["--bind", tmp, tmp, "--bind", cwd, cwd]
    for p in writable:
        cmd += ["--bind", p, p]
    for d in _drop_allowed(_default_deny(deny_read), [*read_only, *writable, cwd, tmp]):
        if os.path.isdir(d):
            cmd += ["--tmpfs", d]
        elif os.path.exists(d):
            cmd += ["--ro-bind", os.devnull, d]
    cmd += ["--chdir", cwd, "--", *argv]
    return cmd


# ---- limits -----------------------------------------------------------------------------
def _count_user_procs() -> int | None:
    uid = os.getuid()
    try:
        if os.path.isdir("/proc/self"):
            n = 0
            with os.scandir("/proc") as it:
                for e in it:
                    if e.name.isdigit():
                        try:
                            if e.stat().st_uid == uid:
                                n += 1
                        except OSError:
                            pass
            return n
        r = subprocess.run(["/bin/ps", "-U", str(uid), "-o", "pid="], capture_output=True,
                           timeout=10, text=True)
        return len(r.stdout.split()) if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


_RLIM_MAX = 2 ** 63 - 1


def _check_rlimits(limits: Limits) -> None:
    """In the parent, before fork: a limit setrlimit cannot take is a caller mistake (ValueError)."""
    if int(limits.cpu_s) + 1 > _RLIM_MAX or int(limits.cpu_s) < 0:
        raise ValueError("limit cpu_s is out of range")
    for name, value in (("max_file_mb", limits.max_file_mb), ("memory_mb", limits.memory_mb)):
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, int) or value < 0 \
                or value * 1024 * 1024 > _RLIM_MAX:
            raise ValueError(f"limit {name} is out of range")


def _make_preexec(limits: Limits):
    nproc = None
    if limits.max_procs is not None:
        existing = _count_user_procs()
        if existing is not None:
            nproc = existing + limits.max_procs
    linux = sys.platform.startswith("linux")

    def setl(res: int, soft: int, hard: int | None = None, strict: bool = True) -> None:
        try:
            _s, cur_hard = resource.getrlimit(res)
            hard = soft if hard is None else hard
            if cur_hard != resource.RLIM_INFINITY:
                soft, hard = min(soft, cur_hard), min(hard, cur_hard)
            resource.setrlimit(res, (soft, hard))
        except (ValueError, OSError):
            if strict:
                raise

    def apply() -> None:               # runs in the child between fork and exec
        setl(resource.RLIMIT_CORE, 0)
        setl(resource.RLIMIT_CPU, int(limits.cpu_s), int(limits.cpu_s) + 1)
        if limits.max_file_mb is not None:
            setl(resource.RLIMIT_FSIZE, limits.max_file_mb * 1024 * 1024)
        if nproc is not None:
            setl(resource.RLIMIT_NPROC, nproc, strict=False)
        # RLIMIT_AS is Linux-only: macOS accepts the call but does not enforce it, and large
        # virtual reservations by system libraries make it fail spuriously.
        if linux and limits.memory_mb is not None:
            setl(resource.RLIMIT_AS, limits.memory_mb * 1024 * 1024, strict=False)
    return apply


def _remove_private(root: str) -> None:
    """Delete a run's private temp dir even if the child took the permissions off a directory in it.
    The approach of worker/runtime._open_up (not imported: that module imports this one): add
    owner rwx to real directories only, checked with lstat so never via a symlink, the root first
    and then each directory before os.walk enters it."""
    def open_dir(p: str) -> None:
        try:
            st = os.lstat(p)
            if stat.S_ISDIR(st.st_mode):
                os.chmod(p, stat.S_IMODE(st.st_mode) | 0o700)
        except OSError:
            pass
    open_dir(root)
    for dirpath, dirnames, _files in os.walk(root):       # top-down: opened before it is entered
        for d in dirnames:
            open_dir(os.path.join(dirpath, d))
    shutil.rmtree(root, ignore_errors=True)


# ---- running ----------------------------------------------------------------------------
def _drain(stream, cap: int, buf: bytearray, flag: list) -> None:
    try:
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            room = cap - len(buf)
            if room > 0:
                buf += chunk[:room]
            if len(chunk) > room:
                flag[0] = True         # keep draining (and discarding) so the child never blocks
    except (OSError, ValueError):
        pass


def _feed(stream, data: bytes) -> None:
    try:
        stream.write(data)
    except (OSError, ValueError):
        pass                           # the child closed its stdin or died: not an error here
    finally:
        try:
            stream.close()
        except (OSError, ValueError):
            pass


def _kill_group(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def _make_marks() -> tuple[str, tuple[str, str]]:
    """A fresh directory (under the temp roots, so not readable or writable by candidate code)
    holding the two empty marker files of ``_sbpl_profile``."""
    d = _real(tempfile.mkdtemp(prefix="hera-sbx-mark-"))
    ok, no = os.path.join(d, "ok"), os.path.join(d, "no")
    for f in (ok, no):
        with open(f, "wb"):
            pass
    return d, (ok, no)


_SANDBOX_FILTER_NONE, _SANDBOX_FILTER_PATH, _SANDBOX_CHECK_NO_REPORT = 0, 1, 0x40000000


@lru_cache(maxsize=1)
def _darwin_libsystem():
    """libSystem with ``proc_listallpids`` and ``sandbox_check`` typed, or None."""
    if sys.platform != "darwin":
        return None
    try:
        import ctypes
        lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        lib.proc_listallpids.restype = ctypes.c_int
        lib.proc_listallpids.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.sandbox_check.restype = ctypes.c_int
        # variadic: only the fixed arguments are typed (Apple arm64 passes the rest on the stack)
        lib.sandbox_check.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
        return lib
    except (OSError, AttributeError):
        return None


def _carries_profile(lib, pid: int, ok: bytes, no: bytes) -> bool:
    """True only for a sandboxed process that may read ``ok`` and may not read ``no``."""
    import ctypes
    flags = _SANDBOX_FILTER_PATH | _SANDBOX_CHECK_NO_REPORT
    return (lib.sandbox_check(pid, None, _SANDBOX_FILTER_NONE) == 1
            and lib.sandbox_check(pid, b"file-read-data", flags, ctypes.c_char_p(ok)) == 0
            and lib.sandbox_check(pid, b"file-read-data", flags, ctypes.c_char_p(no)) == 1)


def _scan_profile(lib, ok: bytes, no: bytes, skip) -> tuple[list[int], list[int]] | None:
    """(pids carrying this run's profile, other pids), not looking at the pids in ``skip``;
    None when the process list cannot be read."""
    import ctypes
    n = lib.proc_listallpids(None, 0)
    if n <= 0:
        return None
    buf = (ctypes.c_int * (n + 256))()
    n = lib.proc_listallpids(buf, ctypes.sizeof(buf))
    if n <= 0:
        return None
    ours, theirs = [], []
    for pid in buf[:n]:
        if pid > 1 and pid not in skip:
            (ours if _carries_profile(lib, pid, ok, no) else theirs).append(pid)
    return ours, theirs


def _kill_escaped(marks: tuple[str, str], deadline_s: float = 10.0) -> int:
    """macOS: SIGKILL every process still running under this run's profile (one that left the
    process group with setsid, which ``_kill_group`` cannot reach). Returns how many were killed.
    Best effort: without the system calls it does nothing, as before.

    Listing and killing are not atomic, so a process that keeps forking and exiting would get a
    new pid between the two. Each one found is first stopped (SIGSTOP: a stopped process cannot
    fork), and the list is read again until a pass over every pid finds no running one; only then
    are they all killed. In between, pids already found to be someone else's are not checked
    again (a pass over every pid can take longer than one fork); the pass that ends the loop
    checks them all, so a reused pid is still found."""
    lib = _darwin_libsystem()
    if lib is None:
        return 0
    ok, no = (os.fsencode(m) for m in marks)
    me = os.getpid()
    stopped: set[int] = set()
    others: set[int] = set()
    end = time.monotonic() + deadline_s
    full = True                         # the first pass checks every pid
    try:
        while time.monotonic() < end:
            scan = _scan_profile(lib, ok, no, ({me} | stopped) if full else ({me} | stopped | others))
            if scan is None:
                break
            ours, theirs = scan
            others.update(theirs)
            for pid in ours:
                try:
                    os.kill(pid, signal.SIGSTOP)
                except (ProcessLookupError, PermissionError):
                    continue            # gone, but a child it forked may still run: look again
                # the pid may have exited and been reused between the scan and the stop: check it
                # again now that it cannot exec or exit on its own, and let a stranger go on
                if _carries_profile(lib, pid, ok, no):
                    stopped.add(pid)
                else:
                    try:
                        os.kill(pid, signal.SIGCONT)
                    except (ProcessLookupError, PermissionError):
                        pass
            if ours:
                full = False
                continue
            if full:
                break
            time.sleep(0.01)            # let a stop already sent take effect, then check every pid
            full = True
    finally:                            # never leave a stopped process behind, even on an error
        killed = 0
        for pid in stopped:             # stopped and re-checked: ours, and the pid not reused
            try:
                os.kill(pid, signal.SIGKILL)
                killed += 1
            except (ProcessLookupError, PermissionError):
                pass
    return killed


_JOB_HOOKS: list = []


@contextlib.contextmanager
def before_each_job(hook):
    """Call ``hook()`` before every sandbox job started while the block runs (the local model host
    uses it to leave memory free: see docs/MODELHOST.md). A hook that raises is ignored: it can
    never stop or fail a job."""
    _JOB_HOOKS.append(hook)
    try:
        yield
    finally:
        try:
            _JOB_HOOKS.remove(hook)
        except ValueError:
            pass


def _run_job_hooks() -> None:
    for hook in list(_JOB_HOOKS):
        try:
            hook()
        except Exception:
            pass


def run(argv: Sequence[str], *, cwd, limits: Limits = Limits(), read_only: Sequence = (),
        writable: Sequence = (), env: Mapping[str, str] | None = None,
        mechanism: str | None = None, allow_unsandboxed: bool = False,
        deny_read: Sequence = (), stdin_data: bytes | None = None, gpu: str | None = None) -> RunResult:
    """Run ``argv`` in ``cwd`` under the chosen mechanism.

    ``cwd`` is the only writable project location (plus a private temp dir exported as
    TMPDIR and HOME, and any ``writable`` paths). ``read_only`` paths are readable.
    ``deny_read`` paths are added to the built-in deny list (sandbox-exec and bwrap only).

    mechanism "none" provides NO isolation of network or filesystem; it still scrubs the
    environment and applies rlimits, the wall-clock timeout and output caps. It raises
    SandboxUnavailable unless ``allow_unsandboxed=True``.

    ``stdin_data`` (bytes) is written to the child's standard input, which is then closed;
    by default the child's stdin is /dev/null.

    ``gpu`` is None or "wsl-cuda" (bwrap only; ignored with mechanism "none"): two extra binds and
    LD_LIBRARY_PATH, see docs/SANDBOX.md.
    """
    if mechanism is None:
        mechanism = detect_mechanism()
    if mechanism not in _MECHANISMS:
        raise ValueError(f"unknown mechanism: {mechanism}")
    if mechanism == "none" and not allow_unsandboxed:
        raise SandboxUnavailable("no sandbox mechanism available; pass allow_unsandboxed=True "
                                 "to run with no network or filesystem isolation")
    if mechanism == "sandbox-exec" and not (sys.platform == "darwin" and os.access(_SANDBOX_EXEC, os.X_OK)):
        raise SandboxUnavailable("sandbox-exec is not available on this system")
    if mechanism == "bwrap" and not shutil.which("bwrap"):
        raise SandboxUnavailable("bwrap is not available on this system")
    if resource is None:
        raise SandboxUnavailable("resource limits are not available on this platform")
    if gpu not in GPU_MODES:
        raise ValueError("unknown gpu mode")
    if gpu == "wsl-cuda" and mechanism == "sandbox-exec":
        raise ValueError("gpu mode wsl-cuda needs bwrap")
    argv = [str(a) for a in argv]
    if not argv or argv[0].startswith("-"):
        raise ValueError("argv must start with a program name")
    cwd_p = _real(cwd)
    if not os.path.isdir(cwd_p):
        raise ValueError("cwd is not a directory")
    ro = [_real(p) for p in read_only]
    wr = [_real(p) for p in writable]
    for p in (*ro, *wr):
        if not os.path.exists(p):
            raise ValueError(f"path does not exist: {p}")

    _run_job_hooks()
    tmp = _real(tempfile.mkdtemp(prefix="hera-sbx-"))
    mark_dir, marks = None, None
    try:
        child_env = _scrubbed_env(tmp, env)
        deny = [_real(p) for p in deny_read]
        if mechanism == "sandbox-exec":
            # Apple's xcrun shims (git, make, cc, python3) cache in the per-user Darwin temp
            # dir, which the sandbox denies, so each prints "couldn't create cache file".
            # Point the cache at the private tmp instead; no profile rule changes.
            child_env.setdefault("xcrun_db", os.path.join(tmp, "xcrun_db"))
            mark_dir, marks = _make_marks()
            prof = _sbpl_profile(cwd=cwd_p, tmp=tmp, read_only=ro, writable=wr, deny_read=deny,
                                 marks=marks)
            cmd = [_SANDBOX_EXEC, "-p", prof, *argv]
        elif mechanism == "bwrap":
            if gpu == "wsl-cuda":
                child_env.setdefault("LD_LIBRARY_PATH", "/usr/lib/wsl/lib")
            cmd = _bwrap_command(cwd=cwd_p, tmp=tmp, read_only=ro, writable=wr, deny_read=deny,
                                 argv=argv, gpu=gpu)
            cmd[0] = shutil.which("bwrap") or "bwrap"
        else:
            cmd = argv
        _check_rlimits(limits)
        preexec = _make_preexec(limits)
        t0 = time.monotonic()
        proc = subprocess.Popen(cmd, cwd=cwd_p, env=child_env, stdin=(subprocess.DEVNULL if stdin_data is None else subprocess.PIPE),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                start_new_session=True, preexec_fn=preexec)
        out, err = bytearray(), bytearray()
        trunc = [False]
        threads = [threading.Thread(target=_drain, args=(proc.stdout, limits.max_output_bytes, out, trunc), daemon=True),
                   threading.Thread(target=_drain, args=(proc.stderr, limits.max_output_bytes, err, trunc), daemon=True)]
        if stdin_data is not None:
            threads.append(threading.Thread(target=_feed, args=(proc.stdin, bytes(stdin_data)), daemon=True))
        for t in threads:
            t.start()
        timed_out = False
        try:
            proc.wait(timeout=limits.wall_s)
        except subprocess.TimeoutExpired:
            timed_out = True
        _kill_group(proc.pid)          # also reaps stragglers left behind by a normal exit
        proc.wait()
        if marks is not None:          # and those that left the group (setsid): found by profile
            _kill_escaped(marks)
        # A straggler that escaped the process group (setsid) can hold the pipes open; wait for
        # the readers for a bounded time only. Closing a stream a reader is still blocked on would
        # itself block until the straggler exits, so those are left to the (daemon) reader thread.
        deadline = time.monotonic() + 5
        for t in threads:
            t.join(timeout=max(0.0, deadline - time.monotonic()))
        for s, t in ((proc.stdout, threads[0]), (proc.stderr, threads[1])):
            if t.is_alive():
                continue
            try:
                s.close()
            except OSError:
                pass
        return RunResult(None if timed_out else proc.returncode, bytes(out), bytes(err),
                         timed_out, trunc[0], time.monotonic() - t0, mechanism)
    finally:
        _remove_private(tmp)
        if mark_dir is not None:
            shutil.rmtree(mark_dir, ignore_errors=True)
