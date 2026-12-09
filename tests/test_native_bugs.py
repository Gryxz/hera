"""Open bugs of the native transport (`privacy/native.py`) from review R4 (RUST-SESSION-HANDOVER.md,
"Unresolved review findings", R4 (a) to (c)).

The tests drive stand-ins for the `hera-gateway` child (tests/fixtures/fake_gateway_child.py), which
never touch a network. Where a bug is a difference from the Python transport of `gateway.py`, the
same send also goes through that transport, to a local server on 127.0.0.1. Keys and hosts are
invented.
"""
import json
import os
import stat
import sys
import threading
import time
from pathlib import Path

import pytest

from fixtures.native_servers import Server
from hera.privacy import native, translog
from hera.privacy.gateway import TOOL_TIMEOUT, Destination, Gateway, Segment
from hera.privacy.grants import GrantStore
from hera.privacy.labels import LabelStore
from hera.store import db

FIXTURES = Path(__file__).resolve().parent / "fixtures"
FAKE = FIXTURES / "fake_gateway_child.py"
STALLING = FIXTURES / "stalling_gateway_child.py"
MODEL_KEY = "Bearer invented-native-bugs-key-7c31"
MODEL_URL = "http://127.0.0.1:9/v1/chat"           # the fake child never connects anywhere


@pytest.fixture(autouse=True)
def python_selected(monkeypatch):
    """Gateways are built under HERA_GATEWAY=python with no binary or proxy set, so construction
    attaches no transport; a test attaches the child's itself. No shared child outlives a test."""
    for name in ("HERA_GATEWAY_BIN", "HERA_HTTPS_PROXY", "FAKE_GATEWAY_SCRIPT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HERA_GATEWAY", "python")
    yield
    native.shutdown()


@pytest.fixture
def clients():
    """`make(tmp_path, child=FAKE, **script)`: a client of the fake child `child` running `script`,
    and its log."""
    made = []

    def make(tmp_path, child=FAKE, **script):
        log, path = tmp_path / "fake-log.jsonl", tmp_path / "fake-script.json"
        path.write_text(json.dumps({"log": str(log), **script}))
        client = native.Client([sys.executable, str(child)], extra_env={"FAKE_GATEWAY_SCRIPT": str(path)})
        made.append(client)
        return client, log
    yield make
    for client in made:
        client.close()


@pytest.fixture
def server():
    srv = Server()                      # plain HTTP on 127.0.0.1; answers 200 with b"ok"
    yield srv
    srv.close()


def frames_of(log: Path, kind: str) -> list[dict]:
    lines = log.read_text().splitlines() if log.exists() else []
    return [e for e in map(json.loads, lines) if e["header"]["type"] == kind]


def model_gateway(conn, url: str, timeout_s: float = 2) -> Gateway:
    dest = Destination("prov", url, {"Authorization": MODEL_KEY}, local=True, timeout_s=timeout_s)
    return Gateway(conn, LabelStore(conn), GrantStore(conn), {"prov": dest}, scanners=[lambda d: []],
                   clock=lambda: 1000.0, monotonic=lambda: 100.0, timeout=5)


def send_model(gw):
    return gw.send("prov", [Segment("m", b"model payload")], purpose="p", task_id="t1")


def rows(conn) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT * FROM transmissions ORDER BY seq")]


def without_transport(written: list[dict], transport: str) -> list[dict]:
    """`written` as the log would hold it without the `transport` key of `scanner_json` (R7-A).
    Each row must name `transport` and the chain must verify as written; the hashes are then
    recomputed without the key, so a comparison still covers every other field."""
    bare_rows, prev, bare_prev = [], translog.GENESIS, translog.GENESIS
    for row in written:
        assert (row["prev_hash"], row["this_hash"]) == (prev, translog._digest(prev, row))
        prev = row["this_hash"]
        scanner = json.loads(row["scanner_json"])
        assert scanner.pop("transport", None) == transport
        bare = {**row, "scanner_json": json.dumps(scanner, sort_keys=True), "prev_hash": bare_prev}
        bare["this_hash"] = bare_prev = translog._digest(bare_prev, bare)
        bare_rows.append(bare)
    return bare_rows


# ==== NATIVE-1: a tab, CR or LF in a model URL =================================================
# `urlsplit` removes every tab, CR and LF from a URL (Python 3.9.5 and later), and native.py reads
# model URLs with it. urllib reads the URL as it is (`unwrap`, fragment dropped, `_splittype`,
# `_splithost`), and http.client then refuses a control character in the host or the request
# target before it connects. Each URL below is a loopback model URL with `{c}` replaced by one of
# the three; the reason is the Python transport's result ("" for a delivered send). Fixed by
# `native._urllib_refusal`, which refuses each of them as urllib does.
INVALID_URL, VALUE_ERROR, URL_ERROR = ("transport error: InvalidURL", "transport error: ValueError",
                                      "transport error: URLError")
URLS = {
    "path": ("http://127.0.0.1:{port}/v1/ch{c}at", INVALID_URL),               # `_validate_path`
    "query": ("http://127.0.0.1:{port}/v1/chat?a{c}=1", INVALID_URL),
    "host": ("http://127.0.0{c}.1:{port}/v1/chat", INVALID_URL),               # `_validate_host`
    "inside the port": ("http://127.0.0.1:{p1}{c}{p2}/v1/chat", INVALID_URL),  # nonnumeric port
    # `int` takes the port with the tab, CR or LF; the `Host` header keeps it, and http.client
    # refuses a header value with a bare CR or LF
    "after the port": ("http://127.0.0.1:{port}{c}/v1/chat", {"\t": "", "\r": VALUE_ERROR,
                                                              "\n": VALUE_ERROR}),
    "scheme": ("ht{c}tp://127.0.0.1:{port}/v1/chat", URL_ERROR),               # unknown url type
    "after the scheme": ("http:/{c}/127.0.0.1:{port}/v1/chat", URL_ERROR),     # no host given
    "fragment": ("http://127.0.0.1:{port}/v1/chat#a{c}b", ""),                 # never sent
    "start": ("{c}http://127.0.0.1:{port}/v1/chat", ""),                       # `unwrap` strips it
    "end": ("http://127.0.0.1:{port}/v1/chat{c}", ""),
}
CHARS = {"tab": "\t", "CR": "\r", "LF": "\n"}


def url_cases():
    for where, (template, reasons) in URLS.items():
        for name, char in CHARS.items():
            reason = reasons[char] if isinstance(reasons, dict) else reasons
            yield pytest.param(template, char, reason, id=f"{where}-{name}")


@pytest.mark.parametrize("template, char, python_reason", list(url_cases()))
def test_a_model_url_with_a_tab_cr_or_lf_gives_the_python_result(tmp_path, clients, server, template,
                                                                  char, python_reason):
    port = str(server.port)
    url = template.format(c=char, port=port, p1=port[:2], p2=port[2:])
    py_conn, rust_conn = db.connect(":memory:"), db.connect(":memory:")
    py = send_model(model_gateway(py_conn, url))
    received, _ = server.take()
    client, log = clients(tmp_path, replies={"exchange": [{"status": 200, "body": "ok"}]})
    gw = model_gateway(rust_conn, url)
    native.NativeTransport(client).attach(gw)
    rust = send_model(gw)
    assert (py.sent, py.reason) == (not python_reason, python_reason)
    assert rust == py
    assert without_transport(rows(rust_conn), "rust") == without_transport(rows(py_conn), "python")
    assert [e["header"]["target"] for e in frames_of(log, "exchange")] == [r.target for r in received]


# ==== NATIVE-2: a send held past its deadline ==================================================
# A send must end within its destination's deadline (`timeout_s`, here 0.5 s) plus the reply grace
# (`REPLY_GRACE_S`, here 0.2 s). BOUND_S adds room for a slow machine; STALL_S is how long the
# child reads nothing, well past BOUND_S, after which the child goes on and the send completes.
# Fixed by a bounded `_Child.write` and a bounded wait for the client lock in `Client._request`.
BOUND_S, STALL_S = 3.0, 6.0


def send_in_thread(client, data: bytes) -> tuple[threading.Thread, list]:
    """Send `data` to a model through `client`, on a thread of its own. The gateway is built on
    that thread too: a SQLite connection may only be used on the thread that opened it."""
    results: list = []

    def send() -> None:
        gw = model_gateway(db.connect(":memory:"), MODEL_URL, timeout_s=0.5)
        native.NativeTransport(client).attach(gw)
        results.append(gw.send("prov", [Segment("m", data)], purpose="p", task_id="t1"))
    thread = threading.Thread(target=send, daemon=True)
    thread.start()
    return thread, results


def test_a_child_that_stops_reading_cannot_hold_a_send_past_its_deadline(tmp_path, clients,
                                                                         monkeypatch):
    monkeypatch.setattr(native, "REPLY_GRACE_S", 0.2)
    client, log = clients(tmp_path, child=STALLING,
                          stop_reading={"after": "configure", "seconds": STALL_S},
                          replies={"exchange": [{"status": 200, "body": "ok"}]})
    client.start()
    stalled = client._child
    sending, results = send_in_thread(client, b"x" * (1 << 20))     # far more than a pipe buffer holds
    try:
        sending.join(BOUND_S)
        assert not sending.is_alive(), "the send still writes to a child that reads nothing"
        r, = results
        assert (r.sent, r.reason, r.transport_error, r.may_have_arrived) == (
            False, "transport error: NativeGatewayError", True, False)
        assert stalled.process.poll() is not None               # the stalled child was killed
        assert frames_of(log, "exchange") == []
    finally:
        sending.join(STALL_S + 30)


def test_a_send_waits_for_a_busy_client_only_until_its_deadline(tmp_path, clients, monkeypatch):
    monkeypatch.setattr(native, "REPLY_GRACE_S", 0.2)
    client, log = clients(tmp_path, replies={"exchange": [{"status": 200, "body": "ok"}]})
    busy, done = threading.Event(), threading.Event()

    def hold() -> None:             # another call, as a tool call holds the client from connect to close
        if client.acquire(5):
            busy.set()
            done.wait(STALL_S + 30)
            client.release()
    holder = threading.Thread(target=hold, daemon=True)
    holder.start()
    assert busy.wait(10)
    sending, results = send_in_thread(client, b"model payload")
    try:
        sending.join(BOUND_S)
        assert not sending.is_alive(), "the send still waits for the client"
        r, = results
        assert (r.sent, r.reason, r.transport_error, r.may_have_arrived) == (False, TOOL_TIMEOUT, True, False)
        assert frames_of(log, "exchange") == []
    finally:
        done.set()
        holder.join(30)
        sending.join(30)


# ==== NATIVE-3: a failed hello kept for the life of the process ================================
# Fixed: `shared_client` keeps only `NativeGatewayRefused` (another protocol, a test build).
posix_only = pytest.mark.skipif(os.name == "nt", reason="the fake binary is a shell script")


@pytest.fixture
def fake_binary(tmp_path, monkeypatch):
    """`make(**script)`: an executable `hera-gateway` that runs the fake child with `script`, set
    as HERA_GATEWAY_BIN, as `select` finds a real one. Returns the child's log."""
    def make(**script) -> Path:
        log, path = tmp_path / "fake-log.jsonl", tmp_path / "fake-script.json"
        path.write_text(json.dumps({"log": str(log), **script}))
        binary = tmp_path / "hera-gateway"
        binary.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE}"\n')
        binary.chmod(binary.stat().st_mode | stat.S_IXUSR)
        monkeypatch.setenv("FAKE_GATEWAY_SCRIPT", str(path))
        monkeypatch.setenv("HERA_GATEWAY_BIN", str(binary))
        return log
    return make


@posix_only
@pytest.mark.parametrize("mode", ["auto", "rust"])
def test_a_binary_that_failed_hello_once_is_used_by_a_later_gateway(fake_binary, monkeypatch, mode):
    log = fake_binary(crash=[{"spawn": 1, "on": "hello", "when": "before_reply"}],
                      replies={"exchange": [{"status": 200, "body": "ok"}]})
    monkeypatch.setenv("HERA_GATEWAY", mode)
    first = model_gateway(db.connect(":memory:"), MODEL_URL)      # the first child dies in hello
    if mode == "auto":
        assert first.native is None                               # the Python transport
    else:                                                         # refused, never Python
        assert first.native.client is None
        assert send_model(first).reason == "transport error: NativeGatewayUnavailable"
    conn = db.connect(":memory:")
    later = model_gateway(conn, MODEL_URL)
    assert later.native is not None and later.native.client is not None
    r = send_model(later)
    assert (r.sent, r.status, r.body) == (True, 200, b"ok")
    assert json.loads(rows(conn)[-1]["scanner_json"])["transport"] == "rust"
    assert [e["spawn"] for e in frames_of(log, "exchange")] == [2]


@posix_only
@pytest.mark.parametrize("mode", ["auto", "rust"])
@pytest.mark.parametrize("script", [
    {"proto": 2}, {"features": ["test-seams"]},
    # How the Rust child answers a hello of a protocol it does not speak (hera-gateway session.rs)
    {"raw_reply": {"hello": {"type": "fatal", "code": "unsupported_proto"}}},
], ids=["another protocol", "a test build", "unsupported_proto"])
def test_a_binary_refused_for_what_it_is_stays_refused(fake_binary, monkeypatch, mode, script):
    log = fake_binary(**script)
    monkeypatch.setenv("HERA_GATEWAY", mode)
    gateways = [model_gateway(db.connect(":memory:"), MODEL_URL) for _ in range(2)]
    assert len(frames_of(log, "hello")) == 1                      # never started again
    for gw in gateways:
        if mode == "auto":
            assert gw.native is None
        else:                                                     # refused, never Python
            assert gw.native.client is None
            assert send_model(gw).reason == "transport error: NativeGatewayUnavailable"


# ==== NATIVE-5: the wait for the client and the exchange share one deadline =====================
# A model send's budget is its destination's deadline plus the reply grace (`REPLY_GRACE_S`), here
# 2 s + 0.5 s, from the moment it asks for the client, however that time is split between waiting
# for another call to let go of the client and the exchange itself. Another call holds the client
# for HELD_S, and the child never answers the exchange. Before NATIVE-5 the wait and the exchange
# each had the whole budget, so the send took HELD_S + 2.5 s = 4 s. BUDGET_SLACK_S is room for a
# slow machine; the bound it gives, 3.5 s, is well under twice the budget.
DEADLINE_S, GRACE_S, HELD_S, BUDGET_SLACK_S = 2.0, 0.5, 1.5, 1.0


def hold_client(client, seconds: float) -> threading.Thread:
    """Another call holding `client` for `seconds`, as a tool call holds it from connect to close.
    Returns once it holds the client."""
    busy = threading.Event()

    def hold() -> None:
        if client.acquire(5):
            busy.set()
            time.sleep(seconds)
            client.release()
    holder = threading.Thread(target=hold, daemon=True)
    holder.start()
    assert busy.wait(10)
    return holder


def send_with_deadline(client, deadline_s: float) -> tuple[threading.Thread, list]:
    """`send_in_thread` for a model destination whose deadline is `deadline_s`."""
    results: list = []

    def send() -> None:
        gw = model_gateway(db.connect(":memory:"), MODEL_URL, timeout_s=deadline_s)
        native.NativeTransport(client).attach(gw)
        results.append(gw.send("prov", [Segment("m", b"model payload")], purpose="p", task_id="t1"))
    thread = threading.Thread(target=send, daemon=True)
    thread.start()
    return thread, results


def test_the_wait_for_a_busy_client_comes_out_of_the_send_deadline(tmp_path, clients, monkeypatch):
    monkeypatch.setattr(native, "REPLY_GRACE_S", GRACE_S)
    client, log = clients(tmp_path, silent=["exchange"])
    client.start()
    holder = hold_client(client, HELD_S)
    started = time.monotonic()
    sending, results = send_with_deadline(client, DEADLINE_S)
    try:
        sending.join(DEADLINE_S + GRACE_S + BUDGET_SLACK_S)
        running = time.monotonic() - started
        assert not sending.is_alive(), f"the send still runs {running:.1f} s after it began"
        r, = results
        assert (r.sent, r.reason, r.transport_error, r.may_have_arrived) == (
            False, "transport error: NativeGatewayError", True, True)
        exchange, = frames_of(log, "exchange")
        # the child is given what was left of the deadline after the wait (about 0.5 s), not all of it
        assert exchange["header"]["deadline_ms"] <= (DEADLINE_S - HELD_S / 2) * 1000
    finally:
        holder.join(30)
        sending.join(30)


def test_a_send_whose_deadline_passed_while_it_waited_sends_nothing(tmp_path, clients, monkeypatch):
    # a 0.5 s deadline and a 1 s grace: the client is busy for 1 s, past the deadline but within the
    # budget, so the old code still sent the request after the wait (and got "ok")
    monkeypatch.setattr(native, "REPLY_GRACE_S", 1.0)
    client, log = clients(tmp_path, replies={"exchange": [{"status": 200, "body": "ok"}]})
    client.start()
    holder = hold_client(client, 1.0)
    sending, results = send_with_deadline(client, 0.5)
    try:
        sending.join(1.5 + BUDGET_SLACK_S)
        assert not sending.is_alive()
        r, = results
        assert (r.sent, r.reason, r.transport_error, r.may_have_arrived) == (False, TOOL_TIMEOUT, True, False)
        assert frames_of(log, "exchange") == []
    finally:
        holder.join(30)
        sending.join(30)


def test_starting_the_child_does_not_count_against_the_send_deadline(tmp_path, clients, monkeypatch):
    # the send starts the child itself, and its hello takes 1 s, twice the send's whole budget; start-up
    # has bounds of its own (HELLO_TIMEOUT_S), so the exchange still gets the deadline
    monkeypatch.setattr(native, "REPLY_GRACE_S", 0.2)
    hello = native.Client._hello

    def slow_hello(self, child) -> None:
        time.sleep(1.0)
        hello(self, child)
    monkeypatch.setattr(native.Client, "_hello", slow_hello)
    client, log = clients(tmp_path, replies={"exchange": [{"status": 200, "body": "ok"}]})
    sending, results = send_with_deadline(client, 0.3)
    sending.join(30)
    r, = results
    assert (r.sent, r.status, r.body) == (True, 200, b"ok")
    exchange, = frames_of(log, "exchange")
    assert exchange["header"]["deadline_ms"] >= 200


def test_a_resolve_shares_its_deadline_with_the_wait_for_the_client(tmp_path, clients, monkeypatch):
    monkeypatch.setattr(native, "RESOLVE_TIMEOUT_S", DEADLINE_S)
    client, log = clients(tmp_path, silent=["resolve"])
    client.start()
    wanted = native.child_destinations(model_gateway(db.connect(":memory:"), MODEL_URL))
    holder = hold_client(client, HELD_S)
    started = time.monotonic()
    try:
        with pytest.raises(native.NativeGatewayError):
            client.resolve(wanted, "prov")
        assert time.monotonic() - started <= DEADLINE_S + BUDGET_SLACK_S   # it took 3.5 s before NATIVE-5
        assert len(frames_of(log, "resolve")) == 1
    finally:
        holder.join(30)
