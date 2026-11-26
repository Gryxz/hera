"""Session B #57: one connection may hold the single-threaded worker listener for at most
`request_timeout_s` in all, not per receive. A peer that drips one header byte at a time is cut off
at the deadline, and the next caller is served (the pairing path needs no client certificate, so
this matters most there)."""
import threading
import time

import pytest

from hera.dhca import protocol as P
from hera.worker import server as S

from test_gateway_worker import certs  # noqa: F401
from test_pairing import m  # noqa: F401
from test_pairing import handled
from test_worker_server import PROBE, WID, config, http_bytes, raw_post, tls_connect


def drip(port, cert=None, every=0.2, for_s=8.0):
    """Send a request line, then one header byte every `every` seconds, until the listener closes."""
    s = tls_connect(port, cert)
    try:
        s.sendall(b"POST /v1/dhca HTTP/1.1\r\nX: ")
        end = time.monotonic() + for_s
        while time.monotonic() < end:
            try:
                s.sendall(b"a")
            except OSError:
                return
            time.sleep(every)
    finally:
        s.close()


def held_for(srv, cert=None):
    """Seconds until the listener closed the dripping connection (None if it never did)."""
    done = handled(srv)
    t = threading.Thread(target=drip, args=(srv.address[1], cert), daemon=True)
    start = time.monotonic()
    t.start()
    if not done.wait(6.0):
        return None
    return time.monotonic() - start


def test_a_dripping_pinned_peer_is_cut_off_at_the_deadline(tmp_path, certs):  # noqa: F811
    srv = S.WorkerServer(config(tmp_path, certs, request_timeout_s=1.0)).start()
    try:
        took = held_for(srv, certs["coordinator"])
        assert took is not None and took < 3.0
        status, body = raw_post(srv.address[1], http_bytes(PROBE), certs["coordinator"])
        assert status == 200
        reply, _ = P.unframe(body)
        assert isinstance(reply, P.ProbeReply) and reply.worker_id == WID
    finally:
        srv.close(wait_job_s=30)


def test_a_dripping_peer_cannot_block_pairing(m):  # noqa: F811
    code, line, err = m.worker_pair()
    assert code == 0, err
    srv = m.start(request_timeout_s=1.0)
    took = held_for(srv)                                  # no client certificate on the pairing path
    assert took is not None and took < 3.0
    code, out, err = m.pair(line)
    assert code == 0, err
    assert "paired with worker pc-1" in out and srv.paired
