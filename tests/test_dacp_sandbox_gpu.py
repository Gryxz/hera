"""T14a: the `gpu="wsl-cuda"` option of the bwrap sandbox. Argv-level tests; one smoke test needs real bwrap."""
import inspect
import sys

import pytest

from hera import sandbox

GPU_ARGV = ["--dev-bind-try", "/dev/dxg", "/dev/dxg"]
LIB_ARGV = ["--ro-bind-try", "/usr/lib/wsl", "/usr/lib/wsl"]


def cmd(tmp_path, **kw):
    return sandbox._bwrap_command(cwd=str(tmp_path / "c"), tmp=str(tmp_path / "t"), read_only=[], writable=[],
                                  deny_read=[], argv=["prog"], **kw)


def test_bwrap_unchanged_without_gpu(tmp_path):
    plain = cmd(tmp_path)
    assert plain == cmd(tmp_path, gpu=None)
    for needle in ("/dev/dxg", "/usr/lib/wsl", "--dev-bind-try", "--ro-bind-try"):
        assert needle not in plain


def test_bwrap_wsl_cuda_order(tmp_path):
    plain, gpu = cmd(tmp_path), cmd(tmp_path, gpu="wsl-cuda")
    dev = gpu.index("--dev")
    assert gpu[dev:dev + 5] == ["--dev", "/dev", *GPU_ARGV]
    assert sum(gpu[i:i + 3] == LIB_ARGV for i in range(len(gpu))) == 1
    assert gpu.index("--ro-bind-try") < gpu.index("--proc")
    assert gpu[1] == "--unshare-all"
    stripped = list(gpu)
    for part in (GPU_ARGV, LIB_ARGV):
        i = next(i for i in range(len(stripped)) if stripped[i:i + 3] == part)
        del stripped[i:i + 3]
    assert stripped == plain


def test_bwrap_refuses_another_gpu_value(tmp_path):
    with pytest.raises(ValueError):
        cmd(tmp_path, gpu="metal")
    with pytest.raises(ValueError):
        cmd(tmp_path, gpu="cuda")


def test_gpu_modes_are_none_and_wsl_cuda_only():
    assert sandbox.GPU_MODES == (None, "wsl-cuda")


@pytest.mark.parametrize("mode", ["cuda", "metal", ""])
def test_unknown_gpu_raises(tmp_path, mode):
    with pytest.raises(ValueError, match="unknown gpu mode"):
        sandbox.run([sys.executable, "-c", "pass"], cwd=tmp_path, gpu=mode, mechanism="none", allow_unsandboxed=True)


def test_wrong_mechanism_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox.sys, "platform", "darwin")
    monkeypatch.setattr(sandbox.os, "access", lambda *a, **k: True)
    spy = []
    monkeypatch.setattr(sandbox.subprocess, "Popen", lambda *a, **k: spy.append(a) or (_ for _ in ()).throw(OSError()))
    with pytest.raises(ValueError):
        sandbox.run([sys.executable, "-c", "pass"], cwd=tmp_path, gpu="wsl-cuda", mechanism="sandbox-exec")
    assert spy == []


def test_unsandboxed_run_ignores_gpu(tmp_path):
    r = sandbox.run([sys.executable, "-c", "import os; print(os.environ.get('LD_LIBRARY_PATH', 'unset'))"],
                    cwd=tmp_path, gpu="wsl-cuda", mechanism="none", allow_unsandboxed=True)
    assert r.stdout.decode().strip() == "unset"


def test_ld_library_path_is_set_only_with_wsl_cuda(tmp_path, monkeypatch):
    seen = []

    def popen(argv, **kw):
        seen.append((list(argv), dict(kw["env"])))
        raise OSError("spy")

    monkeypatch.setattr(sandbox.subprocess, "Popen", popen)
    monkeypatch.setattr(sandbox.shutil, "which", lambda name: "/usr/bin/bwrap")
    # On macOS the process-count limit runs `ps` through subprocess first; keep the spy on the sandboxed launch only.
    monkeypatch.setattr(sandbox, "_count_user_procs", lambda: 0)
    for gpu in ("wsl-cuda", None):
        with pytest.raises(OSError):
            sandbox.run([sys.executable, "-c", "pass"], cwd=tmp_path, gpu=gpu, mechanism="bwrap")
    (argv_gpu, env_gpu), (argv_plain, env_plain) = seen
    assert env_gpu["LD_LIBRARY_PATH"] == "/usr/lib/wsl/lib" and "LD_LIBRARY_PATH" not in env_plain
    assert "/dev/dxg" in argv_gpu and "/dev/dxg" not in argv_plain


def test_seatbelt_profile_is_untouched():
    assert "gpu" not in inspect.signature(sandbox._sbpl_profile).parameters


needs_bwrap = pytest.mark.skipif(sandbox.detect_mechanism() != "bwrap", reason="needs a working bwrap")


@needs_bwrap
def test_network_still_denied_with_gpu(tmp_path):
    code = ("import socket, os, sys\n"
            "s = socket.socket(); s.settimeout(3)\n"
            "try:\n    s.connect(('1.1.1.1', 53)); print('CONNECTED')\n"
            "except OSError:\n    print('denied')\n"
            "home = os.path.expanduser('~')\n"
            "try:\n    print('listed', len(os.listdir(home)))\n"
            "except OSError:\n    print('no home')\n")
    r = sandbox.run([sys.executable, "-c", code], cwd=tmp_path, gpu="wsl-cuda", mechanism="bwrap")
    out = r.stdout.decode()
    assert "denied" in out and "CONNECTED" not in out
    assert "listed 0" in out or "no home" in out
