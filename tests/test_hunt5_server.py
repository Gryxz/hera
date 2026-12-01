"""Bug hunt over hera/worker/server.py. Each test states the correct behaviour and fails today."""
import hashlib
import os
import threading
import time

import pytest

from hera.dhca import protocol as P
from hera.inference import MAX_SPEC_BYTES
from hera.worker import server as S

from test_worker_server import call, make_service, offer


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERA_HOME", str(tmp_path / "hera-home"))


def test_upload_resumes_after_a_crash_between_last_slice_and_adoption(tmp_path):
    svc = make_service(tmp_path)
    data = b"a" * P.SLICE_BYTES                       # size is a whole number of slices
    h = hashlib.sha256(data).hexdigest()
    # on disk after: last slice written and fsynced, process killed before adopt_part
    (svc.store.tmp_dir / f"{h}.part").write_bytes(data)
    svc = make_service(tmp_path)                      # restart
    reply, _ = call(svc, P.BlobHasRequest(hash=h))
    # either adopted, or a resume point below the size (dhca.transfer refuses committed >= size)
    assert reply.present or reply.committed < len(data), reply


def test_offer_with_a_deeply_nested_job_spec_is_refused_not_raised(tmp_path):
    svc = make_service(tmp_path)
    depth = min(500_000, MAX_SPEC_BYTES // 2)
    spec = svc.store.put(b"[" * depth + b"]" * depth)
    reply, _ = call(svc, offer(spec=spec))
    assert (reply.status, reply.reason) == ("refused", "unsupported")


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs mkfifo")
def test_a_fifo_at_the_pairing_file_does_not_hang_the_listener(tmp_path):
    path = tmp_path / "worker-pairing.json"
    os.mkfifo(path, 0o600)
    pairing = S._Pairing.__new__(S._Pairing)          # tick needs no certificates for this path
    pairing.cfg = type("Cfg", (), {"pairing_file": str(path)})()
    pairing.clock, pairing.lease_held, pairing.state = time.time, lambda: False, None
    t = threading.Thread(target=pairing.tick, daemon=True)
    t.start()
    t.join(3)
    hung = t.is_alive()
    if hung:                                          # release the blocked open
        os.close(os.open(path, os.O_WRONLY | os.O_NONBLOCK))
        t.join(3)
    assert not hung, "tick() blocked in os.open on a FIFO; serve_forever would stop accepting"
