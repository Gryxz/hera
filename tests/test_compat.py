"""The port layer (hera.compat): the file lock on this OS and on a faked Windows, platform detection from
fixtures, the case-sensitivity probe, hash stability across line endings. Nothing here runs on real Windows,
WSL2 or macOS unless the machine running it is one; the Windows paths use a fake ``msvcrt``."""
import dataclasses
import os
import subprocess
import sys
import textwrap
import time
import types

import pytest

from hera import compat
from hera.agent.orchestrator import TaskBusy, _task_lock
from hera.oracle import summary as sm
from hera.oracle.checkstore import freeze
from hera.store import db
from toyrepo import CHECK_FILES, CHECKS, REQUIREMENTS

pytestmark = pytest.mark.portable


# ---- the lock on this OS ------------------------------------------------------------------------------
def test_lock_is_exclusive_and_released_on_close(tmp_path):
    p = tmp_path / "a.lock"
    first = compat.try_lock_exclusive(p)
    with pytest.raises(compat.LockBusy):
        compat.try_lock_exclusive(p)                 # a second, non-blocking try fails at once
    first.close()
    first.close()                                    # closing twice is harmless
    again = compat.try_lock_exclusive(p)             # released by the close
    again.close()


def test_lock_context_manager_releases_on_exit(tmp_path):
    p = tmp_path / "b.lock"
    with compat.try_lock_exclusive(p):
        with pytest.raises(compat.LockBusy):
            compat.try_lock_exclusive(p)
    compat.try_lock_exclusive(p).close()


def test_lock_is_released_when_the_holder_dies(tmp_path):
    p = tmp_path / "c.lock"
    code = textwrap.dedent(f"""
        import sys, time
        from hera import compat
        l = compat.try_lock_exclusive({str(p)!r})
        print("held", flush=True)
        time.sleep(60)
    """)
    proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE)
    try:
        assert proc.stdout.readline().strip() == b"held"
        with pytest.raises(compat.LockBusy):         # another process holds it
            compat.try_lock_exclusive(p)
    finally:
        proc.kill()
        proc.wait()
    deadline = time.time() + 10
    while True:
        try:
            compat.try_lock_exclusive(p).close()     # the OS dropped the lock with the process
            break
        except compat.LockBusy:
            assert time.time() < deadline
            time.sleep(0.05)


def test_task_lock_refuses_a_second_runner_and_frees_after(tmp_path):
    c = db.connect(tmp_path / "state.sqlite")
    try:
        with _task_lock(c, "t1"):
            with pytest.raises(TaskBusy):
                with _task_lock(c, "t1"):
                    pass
            with _task_lock(c, "t2"):                # another task is not blocked
                pass
        with _task_lock(c, "t1"):                    # freed on exit
            pass
        assert len(list((tmp_path / "locks").iterdir())) == 2
    finally:
        c.close()


def test_task_lock_does_nothing_for_an_in_memory_store(conn):
    with _task_lock(conn, "t"):
        with _task_lock(conn, "t"):
            pass


def test_task_lock_runs_unlocked_where_no_lock_module_exists(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "fcntl", None)  # an import of it now fails
    monkeypatch.setitem(sys.modules, "msvcrt", None)
    assert compat.lock_backend() is None
    c = db.connect(tmp_path / "state.sqlite")
    try:
        with _task_lock(c, "t"):
            with _task_lock(c, "t"):                 # as before: no guard, no error
                pass
        assert not (tmp_path / "locks").exists()
    finally:
        c.close()


# ---- the lock on a faked native Windows ------------------------------------------------------------------
class FakeMsvcrt(types.ModuleType):
    LK_UNLCK, LK_LOCK, LK_NBLCK = 0, 1, 2

    def __init__(self):
        super().__init__("msvcrt")
        self.calls, self.held = [], set()

    def locking(self, fd, mode, nbytes):
        self.calls.append((mode, nbytes, os.lseek(fd, 0, os.SEEK_CUR)))
        key = os.fstat(fd).st_ino
        if mode == self.LK_NBLCK:
            if key in self.held:
                raise OSError(13, "Permission denied")   # what msvcrt raises for a held region
            self.held.add(key)
        elif mode == self.LK_UNLCK:
            self.held.discard(key)


def test_windows_lock_path_with_a_fake_msvcrt(tmp_path, monkeypatch):
    fake = FakeMsvcrt()
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setitem(sys.modules, "msvcrt", fake)
    monkeypatch.setitem(sys.modules, "fcntl", None)   # a Windows Python has no fcntl
    assert compat.lock_backend() == "msvcrt"
    p = tmp_path / "w.lock"
    first = compat.try_lock_exclusive(p)
    assert fake.calls == [(fake.LK_NBLCK, 1, 0)]       # one byte, from offset 0, non-blocking
    with pytest.raises(compat.LockBusy):
        compat.try_lock_exclusive(p)
    first.close()
    assert fake.calls[-1] == (fake.LK_UNLCK, 1, 0) and not fake.held
    compat.try_lock_exclusive(p).close()


def test_windows_lock_closes_the_descriptor_when_busy(tmp_path, monkeypatch):
    fake = FakeMsvcrt()
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setitem(sys.modules, "msvcrt", fake)
    opened = []
    real_open = os.open
    monkeypatch.setattr(os, "open", lambda *a, **k: opened.append(real_open(*a, **k)) or opened[-1])
    held = compat.try_lock_exclusive(tmp_path / "x.lock")
    with pytest.raises(compat.LockBusy):
        compat.try_lock_exclusive(tmp_path / "x.lock")
    with pytest.raises(OSError):
        os.fstat(opened[-1])                            # the failed attempt left no descriptor open
    held.close()


def test_task_lock_uses_the_windows_backend(tmp_path, monkeypatch):
    fake = FakeMsvcrt()
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setitem(sys.modules, "msvcrt", fake)
    c = db.connect(tmp_path / "state.sqlite")
    try:
        with _task_lock(c, "t"):
            with pytest.raises(TaskBusy):
                with _task_lock(c, "t"):
                    pass
        assert not fake.held
    finally:
        c.close()


# ---- which machine ---------------------------------------------------------------------------------------
def test_platform_info_is_a_frozen_record_of_this_machine(tmp_path):
    info = compat.platform_info(tmp_path)
    assert info.os_family == compat.os_family() and info.python == tuple(sys.version_info[:3])
    assert isinstance(info.case_sensitive_fs, bool) and info.is_windows_mount is False
    with pytest.raises(dataclasses.FrozenInstanceError):
        info.is_wsl2 = True
    bare = compat.platform_info()
    assert bare.case_sensitive_fs is None and bare.is_windows_mount is False


@pytest.mark.parametrize("platform_name, family", [("darwin", "macos"), ("linux", "linux"), ("win32", "windows"),
                                                    ("freebsd14", "other"), ("cygwin", "other")])
def test_os_family(monkeypatch, platform_name, family):
    monkeypatch.setattr(sys, "platform", platform_name)
    assert compat.os_family() == family


@pytest.mark.parametrize("release, expected", [
    ("5.15.153.1-microsoft-standard-WSL2", True),
    ("6.6.36.6-microsoft-standard-WSL2+", True),
    ("4.4.0-19041-Microsoft", False),                    # WSL1: no bwrap, not supported
    ("6.8.0-45-generic", False),
    ("", False)])
def test_wsl2_detection_from_fixtures(monkeypatch, release, expected):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(compat, "_read_text", lambda p: release if p == "/proc/sys/kernel/osrelease" else None)
    assert compat.is_wsl2() is expected


def test_wsl2_is_never_reported_off_linux(monkeypatch):
    monkeypatch.setattr(compat, "_read_text", lambda p: "5.15-microsoft-standard-WSL2")
    for name in ("darwin", "win32"):
        monkeypatch.setattr(sys, "platform", name)
        assert compat.is_wsl2() is False


@pytest.mark.parametrize("path, expected", [
    ("/mnt/c/Users/me/repo", True), ("/mnt/c", True), ("/mnt/d/work", True),
    ("/mnt/cc/x", False), ("/mnt/wsl/x", False), ("/mnt", False), ("/home/me/repo", False), ("/c/mnt/c", False)])
def test_windows_mount_detection(path, expected):
    assert compat.is_windows_mount(path, wsl2=True) is expected


def test_windows_mount_needs_wsl2(monkeypatch):
    assert compat.is_windows_mount("/mnt/c/x", wsl2=False) is False
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(compat, "_read_text", lambda p: "5.15-microsoft-standard-WSL2")
    assert compat.is_windows_mount("/mnt/c/x") is True   # wsl2 detected when not given


def test_platform_info_flags_a_windows_mount(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(compat, "_read_text", lambda p: "5.15-microsoft-standard-WSL2")
    monkeypatch.setattr(compat, "probe_case_sensitive", lambda d: False)
    info = compat.platform_info("/mnt/c/Users/me")
    assert info.is_wsl2 and info.is_windows_mount and info.case_sensitive_fs is False
    assert info.matrix_row == "WSL2"


@pytest.mark.parametrize("platform_name, machine, wsl, row", [
    ("darwin", "arm64", False, "macOS Apple Silicon"), ("darwin", "x86_64", False, "macOS Intel"),
    ("linux", "x86_64", False, "Linux x86_64"), ("linux", "aarch64", False, "Linux arm64"),
    ("linux", "x86_64", True, "WSL2"), ("win32", "AMD64", False, "native Windows"),
    ("linux", "riscv64", False, None), ("freebsd14", "amd64", False, None)])
def test_matrix_row(monkeypatch, platform_name, machine, wsl, row):
    monkeypatch.setattr(sys, "platform", platform_name)
    monkeypatch.setattr(compat.platform, "machine", lambda: machine)
    monkeypatch.setattr(compat, "_read_text", lambda p: "5.15-microsoft-standard-WSL2" if wsl else "6.8.0-generic")
    info = compat.platform_info()
    assert info.matrix_row == row
    assert info.is_apple_silicon is (row == "macOS Apple Silicon")


# ---- case-sensitivity probe --------------------------------------------------------------------------------
def test_probe_is_a_bool_and_leaves_nothing_behind(tmp_path):
    assert isinstance(compat.probe_case_sensitive(tmp_path), bool)
    assert list(tmp_path.iterdir()) == []


def test_probe_follows_the_file_system_not_the_os_name(tmp_path, monkeypatch):
    real_exists = os.path.exists
    monkeypatch.setattr(compat.os.path, "exists", lambda p: True)        # the swapped name "exists": insensitive
    assert compat.probe_case_sensitive(tmp_path) is False
    monkeypatch.setattr(compat.os.path, "exists", lambda p: False)       # it does not: sensitive
    assert compat.probe_case_sensitive(tmp_path) is True
    monkeypatch.setattr(compat.os.path, "exists", real_exists)
    assert list(tmp_path.iterdir()) == []


def test_probe_uses_the_nearest_existing_parent(tmp_path):
    assert compat.probe_case_sensitive(tmp_path / "not" / "yet" / "there") is compat.probe_case_sensitive(tmp_path)
    assert not (tmp_path / "not").exists()


def test_probe_returns_none_when_it_cannot_write(tmp_path, monkeypatch):
    def boom(**kw):
        raise PermissionError("read-only")
    monkeypatch.setattr(compat.tempfile, "mkstemp", boom)
    assert compat.probe_case_sensitive(tmp_path) is None


# ---- native Windows refuses sandboxed work --------------------------------------------------------------
def test_require_sandbox_platform(monkeypatch):
    from hera.sandbox import SandboxUnavailable
    if sys.platform != "win32":
        compat.require_sandbox_platform()                 # no effect elsewhere
    monkeypatch.setattr(sys, "platform", "win32")
    with pytest.raises(SandboxUnavailable, match="WSL2"):
        compat.require_sandbox_platform()


# ---- hashes that must be the same on every machine ---------------------------------------------------------
SUMMARY = (b'task = "demo"\noutcomes = ["Amounts can be read"]\n\n[[requirements]]\nid = "R-1"\n'
           b'text = "parse_amount(\'12.50\') returns 12.5"\nconfidence = "high"\n')


def test_summary_hash_does_not_depend_on_line_endings():
    lf = sm.summary_hash(sm.parse_summary(SUMMARY))
    crlf = sm.summary_hash(sm.parse_summary(SUMMARY.replace(b"\n", b"\r\n")))
    assert lf == crlf
    assert lf == "575d5cde372e21fe9454f87c9f8017b695b182cb802f0f39a744551bd0f5b1ea"      # pinned: must not change


def test_check_file_bytes_are_hashed_exactly_so_crlf_changes_the_check_set_hash(conn, hera_home):
    """Characterisation, not a wish: a check file is frozen byte for byte (the oracle runs exactly the bytes
    it hashed), so the same file checked out with CRLF freezes to another hash. Documented in
    docs/COMPATIBILITY.md; the fix is `.gitattributes` (`eol=lf`), not rewriting bytes in the oracle."""
    a = freeze(conn, task_id="toy", requirements=REQUIREMENTS, checks=CHECKS, files=dict(CHECK_FILES))
    crlf = {k: v.replace(b"\n", b"\r\n") for k, v in CHECK_FILES.items()}
    assert any(v != crlf[k] for k, v in CHECK_FILES.items())
    b = freeze(conn, task_id="toy", requirements=REQUIREMENTS, checks=CHECKS, files=crlf)
    assert a.hash != b.hash
