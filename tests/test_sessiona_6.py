"""macOS Seatbelt profile: HERA_HOME outside the home directory stays hidden from sandboxed code,
and writes to the process's own stdout/stderr through /dev paths work like they do on Linux."""
import sys

import pytest

from hera import paths, sandbox
from hera.sandbox import detect_mechanism, run

PY = sys.executable
needs_seatbelt = pytest.mark.skipif(detect_mechanism() != "sandbox-exec",
                                    reason="needs sandbox-exec (macOS)")


def sh(cmd, cwd, **kw):
    return run(["/bin/sh", "-c", cmd], cwd=cwd, mechanism="sandbox-exec", **kw)


# ---- bug 34: HERA_HOME is a deny root -------------------------------------------------------
def test_profile_denies_reads_under_hera_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERA_HOME", str(tmp_path / "hera"))
    paths.ensure_layout()
    prof = sandbox._sbpl_profile(cwd="/c", tmp="/t", read_only=[], writable=[], deny_read=[])
    broad = [ln for ln in prof.splitlines() if ln.startswith("(deny file-read-data")][0]
    assert f'(subpath "{sandbox._real(paths.hera_home())}")' in broad


@needs_seatbelt
def test_hera_home_outside_the_temp_roots_is_unreadable(tmp_path, monkeypatch):
    """Simulate a HERA_HOME that no other deny root covers (e.g. /opt/...) by dropping the temp
    roots from the broad deny; the candidate's own cwd under work/ must stay readable."""
    home = tmp_path / "hera"
    monkeypatch.setenv("HERA_HOME", str(home))
    paths.ensure_layout()
    real = sandbox._sbpl_profile

    def without_temp_roots(**kw):
        prof = real(**kw)
        for r in ("/private/tmp", "/private/var/folders", "/private/var/tmp"):
            prof = prof.replace(f' (subpath "{r}")', "", 1)   # the first is the broad deny
        return prof
    monkeypatch.setattr(sandbox, "_sbpl_profile", without_temp_roots)
    (paths.certs_dir()).mkdir(parents=True, exist_ok=True)
    (paths.certs_dir() / "coordinator.key").write_text("SECRETKEY")
    (paths.db_path()).write_text("LEDGER")
    other = paths.work_dir() / "taskB" / "verify"
    other.mkdir(parents=True)
    (other / "hidden.py").write_text("HIDDEN")
    cwd = paths.work_dir() / "taskA" / "candidates" / "c1"
    cwd.mkdir(parents=True)
    (cwd / "mine.txt").write_text("MINE")
    for f in (paths.certs_dir() / "coordinator.key", paths.db_path(), other / "hidden.py"):
        r = sh(f"cat '{f}'", cwd)
        assert r.returncode != 0 and b"SECRETKEY" not in r.stdout and b"LEDGER" not in r.stdout \
            and b"HIDDEN" not in r.stdout, (f, r.stdout, r.stderr)
    r = sh("cat mine.txt", cwd)
    assert (r.returncode, r.stdout) == (0, b"MINE"), r.stderr


# ---- bug 35: /dev/stdout, /dev/stderr, /dev/fd/N are writable -------------------------------
@needs_seatbelt
@pytest.mark.parametrize("cmd,stream", [
    ("echo hi > /dev/stderr", "stderr"),
    ("echo hi > /dev/stdout", "stdout"),
    ("echo hi > /dev/fd/1", "stdout"),
    ("echo hi | tee /dev/stderr >/dev/null", "stderr"),
])
def test_writes_to_own_std_streams_work(tmp_path, cmd, stream):
    r = sh(cmd, tmp_path)
    assert r.returncode == 0, r.stderr
    assert getattr(r, stream).strip() == b"hi"


@needs_seatbelt
def test_dev_fd_cannot_upgrade_a_read_only_descriptor(tmp_path):
    ro = tmp_path / "ro"
    ro.mkdir()
    (ro / "f").write_text("orig")
    cwd = tmp_path / "wt"
    cwd.mkdir()
    for cmd in (f"exec 3<'{ro / 'f'}'; echo pwn > /dev/fd/3",
                f"exec 3<'{ro / 'f'}'; echo pwn >> /dev/fd/3",
                f"echo pwn > '{ro / 'f'}'"):
        r = sh(cmd, cwd, read_only=[ro])
        assert r.returncode != 0, (cmd, r.stderr)
    assert (ro / "f").read_text() == "orig"
