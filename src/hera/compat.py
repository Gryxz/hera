"""Operating-system differences for code outside ``sandbox.py`` and ``modelhost.py``.

Everything here is small and has one job: let the rest of HERA ask "what machine is this?" and take
the few OS-specific actions it needs (an advisory file lock) without importing a POSIX-only module at
the top of a file. The sandbox mechanisms stay in ``sandbox.py``; the local model host is handled
separately. Nothing here opens a network connection, and nothing is assumed: the case-sensitivity of a
file system is probed, not guessed from the OS name.

Selection is by ``sys.platform`` read at call time (not cached), so tests can simulate another OS.
Nothing in this module has run on real Windows or WSL2; see docs/COMPATIBILITY.md.
"""
from __future__ import annotations

import importlib
import os
import platform
import re
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

WSL2_MESSAGE = ("native Windows has no sandbox mechanism, so HERA will not run candidate code here; "
                "run HERA inside WSL2 (see docs/COMPATIBILITY.md)")


# ---- which OS --------------------------------------------------------------------------
def is_native_windows() -> bool:
    return sys.platform == "win32"


def os_family() -> str:
    """``macos``, ``linux``, ``windows``, or ``other`` (FreeBSD, Cygwin, ...)."""
    p = sys.platform
    if p == "darwin":
        return "macos"
    if p.startswith("linux"):
        return "linux"
    if p == "win32":
        return "windows"
    return "other"


def _read_text(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read(4096)
    except OSError:
        return None


def is_wsl2() -> bool:
    """True inside WSL2. WSL2 kernels report ``...-microsoft-standard-WSL2`` (lower-case
    ``microsoft``); WSL1 reports ``...-Microsoft``, which is not matched: WSL1 cannot run bwrap."""
    if os_family() != "linux":
        return False
    rel = _read_text("/proc/sys/kernel/osrelease") or ""
    return "microsoft" in rel or "WSL2" in rel


def is_apple_silicon() -> bool:
    """macOS on an ARM CPU. A Python running under Rosetta reports x86_64 and is not detected."""
    return os_family() == "macos" and platform.machine().lower() in ("arm64", "aarch64")


def is_windows_mount(path: str | os.PathLike, wsl2: bool | None = None) -> bool:
    """Under ``/mnt/<drive letter>`` inside WSL2: slow, no real POSIX permissions, case-insensitive.
    The default automount root is assumed (a custom ``automount.root`` is not detected)."""
    if not (is_wsl2() if wsl2 is None else wsl2):
        return False
    return re.match(r"/mnt/[a-z](/|$)", os.path.realpath(os.fspath(path))) is not None


def probe_case_sensitive(directory: str | os.PathLike) -> bool | None:
    """Whether the file system holding ``directory`` is case-sensitive, by creating a temporary file
    and looking it up with its case swapped. The nearest existing parent is probed if the directory
    does not exist yet. None if no file could be created there (read-only, no permission)."""
    d = os.path.realpath(os.fspath(directory))      # resolve `link/..` as the OS does, not as text
    while not os.path.isdir(d):
        parent = os.path.dirname(d)
        if parent == d:
            return None
        d = parent
    try:
        fd, name = tempfile.mkstemp(prefix="HeRa-Case-", suffix=".probe", dir=d)
    except OSError:
        return None
    try:
        os.close(fd)
        alt = os.path.join(d, os.path.basename(name).swapcase())   # the prefix has both cases: alt != name
        return not os.path.exists(alt)
    finally:
        try:
            os.unlink(name)
        except OSError:
            pass


@dataclass(frozen=True)
class PlatformInfo:
    os_family: str                     # macos | linux | windows | other
    machine: str                       # platform.machine(), e.g. arm64, x86_64, AMD64
    is_wsl2: bool
    is_apple_silicon: bool
    python: tuple[int, int, int]
    case_sensitive_fs: bool | None     # of ``directory``; None when no directory was given or the probe failed
    is_windows_mount: bool             # ``directory`` is under /mnt/<letter> in WSL2

    @property
    def matrix_row(self) -> str | None:
        """The row of docs/COMPATIBILITY.md this machine belongs to, or None (not in the matrix)."""
        m = self.machine.lower()
        if self.os_family == "macos":
            return "macOS Apple Silicon" if self.is_apple_silicon else "macOS Intel"
        if self.os_family == "windows":
            return "native Windows"
        if self.os_family == "linux":
            if self.is_wsl2:
                return "WSL2"
            if m in ("x86_64", "amd64"):
                return "Linux x86_64"
            if m in ("aarch64", "arm64"):
                return "Linux arm64"
        return None


def platform_info(directory: str | os.PathLike | None = None) -> PlatformInfo:
    wsl2 = is_wsl2()
    v = sys.version_info
    return PlatformInfo(
        os_family=os_family(), machine=platform.machine(), is_wsl2=wsl2,
        is_apple_silicon=is_apple_silicon(), python=(v.major, v.minor, v.micro),
        case_sensitive_fs=None if directory is None else probe_case_sensitive(directory),
        is_windows_mount=False if directory is None else is_windows_mount(directory, wsl2))


# ---- sandboxed operations on native Windows ----------------------------------------------
def require_sandbox_platform() -> None:
    """Raise ``SandboxUnavailable`` (with the WSL2 advice) on native Windows, whatever flags the caller
    passed: there is no mechanism there, so nothing may run candidate code, sandboxed or not."""
    if is_native_windows():
        from .sandbox import SandboxUnavailable
        raise SandboxUnavailable(WSL2_MESSAGE)


# ---- exclusive advisory file lock ----------------------------------------------------------
class LockBusy(OSError):
    """The lock is held by another process (or could not be taken)."""


def _module(name: str):
    try:
        return importlib.import_module(name)
    except ImportError:
        return None


def lock_backend() -> str | None:
    """``flock`` (POSIX, ``fcntl``), ``msvcrt`` (native Windows), or None when neither module exists
    (callers then run without a lock, as before)."""
    if is_native_windows():
        return "msvcrt" if _module("msvcrt") else None
    return "flock" if _module("fcntl") else None


class FileLock:
    """An exclusive lock held on an open descriptor. ``close()`` (or leaving the ``with`` block)
    releases it; so does the process dying, because the operating system drops it."""

    def __init__(self, fd: int, backend: str):
        self._fd: int | None = fd
        self._backend = backend

    def close(self) -> None:
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            if self._backend == "msvcrt":                 # closing would release it too; be explicit
                try:
                    msvcrt = _module("msvcrt")
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
        finally:
            os.close(fd)                                  # closing the descriptor releases a flock

    def __enter__(self) -> "FileLock":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def try_lock_exclusive(path: str | os.PathLike, mode: int = 0o600) -> FileLock:
    """Create ``path`` if needed and take an exclusive, non-blocking, advisory lock on it.
    Raises ``LockBusy`` if another process holds it. ``RuntimeError`` if there is no backend
    (check ``lock_backend()`` first)."""
    backend = lock_backend()
    if backend is None:
        raise RuntimeError("no file-lock support on this platform")
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), mode)
    try:
        if backend == "flock":
            fcntl = _module("fcntl")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:
            msvcrt = _module("msvcrt")
            os.lseek(fd, 0, os.SEEK_SET)                  # lock the first byte; works on an empty file
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    except OSError:
        os.close(fd)
        raise LockBusy("the lock is held by another process") from None
    except BaseException:
        os.close(fd)
        raise
    return FileLock(fd, backend)
