"""GATEWAY-PROXY-1: a model URL that `urlsplit` rejects, sent with HERA_HTTPS_PROXY set.

`add_destination` checks only the `http://` prefix and loopback, so a remote URL such as
`https://[::1/v1` (an unbalanced IPv6 bracket) is accepted, and `send` writes its "sent" row
before `_post` builds the urllib `Request` (whose `request_host` runs `urlparse`) and runs
`remote_proxy_for`; both call `urlsplit` on the URL. Its `ValueError` must end in a
`SendResult`, as every other transport failure does, so that the row has a result beside it.
The proxy is the scenario the R7-A integration review reported (RUST-SESSION-HANDOVER.md);
`Request` raises without it too. The same path was refuted as GATEWAY-3 (nothing is
transmitted). Keys and hosts are invented; nothing here opens a socket.
"""
import json

import pytest

from hera.privacy import translog
from hera.privacy.gateway import Destination, Gateway, Segment
from hera.privacy.grants import GrantStore
from hera.privacy.labels import LabelStore, label_bytes
from hera.privacy.policy import Policy
from hera.types import RepoClass

KEY = "Bearer invented-proxy-url-key-5b20"
POLICY = Policy(repos={"pub": (None, RepoClass.PUBLIC)})


@pytest.fixture(autouse=True)
def python_transport_and_proxy(monkeypatch):
    monkeypatch.setenv("HERA_GATEWAY", "python")
    monkeypatch.delenv("HERA_GATEWAY_BIN", raising=False)
    monkeypatch.setenv("HERA_HTTPS_PROXY", "http://127.0.0.1:9")


def rows(conn) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT * FROM transmissions ORDER BY seq")]


@pytest.mark.xfail(strict=True, reason="OPEN BUG GATEWAY-PROXY-1: a model URL urlsplit rejects gets a "
                   "sent row, then ValueError escapes Gateway._post (urllib's Request, then "
                   "remote_proxy_for), with or without HERA_HTTPS_PROXY")
def test_a_url_urlsplit_rejects_under_a_proxy_ends_in_a_result_beside_its_row(conn):
    bad = Destination("bad", "https://[::1/v1", {"Authorization": KEY})
    gw = Gateway(conn, LabelStore(conn), GrantStore(conn), {"bad": bad}, clock=lambda: 1000.0,
                 timeout=5)
    assert gw.native is None                                  # HERA_GATEWAY=python
    label_bytes(gw.labels, POLICY, artefact_id="a", repo_id="pub", data=b"hello")
    r = gw.send("bad", [Segment("a", b"hello")], purpose="p", task_id="t1")
    assert not r.sent and r.may_have_arrived is False         # no byte left this machine
    row, = rows(conn)
    if row["decision"] == "sent":                             # allowed, then the transport failed
        assert r.transport_error and r.reason.startswith("transport error")
    else:                                                     # or refused before the "sent" row
        assert (row["decision"], row["reason"]) == ("blocked", r.reason) and not r.transport_error
    assert json.loads(row["scanner_json"])["transport"] == "python"
    assert translog.verify(conn) == (True, None)
    assert "invented-proxy-url-key" not in json.dumps(rows(conn))
