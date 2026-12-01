"""Final review: sandbox IPC channels between runs, fork-hopping escapees, bare source letter case."""
import os
import subprocess
import sys
import time

import pytest

from hera import sandbox
from hera.workspace import TaskRepo

PY = sys.executable
darwin_sbx = pytest.mark.skipif(sandbox.detect_mechanism() != "sandbox-exec",
                                reason="the Seatbelt profile is macOS only")


@darwin_sbx
def test_shared_memory_does_not_cross_runs(tmp_path):
    """One run may read a file another may not; POSIX shm must not carry it across."""
    name = f"/hera_t_{os.getpid()}"
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    (a / "hidden_check.py").write_text("SECRET_HIDDEN_ASSERT = 42\n")
    w = ("import _posixshmem, mmap, os\n"
         "d = open('hidden_check.py','rb').read()\n"
         f"fd = _posixshmem.shm_open({name!r}, os.O_CREAT|os.O_RDWR, 0o600)\n"
         "os.ftruncate(fd, 4096); m = mmap.mmap(fd, 4096); m[:len(d)] = d\n")
    rd = ("import _posixshmem, mmap, os\n"
          f"fd = _posixshmem.shm_open({name!r}, os.O_RDWR, 0o600)\n"
          "print(bytes(mmap.mmap(fd, 4096)[:40]))\n")
    try:
        sandbox.run([PY, "-c", w], cwd=a)
        r = sandbox.run([PY, "-c", rd], cwd=b)
        assert b"SECRET" not in r.stdout and r.returncode != 0
    finally:
        try:
            import _posixshmem
            _posixshmem.shm_unlink(name)
        except (ImportError, OSError):
            pass


@darwin_sbx
def test_multiprocessing_still_works(tmp_path):
    code = ("import multiprocessing as m\n"
            "if __name__ == '__main__':\n"
            "    with m.Pool(2) as p: print(p.map(abs, [-1, -2]))\n")
    (tmp_path / "mp.py").write_text(code)
    r = sandbox.run([PY, "mp.py"], cwd=tmp_path)
    assert r.returncode == 0 and r.stdout.strip() == b"[1, 2]", r.stderr


@darwin_sbx
def test_fork_hopping_escapee_is_killed(tmp_path):
    """A setsid child that forks and exits in a loop gets a new pid between a listing and a kill."""
    code = ("import os, time\n"
            "if os.fork() == 0:\n"
            "    os.setsid(); os.closerange(0, 3)\n"
            "    t0 = time.time()\n"
            "    while time.time() - t0 < 2:\n"
            "        if os.fork() != 0:\n"
            "            os._exit(0)\n"
            "        time.sleep(0.002)\n"
            "    open('survived', 'w').write('yes')\n"
            "    os._exit(0)\n"
            "time.sleep(0.2)\n")
    t0 = time.monotonic()
    sandbox.run([PY, "-c", code], cwd=tmp_path)
    time.sleep(max(0.0, 3.0 - (time.monotonic() - t0)))
    assert not (tmp_path / "survived").exists()


def _git(cwd, *args):
    env = {**os.environ, "GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@e.invalid",
           "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "t@e.invalid"}
    subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True)


def test_bare_source_in_other_letter_case(hera_home, tmp_path):
    src = tmp_path / "Src"
    src.mkdir()
    _git(src, "init", "-q")
    (src / "a.txt").write_text("a\n")
    _git(src, "add", "a.txt")
    _git(src, "commit", "-q", "-m", "init")
    bare = tmp_path / "BareRepo.git"
    _git(tmp_path, "clone", "-q", "--bare", str(src), str(bare))
    other_case = tmp_path / "barerepo.git"
    if not other_case.is_dir():
        pytest.skip("case-sensitive file system")
    assert TaskRepo.create("t1", other_case).base_commit
    # still refused: a folder inside a bare repository is not the repository
    with pytest.raises(ValueError):
        TaskRepo.create("t2", bare / "refs")
