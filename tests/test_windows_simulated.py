"""Native Windows, simulated: ``sys.platform`` says win32 and ``fcntl``, ``resource``, ``pwd`` and ``grp`` cannot be
imported. Proves that nothing in ``hera`` imports a POSIX-only module at the top, that the offline commands
work, and that everything which would run candidate code refuses with the WSL2 message. This is a simulation
in a child process on this machine's real OS: it has never run on real Windows."""
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from hera import compat
from hera.sandbox import SandboxUnavailable

pytestmark = pytest.mark.portable

SCRIPT = textwrap.dedent('''
    import sys
    # stdlib modules whose import-time behaviour depends on the real platform: load them first
    import argparse, importlib, importlib.metadata, json, os, pkgutil, platform, shutil, socket, sqlite3, ssl
    import subprocess, tempfile, tomllib, urllib.request, http.client, pathlib, io, contextlib
    for name in ("fcntl", "resource", "pwd", "grp", "termios"):
        sys.modules[name] = None                      # "import fcntl" now raises ImportError
    sys.platform = "win32"
    import hera
    failed = {}
    for m in pkgutil.walk_packages(hera.__path__, "hera."):
        try:
            importlib.import_module(m.name)
        except BaseException as e:
            failed[m.name] = repr(e)
    from hera import cli, compat, sandbox
    rc, err = {}, {}
    def call(*argv):
        e = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(e):
            try:
                code = cli.main(list(argv))
            except SystemExit as x:
                code = x.code
        rc[" ".join(argv)] = code
        err[" ".join(argv)] = e.getvalue()
    for argv in (("init",), ("status",), ("report",), ("summary", "list"), ("dispute", "list"),
                 ("task", "status", "nope"), ("host", "status"),
                 ("verify", "--task", "t", "--checkset", "c", "--commit", "a" * 40, "--allow-unsandboxed"),
                 ("run", "--task", "t", "--checkset", "c", "--objective", "o", "--allow-unsandboxed"),
                 ("task", "continue", "t", "--allow-unsandboxed"),
                 ("checks", "freeze", "--task", "t", "--repo", ".", "--spec", "s.toml", "--summary", "a" * 64)):
        call(*argv)
    lib = {}
    for allow in (False, True):
        try:
            sandbox.run([sys.executable, "-c", "print(1)"], cwd=os.getcwd(), allow_unsandboxed=allow)
            lib[str(allow)] = "RAN"
        except sandbox.SandboxUnavailable as e:
            lib[str(allow)] = "refused"
    print(json.dumps({"failed": failed, "rc": rc, "err": err, "lib": lib, "backend": compat.lock_backend(),
                      "family": compat.os_family(), "resource": sandbox.resource is None}))
''')


@pytest.fixture(scope="module")
def sim(tmp_path_factory):
    home = tmp_path_factory.mktemp("winhome")
    work = tmp_path_factory.mktemp("winwork")
    env = {**os.environ, "HERA_HOME": str(home)}
    r = subprocess.run([sys.executable, "-c", SCRIPT], cwd=work, env=env, capture_output=True, timeout=300)
    assert r.returncode == 0, r.stderr.decode("utf-8", "replace")[-2000:]
    return json.loads(r.stdout.decode("utf-8").strip().splitlines()[-1])


def test_mac_setup_tests_collect_without_pty(tmp_path):
    # Pytest imports even the non-portable modules before applying -m portable.
    script = (
        "import sys, pytest; sys.modules['pty'] = None; "
        "raise SystemExit(pytest.main(['--collect-only', '-q', '-p', 'no:cacheprovider', *sys.argv[1:]]))"
    )
    tests = Path(__file__).resolve().parent
    result = subprocess.run(
        [sys.executable, "-c", script, tests / "test_setup_scripts.py", tests / "test_final_review_cli_setup.py"],
        cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr


def test_every_module_imports_without_the_posix_only_modules(sim):
    assert sim["failed"] == {}
    assert sim["family"] == "windows" and sim["resource"] is True


def test_offline_commands_work(sim):
    rc = sim["rc"]
    assert rc["init"] == 0 and rc["status"] == 0 and rc["report"] == 0
    assert rc["summary list"] == 0 and rc["dispute list"] == 0
    assert rc["task status nope"] == 2 and "no such task" in sim["err"]["task status nope"]      # an answer, not a crash
    assert "Traceback" not in "".join(sim["err"].values())


def test_commands_that_run_candidate_code_refuse_and_say_wsl2(sim):
    for key in ("verify --task t --checkset c --commit " + "a" * 40 + " --allow-unsandboxed",
                "run --task t --checkset c --objective o --allow-unsandboxed",
                "task continue t --allow-unsandboxed",
                "checks freeze --task t --repo . --spec s.toml --summary " + "a" * 64):
        assert sim["rc"][key] == 2, key
        assert "SandboxUnavailable" in sim["err"][key] and "WSL2" in sim["err"][key], key


def test_the_sandbox_itself_refuses_with_or_without_the_unsandboxed_flag(sim):
    assert sim["lib"] == {"False": "refused", "True": "refused"}


def test_a_refused_run_asks_for_no_provider_and_makes_no_task(sim):
    # the refusal comes before the configuration, the store and any model call are touched
    assert "hera.toml" not in sim["err"]["run --task t --checkset c --objective o --allow-unsandboxed"]


def test_verify_refuses_on_windows_before_looking_at_the_sandbox(monkeypatch):
    from hera.oracle import verify as v
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(v.sandbox, "detect_mechanism", lambda: pytest.fail("asked the sandbox first"))
    monkeypatch.setattr(v.checkstore, "verify_integrity", lambda cs: None)
    monkeypatch.setattr(v, "_check_hash", lambda c: c)
    cs = type("CS", (), {"adapter": "pytest", "task_id": "t"})()
    repo = type("R", (), {"task_id": "t"})()
    with pytest.raises(SandboxUnavailable, match="WSL2"):
        v.verify(None, repo, cs, "a" * 40, allow_unsandboxed=True)
