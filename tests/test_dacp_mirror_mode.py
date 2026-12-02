"""T16: worker `mirror` mode. Invented data only."""
import hashlib
import os
import threading

import pytest

from hera import sandbox
from hera.dhca import protocol as P
from hera.dhca import scheduler as SCH
from hera.inference import encode_job_spec, train_spec
from hera.worker import server as S

from test_dhca_scheduler import PC, job as sched_job, record, snap
from test_gateway_worker import certs  # noqa: F401
from test_worker_server import (JOB_A, PRINT, SLICE, WID, call, config, job, make_service, offer, put,
                                tree_in)


def make_mirror(tmp_path):
    base = make_service(tmp_path)
    return S.WorkerService(worker_id=WID, store=base.store, runtime=base.runtime, slot=base.slot,
                           max_wall_s=base.max_wall_s, max_blob_bytes=base.max_blob_bytes,
                           probe=lambda: S.local_probe(WID, "none", sandbox_ok=False, mode="mirror"),
                           mode="mirror")


def test_mirror_refuses_every_offer(tmp_path, monkeypatch):
    svc = make_mirror(tmp_path)
    calls = []
    monkeypatch.setattr(sandbox, "run", lambda *a, **k: calls.append(a))
    before = threading.active_count()
    command = job(svc.store, tmp_path, PRINT)
    tree = tree_in(svc.store, tmp_path, "train-in")
    train = svc.store.put(encode_job_spec(train_spec(base_model="ab" * 32, tree=tree, entry="train",
                                                     backend="fake", wall_s=60)))
    for spec in (command, train):
        r, _ = call(svc, offer(spec=spec))
        assert (r.status, r.reason) == ("refused", "wrong_mode")
    r, _ = call(svc, offer(spec=command, worker_id="someone-else"))
    assert (r.status, r.reason) == ("refused", "wrong_mode")
    assert svc._job is None and threading.active_count() == before and calls == []


def test_mirror_stores_and_serves_blobs(tmp_path):
    svc = make_mirror(tmp_path)
    blob = os.urandom(2 * SLICE + SLICE // 2)          # about 2.5 slices
    h = hashlib.sha256(blob).hexdigest()
    assert put(svc, h, 0, blob[:SLICE]).status == "ok"
    assert put(svc, h, SLICE, blob[SLICE:2 * SLICE]).status == "ok"
    assert put(svc, h, 2 * SLICE, blob[2 * SLICE:]).status == "ok"
    has, _ = call(svc, P.BlobHasRequest(hash=h))
    assert has.present and has.size == len(blob)
    got = b""
    for off in range(0, len(blob), SLICE):
        r, data = call(svc, P.BlobGetRequest(hash=h, offset=off, length=SLICE))
        assert r.status == "ok"
        got += data
    assert got == blob


def test_probe_reports_mirror_and_decodes(tmp_path):
    svc = make_mirror(tmp_path)
    reply, _ = call(svc, P.ProbeRequest(worker_id=WID))
    assert isinstance(reply, P.ProbeReply) and reply.mode == "mirror"
    assert P.decode(P.encode(reply)) == reply


def test_poll_result_release_reach_the_lease_slot(tmp_path):
    svc = make_mirror(tmp_path)
    nonce = "aa" * 32
    r, _ = call(svc, P.PollRequest(job_id=JOB_A, epoch=1, lease_nonce=nonce))
    assert r.status == "unknown_job"


def test_scheduler_never_assigns_a_mirror():
    mirror = record("pc-1", mode="mirror")
    a = SCH.assign(snap(j=sched_job(), records={"pc-1": mirror}))
    assert a.ranked == () and a.rejected == (("pc-1", "mode"),)
    assert SCH.assign(snap(j=sched_job(), records={"pc-1": PC})).ranked      # the same worker in jobs mode


def test_mirror_config_refuses_train_and_serve_settings(tmp_path, certs):
    cfg = config(tmp_path, certs, mode="mirror")
    assert cfg.mode == "mirror"
    for bad in (dict(serve_port=9000), dict(serve_model="m"), dict(serve_model_path="/x"),
                dict(models_lock="/x"), dict(serve_timeout_s=1.0), dict(serve_max_tokens=7)):
        with pytest.raises(ValueError):
            config(tmp_path, certs, mode="mirror", **bad)
    with pytest.raises(ValueError):
        config(tmp_path, certs, mode="nonsense")


def test_a_mirror_never_runs_a_job_thread(tmp_path):
    svc = make_mirror(tmp_path)
    with pytest.raises(AssertionError):
        svc._run_job(("j", 1, "n"), ["x"], "t", {})


def test_scan_table_still_matches():
    # `_check_scan_table` runs at import time; a fresh interpreter proves the enum change did not break it
    import subprocess
    import sys
    out = subprocess.run([sys.executable, "-c", "import hera.dhca.protocol"], capture_output=True,
                         env={**os.environ, "PYTHONPATH": str(__import__("pathlib").Path(P.__file__).parents[2])})
    assert out.returncode == 0, out.stderr
