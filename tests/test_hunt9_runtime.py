from hera.artifacts.store import LocalArtifactStore
from hera.dhca.leases import WEv, WState
from hera.worker.runtime import LeaseSlot, LocalWorkerRuntime

JOB = "0f1e2d3c-4b5a-4968-8776-655443322110"


def _setup(tmp_path, lease=None):
    store = LocalArtifactStore(tmp_path / "store")
    src = tmp_path / "in"
    src.mkdir()
    (src / "a.txt").write_bytes(b"x")
    tid = store.put_tree(src)
    rt = LocalWorkerRuntime(store, mechanism="none", allow_unsandboxed=True, lease=lease,
                            workspace_root=tmp_path / "ws")
    return rt, tid


def test_huge_cpu_limit_does_not_raise_subprocess_error(tmp_path):
    rt, tid = _setup(tmp_path)
    try:
        r = rt.run(["{python}", "-c", "pass"], cwd_artifact=tid, limits={"cpu_s": 2**70})
    except ValueError:
        return  # rejected up front as a caller mistake: acceptable
    assert r["status"] == "failed" and r["reason"] == "sandbox_error"


def test_crash_under_lease_does_not_leave_slot_running(tmp_path):
    slot = LeaseSlot(clock_ms=lambda: 0)
    slot.apply(WEv.OFFER, job_id=JOB, epoch=1, lease_nonce="ab" * 32, ttl_ms=1_000_000)
    rt, tid = _setup(tmp_path, slot)

    def boom(*a, **k):                    # any unexpected failure while the job runs
        raise RuntimeError("boom")
    rt._execute = boom
    try:
        rt.run(["{python}", "-c", "pass"], cwd_artifact=tid, limits={"cpu_s": 5})
    except RuntimeError:
        pass
    assert slot.lease.state is not WState.RUNNING
