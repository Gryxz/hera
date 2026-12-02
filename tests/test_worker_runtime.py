"""W4.3: the worker runtime (no network). Invented data only.

This machine may have no sandbox mechanism; runs that need one pass `mechanism="none"` with
`allow_unsandboxed=True` explicitly, the way the tool tests do."""
import ast
import hashlib
import inspect
import os
import subprocess
import sys
from pathlib import Path

import pytest

from hera import sandbox
from hera.artifacts import manifest
from hera.artifacts.store import LocalArtifactStore
from hera.dhca.leases import WEv, WState
from hera.interfaces import WorkerRuntime
from hera.worker import runtime as R
from hera.worker.runtime import LeaseSlot, LocalWorkerRuntime

SRC = Path(__file__).resolve().parents[1] / "src" / "hera"
WORKER = SRC / "worker"
JOB = "0f1e2d3c-4b5a-4968-8776-655443322110"
NONCE = "ab" * 32
NONCE2 = "cd" * 32
KEYS = {"status", "reason", "exit_code", "timed_out", "truncated", "wall_s", "mechanism", "input_hash",
        "output_manifest_hash", "outputs", "stdout_hash", "stderr_hash"}


class Clock:
    def __init__(self) -> None:
        self.t = 0

    def __call__(self) -> int:
        return self.t


@pytest.fixture
def store(tmp_path):
    return LocalArtifactStore(tmp_path / "store")


@pytest.fixture
def tree(store, tmp_path):
    src = tmp_path / "input"
    (src / "pkg").mkdir(parents=True)
    (src / "in.txt").write_bytes(b"invented input\n")
    (src / "pkg" / "data.txt").write_bytes(b"alpha beta\n")
    return store.put_tree(src)


@pytest.fixture
def ws_root(tmp_path):
    return tmp_path / "ws"


@pytest.fixture
def jobs():
    """Counts sandbox jobs actually started (hera.sandbox's own before-each-job seam)."""
    started = []
    with sandbox.before_each_job(lambda: started.append(1)):
        yield started


def make(store, ws_root, **kw):
    kw.setdefault("mechanism", "none")
    kw.setdefault("allow_unsandboxed", True)
    return LocalWorkerRuntime(store, workspace_root=ws_root, **kw)


def objects(store) -> set[str]:
    return {p.parent.name + p.name for p in store.objects_dir.rglob("*") if p.is_file()}


PY_WRITE = ("import os,pathlib;"
            "print(open('in.txt').read().strip().upper());"
            "pathlib.Path('out').mkdir();pathlib.Path('out/result.txt').write_text('made here');"
            "print(os.getcwd())")


# ================================================================ protocol and normal run

def test_run_matches_the_worker_runtime_protocol():
    concrete = inspect.signature(LocalWorkerRuntime.run).parameters
    protocol = inspect.signature(WorkerRuntime.run).parameters
    assert set(concrete) == set(protocol) | {"gpu", "read_only", "limits_obj"}
    for name, parameter in protocol.items():
        assert concrete[name] == parameter
    for name, default in (("gpu", None), ("read_only", ()), ("limits_obj", None)):
        assert concrete[name].kind is inspect.Parameter.KEYWORD_ONLY
        assert concrete[name].default == default
    for name in ("cwd_artifact", "limits"):
        assert inspect.signature(LocalWorkerRuntime.run).parameters[name].kind is inspect.Parameter.KEYWORD_ONLY


def test_outputs_come_back_as_artifacts(store, tree, ws_root, jobs):
    r = make(store, ws_root).run(["{python}", "-c", PY_WRITE], cwd_artifact=tree, limits={"wall_s": 60})
    assert set(r) == KEYS
    assert (r["status"], r["reason"], r["exit_code"], r["timed_out"]) == ("ok", "none", 0, False)
    assert r["input_hash"] == tree and len(jobs) == 1
    by_path = {o["path"]: o for o in r["outputs"]}
    assert set(by_path) == {"in.txt", "pkg/data.txt", "out/result.txt"}
    assert by_path["out/result.txt"]["hash"] == hashlib.sha256(b"made here").hexdigest()
    assert store.get(by_path["out/result.txt"]["hash"]) == b"made here"
    assert by_path["out/result.txt"]["size"] == len(b"made here")
    assert manifest.verify_tree(store, r["output_manifest_hash"]) is True
    out = store.get(r["stdout_hash"]).decode().splitlines()
    assert out[0] == "INVENTED INPUT"
    assert store.get(r["stderr_hash"]) == b""
    assert not os.path.exists(out[1])                    # the job's cwd is gone


def test_nonzero_exit_is_still_a_result(store, tree, ws_root):
    r = make(store, ws_root).run(["{python}", "-c", "import sys;print('x');sys.exit(3)"],
                                 cwd_artifact=tree, limits={})
    assert (r["status"], r["exit_code"]) == ("ok", 3)
    assert store.get(r["stdout_hash"]) == b"x\n"


def test_timeout_fails_without_outputs(store, tree, ws_root):
    r = make(store, ws_root).run(["{python}", "-c", "import time;time.sleep(30)"], cwd_artifact=tree,
                                 limits={"wall_s": 0.5})
    assert (r["status"], r["reason"], r["timed_out"], r["exit_code"]) == ("failed", "timeout", True, None)
    assert r["outputs"] == [] and r["output_manifest_hash"] is None and r["stdout_hash"] is None


def test_a_program_that_cannot_start_fails_and_leaves_no_workspace(store, tree, ws_root):
    r = make(store, ws_root).run(["definitely-not-a-program-w43"], cwd_artifact=tree, limits={})
    assert (r["status"], r["reason"]) == ("failed", "sandbox_error")
    assert list(ws_root.iterdir()) == []


def test_a_symlink_left_in_the_workspace_is_not_stored(store, tree, ws_root):
    r = make(store, ws_root).run(["{python}", "-c", "import os;os.symlink('/etc/passwd','leak')"],
                                 cwd_artifact=tree, limits={})
    assert (r["status"], r["reason"], r["outputs"]) == ("failed", "internal", [])
    assert list(ws_root.iterdir()) == []


# ================================================================ disposable workspace

def test_workspace_is_gone_after_every_run_even_if_the_job_locks_it(store, tree, ws_root):
    lock = ("import os;os.mkdir('d');open('d/f','w').write('1');os.chmod('d/f',0);os.chmod('d',0);"
            "print(os.getcwd())")
    rt = make(store, ws_root)
    r = rt.run(["{python}", "-c", lock], cwd_artifact=tree, limits={})
    assert r["status"] == "ok"
    assert "d/f" in {o["path"] for o in r["outputs"]}
    cwd = store.get(r["stdout_hash"]).decode().strip()
    assert cwd.startswith(str(ws_root)) and not os.path.exists(cwd)
    assert list(ws_root.iterdir()) == []


def test_default_workspace_root_is_also_removed(store, tree):
    r = LocalWorkerRuntime(store, mechanism="none", allow_unsandboxed=True).run(
        ["{python}", "-c", "import os;print(os.getcwd())"], cwd_artifact=tree, limits={})
    cwd = store.get(r["stdout_hash"]).decode().strip()
    assert os.path.basename(os.path.dirname(cwd)).startswith(R.WORKSPACE_PREFIX)
    assert not os.path.exists(os.path.dirname(cwd))


def test_a_restarted_worker_deletes_stale_workspaces(store, ws_root):
    stale = ws_root / (R.WORKSPACE_PREFIX + "old") / "cwd"
    stale.mkdir(parents=True)
    (stale / "left.txt").write_text("from a crashed run")
    other = ws_root / "not-a-workspace"
    other.mkdir()
    make(store, ws_root)
    assert not (ws_root / (R.WORKSPACE_PREFIX + "old")).exists() and other.exists()


# ================================================================ hash mismatch: refuse before running

def _corrupt(store, h: str, data: bytes = b"tampered") -> None:
    p = store.object_path(h)
    os.chmod(p, 0o644)
    p.write_bytes(data)


def test_a_corrupted_member_refuses_before_running(store, tree, ws_root, jobs):
    member = next(e["sha256"] for e in manifest.load_tree(store, tree) if e["path"] == "in.txt")
    _corrupt(store, member)
    r = make(store, ws_root).run(["{python}", "-c", "open('ran','w')"], cwd_artifact=tree, limits={})
    assert (r["status"], r["reason"]) == ("refused", "hash_mismatch")
    assert jobs == [] and r["outputs"] == [] and list(ws_root.iterdir()) == []


def test_a_same_size_corruption_is_caught_too(store, tree, ws_root, jobs):
    member = next(e["sha256"] for e in manifest.load_tree(store, tree) if e["path"] == "pkg/data.txt")
    _corrupt(store, member, b"alpha BETA\n")
    r = make(store, ws_root).run(["true"], cwd_artifact=tree, limits={})
    assert (r["status"], r["reason"], jobs) == ("refused", "hash_mismatch", [])


def test_a_corrupted_manifest_refuses_before_running(store, tree, ws_root, jobs):
    _corrupt(store, tree, store.get(tree).replace(b"in.txt", b"xx.txt"))
    r = make(store, ws_root).run(["true"], cwd_artifact=tree, limits={})
    assert (r["status"], r["reason"], jobs) == ("refused", "hash_mismatch", [])


def test_missing_or_non_tree_inputs_are_refused(store, tree, ws_root, jobs):
    rt = make(store, ws_root)
    assert rt.run(["true"], cwd_artifact="0" * 64, limits={})["reason"] == "input_missing"
    blob = store.put(b"just a file, not a tree")
    assert rt.run(["true"], cwd_artifact=blob, limits={})["reason"] == "input_missing"
    member = manifest.load_tree(store, tree)[0]["sha256"]
    os.unlink(store.object_path(member))
    r = rt.run(["true"], cwd_artifact=tree, limits={})
    assert (r["status"], r["reason"]) == ("refused", "input_missing")
    assert jobs == [] and list(ws_root.iterdir()) == []


# ================================================================ sandbox mechanism none

def test_mechanism_none_refuses_unless_explicitly_allowed(store, tree, ws_root, jobs):
    r = LocalWorkerRuntime(store, mechanism="none", workspace_root=ws_root).run(
        ["true"], cwd_artifact=tree, limits={})
    assert (r["status"], r["reason"], jobs) == ("refused", "sandbox_unavailable", [])
    assert list(ws_root.iterdir()) == []
    r = make(store, ws_root, allow_unsandboxed=True).run(["true"], cwd_artifact=tree, limits={})
    assert (r["status"], r["mechanism"], len(jobs)) == ("ok", "none", 1)


def test_a_detected_none_refuses_by_default(store, tree, ws_root, jobs, monkeypatch):
    monkeypatch.setattr(sandbox, "detect_mechanism", lambda: "none")
    rt = LocalWorkerRuntime(store, workspace_root=ws_root)
    assert (rt.mechanism, rt.allow_unsandboxed) == ("none", False)
    r = rt.run(["true"], cwd_artifact=tree, limits={})
    assert (r["status"], r["reason"], jobs) == ("refused", "sandbox_unavailable", [])


def test_a_named_mechanism_is_passed_to_the_sandbox(store, tree, ws_root, monkeypatch):
    seen = {}

    def fake_run(argv, **kw):
        seen.update(kw, argv=argv)
        raise sandbox.SandboxUnavailable("not here")
    monkeypatch.setattr(sandbox, "run", fake_run)
    r = make(store, ws_root, mechanism="bwrap", allow_unsandboxed=False).run(
        ["{python}", "-V"], cwd_artifact=tree, limits={"cpu_s": 5})
    assert (seen["mechanism"], seen["allow_unsandboxed"], seen["limits"].cpu_s) == ("bwrap", False, 5)
    assert seen["argv"][0] == sys.executable
    assert (r["status"], r["reason"]) == ("refused", "sandbox_unavailable")
    assert list(ws_root.iterdir()) == []


def test_caller_mistakes_raise(store, tree, ws_root, jobs):
    with pytest.raises(ValueError):
        LocalWorkerRuntime(store, mechanism="docker")
    rt = make(store, ws_root)
    for argv in ([], "true", [""], ["-c"], ["a\0b"], [1], ["a"] * (R.MAX_ARGV + 1)):
        with pytest.raises(ValueError):
            rt.run(argv, cwd_artifact=tree, limits={})
    for limits in ({"wall": 1}, {"wall_s": 0}, {"cpu_s": 1.5}, {"cpu_s": True}, {"memory_mb": -1}, [1]):
        with pytest.raises(ValueError):
            rt.run(["true"], cwd_artifact=tree, limits=limits)
    with pytest.raises(ValueError):
        rt.run(["true"], cwd_artifact="not-a-hash", limits={})
    assert jobs == []
    assert make(store, ws_root).run(["true"], cwd_artifact=tree, limits={"memory_mb": None})["status"] == "ok"


# ================================================================ self-fencing

def _leased(clock: Clock, ttl_ms: int = 1_000) -> LeaseSlot:
    slot = LeaseSlot(clock)
    step = slot.apply(WEv.OFFER, job_id=JOB, epoch=1, lease_nonce=NONCE, ttl_ms=ttl_ms)
    assert step.reply == "accepted"
    return slot


def _assert_fenced(r, store, before, ws_root):
    assert r["status"] == "fenced" and r["reason"] == "none"
    assert r["outputs"] == [] and r["output_manifest_hash"] is None
    assert r["stdout_hash"] is None and r["stderr_hash"] is None and r["exit_code"] is None
    assert objects(store) == before                      # nothing was stored
    assert list(ws_root.iterdir()) == []


def test_a_live_lease_runs_and_reports_done(store, tree, ws_root):
    clock = Clock()
    slot = _leased(clock)
    r = make(store, ws_root, lease=slot).run(["true"], cwd_artifact=tree, limits={})
    assert r["status"] == "ok" and slot.lease.state is WState.DONE
    assert slot.apply(WEv.POLL, job_id=JOB, epoch=1, lease_nonce=NONCE).reply == "done"


def test_no_lease_held_means_the_job_never_starts(store, tree, ws_root, jobs):
    before = objects(store)
    r = make(store, ws_root, lease=LeaseSlot(Clock())).run(["true"], cwd_artifact=tree, limits={})
    _assert_fenced(r, store, before, ws_root)
    assert jobs == []


def test_a_lease_expired_before_start_never_runs(store, tree, ws_root, jobs):
    clock = Clock()
    slot = _leased(clock)
    clock.t = 1_000
    before = objects(store)
    r = make(store, ws_root, lease=slot).run(["true"], cwd_artifact=tree, limits={})
    _assert_fenced(r, store, before, ws_root)
    assert jobs == [] and slot.lease.state is WState.FENCED


def test_a_lease_that_expires_during_the_run_emits_no_result(store, tree, ws_root):
    clock = Clock()
    slot = _leased(clock)
    before = objects(store)

    def no_poll_arrives():
        clock.t += 5_000
    with sandbox.before_each_job(no_poll_arrives):
        r = make(store, ws_root, lease=slot).run(["{python}", "-c", "open('out.txt','w').write('x')"],
                                                 cwd_artifact=tree, limits={})
    _assert_fenced(r, store, before, ws_root)
    assert slot.lease.state is WState.FENCED
    assert slot.apply(WEv.POLL, job_id=JOB, epoch=1, lease_nonce=NONCE).reply == "fenced"
    assert slot.apply(WEv.RESULT, job_id=JOB, epoch=1, lease_nonce=NONCE).actions == ()


def test_polls_during_the_run_keep_the_lease_alive(store, tree, ws_root):
    clock = Clock()
    slot = _leased(clock)

    def polled():
        for _ in range(3):
            clock.t += 900
            assert slot.apply(WEv.POLL, job_id=JOB, epoch=1, lease_nonce=NONCE).reply == "running"
    with sandbox.before_each_job(polled):
        r = make(store, ws_root, lease=slot).run(["true"], cwd_artifact=tree, limits={})
    assert clock.t == 2_700 and r["status"] == "ok"


def test_a_superseded_lease_discards_the_old_run(store, tree, ws_root):
    clock = Clock()
    slot = _leased(clock)
    before = objects(store)

    def superseded():
        step = slot.apply(WEv.OFFER, job_id=JOB, epoch=2, lease_nonce=NONCE2, ttl_ms=1_000)
        assert step.reply == "accepted"
    with sandbox.before_each_job(superseded):
        r = make(store, ws_root, lease=slot).run(["true"], cwd_artifact=tree, limits={})
    _assert_fenced(r, store, before, ws_root)
    assert (slot.lease.state, slot.lease.epoch) == (WState.RUNNING, 2)   # the new run is untouched


def test_a_released_lease_discards_the_run(store, tree, ws_root):
    clock = Clock()
    slot = _leased(clock)
    before = objects(store)
    with sandbox.before_each_job(lambda: slot.apply(WEv.RELEASE, job_id=JOB, epoch=1, lease_nonce=NONCE)):
        r = make(store, ws_root, lease=slot).run(["true"], cwd_artifact=tree, limits={})
    _assert_fenced(r, store, before, ws_root)
    assert slot.lease.state is WState.IDLE


def test_an_unsandboxed_refusal_under_a_lease_reports_failed_to_polls(store, tree, ws_root, jobs):
    slot = _leased(Clock())
    r = LocalWorkerRuntime(store, mechanism="none", lease=slot, workspace_root=ws_root).run(
        ["true"], cwd_artifact=tree, limits={})
    assert (r["status"], r["reason"], jobs) == ("refused", "sandbox_unavailable", [])
    assert slot.apply(WEv.POLL, job_id=JOB, epoch=1, lease_nonce=NONCE).reply == "failed"


def test_a_refusal_under_a_lease_reports_failed_to_polls(store, tree, ws_root):
    clock = Clock()
    slot = _leased(clock)
    _corrupt(store, manifest.load_tree(store, tree)[0]["sha256"])
    r = make(store, ws_root, lease=slot).run(["true"], cwd_artifact=tree, limits={})
    assert (r["status"], r["reason"]) == ("refused", "hash_mismatch")
    assert slot.apply(WEv.POLL, job_id=JOB, epoch=1, lease_nonce=NONCE).reply == "failed"


# ================================================================ import allow-list

STDLIB_ALLOWED = {"__future__", "dataclasses", "os", "shutil", "stat", "sys", "tempfile", "threading",
                  "time", "typing"}
HERA_ALLOWED = {"hera.sandbox", "hera.artifacts.manifest", "hera.artifacts.store", "hera.dhca.leases"}
NETWORK = {"socket", "_socket", "ssl", "_ssl", "urllib.request", "http.client", "http.server",
           "requests", "httpx", "aiohttp", "websockets", "ftplib", "smtplib", "asyncio"}


def imports_of(path: Path, package: str) -> set[str]:
    """Absolute module names imported by `path`, which lives in `package` (relative ones resolved)."""
    out = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            out |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package.split(".")
                base = base[:len(base) - node.level + 1]
                mod = ".".join(base + ([node.module] if node.module else []))
            else:
                mod = node.module
            for a in node.names:                       # a submodule by name (`from .. import sandbox`)
                sub = f"{mod}.{a.name}"
                out.add(sub if sub in STDLIB_ALLOWED | HERA_ALLOWED or node.module is None else mod)
    return out


def disallowed(names: set[str]) -> set[str]:
    return {n for n in names
            if n in NETWORK or not (n in STDLIB_ALLOWED or n in HERA_ALLOWED or n.startswith("hera.worker"))}


def test_worker_imports_only_named_stdlib_and_hera_modules():
    files = sorted(WORKER.glob("*.py"))
    assert {f.name for f in files} >= {"__init__.py", "runtime.py"}
    found = {}
    for f in files:
        names = imports_of(f, "hera.worker")
        found[f.name] = names
        # the worker listener (W4.4b, README rule 3 exception) may also import exactly these (reviewed)
        extra = ({"ssl", "http.server", "socketserver", "ipaddress", "hmac", "hashlib", "json", "argparse", "signal",
                  "hera.dhca", "hera.inference"} if f.name == "server.py" else
                 # the tier 2 forwarder (W4.8; Fable-reviewed, owner-approved): loopback only via modelhost
                 {"hera.modelhost", "hera.modelpolicy", "json", "math", "pathlib"} if f.name == "serve.py" else set())
        assert disallowed(names) - extra == set(), f.name
    assert found["runtime.py"] >= {"hera.sandbox", "hera.dhca.leases"}


def test_the_allow_list_check_catches_a_planted_import(tmp_path):
    for code in ("import socket", "from urllib import request", "import subprocess",
                 "from ..privacy import gateway", "from ..agent.tools import run_sandboxed", "import http.client"):
        p = tmp_path / "planted.py"
        p.write_text(code + "\n")
        assert disallowed(imports_of(p, "hera.worker")), code
    p.write_text("from .. import sandbox\nfrom ..dhca.leases import WEv\nimport os\n")
    assert disallowed(imports_of(p, "hera.worker")) == set()


def test_importing_the_worker_loads_no_network_module():
    code = ("import sys, hera.worker.runtime; "
            "print(' '.join(sorted(m for m in sys.modules if m.startswith('hera')))); "
            f"print(' '.join(sorted(m for m in {sorted(NETWORK)!r} if m in sys.modules)))")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60,
                         check=True).stdout.splitlines()
    loaded = set(out[0].split())
    packages = {"hera", "hera.artifacts", "hera.dhca", "hera.worker"}
    assert loaded - packages - {"hera.paths"} == HERA_ALLOWED | {"hera.worker.runtime"}
    assert out[1:] == [""] or out[1:] == []
