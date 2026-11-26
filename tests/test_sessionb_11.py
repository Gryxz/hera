"""Apple's /usr/bin tool shims (git, make, cc, python3) must run quietly in the macOS sandbox.

xcrun keeps a cache in the per-user Darwin temp dir, which the sandbox (rightly) does not let
the child write. Without help, every such tool prints two "couldn't create cache file" lines,
which then leak into check output. The sandbox points the cache at its own private temp dir.
"""
import os
import sys

import pytest

from hera.sandbox import detect_mechanism, run

macos_sandbox = pytest.mark.skipif(
    sys.platform != "darwin" or detect_mechanism() != "sandbox-exec",
    reason="needs sandbox-exec on macOS")


@macos_sandbox
@pytest.mark.parametrize("argv", [["/usr/bin/git", "--version"], ["/usr/bin/make", "--version"]])
def test_xcrun_shims_have_no_cache_noise(tmp_path, argv):
    if not os.access(argv[0], os.X_OK):
        pytest.skip(f"{argv[0]} not present")
    r = run(argv, cwd=tmp_path, mechanism="sandbox-exec")
    assert r.returncode == 0, r.stderr
    assert b"couldn't create cache file" not in r.stderr
    assert list(tmp_path.iterdir()) == []          # nothing left in the working directory


@macos_sandbox
def test_xcrun_cache_lives_in_private_tmp(tmp_path):
    code = "import os; print(os.environ.get('xcrun_db', '')); print(os.environ['TMPDIR'])"
    r = run([sys.executable, "-c", code], cwd=tmp_path, mechanism="sandbox-exec")
    db, tmp = r.stdout.decode().splitlines()
    assert db and os.path.dirname(db) == tmp


def test_unsandboxed_env_does_not_gain_xcrun_db(tmp_path):
    code = "import os; print('xcrun_db' in os.environ)"
    r = run([sys.executable, "-c", code], cwd=tmp_path, mechanism="none", allow_unsandboxed=True)
    assert r.stdout.decode().strip() == "False"
