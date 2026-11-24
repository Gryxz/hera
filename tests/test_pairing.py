"""R9.3: `hera worker pair` (on the worker) and `hera pair NAME '<line>'` (on the coordinator).

Real certificates made with the `openssl` command (skipped where it is absent), a real worker listener
in this process on 127.0.0.1, and the coordinator reaching it through the gateway's existing
`worker_connector` / `resolver` test seams (`cli._WORKER_SEAMS`): the pasted line names an invented
LAN host, never loopback. The worker and the coordinator each get their own HERA_HOME. Codes,
names and addresses are invented."""
import base64
import json
import os
import re
import shutil
import sqlite3
import ssl
import subprocess
import threading
import time
from pathlib import Path

import pytest

from hera import certs, cli, paths
from hera.dhca import pairing as PR
from hera.dhca import protocol as P
from hera.privacy import gateway as G
from hera.privacy.grants import GrantStore
from hera.privacy.labels import LabelStore, content_hash
from hera.privacy.scanners import BLOCKING, default_scanners
from hera.store import db
from hera.types import Label, RepoClass
from hera.worker import server as S

from test_worker_server import http_bytes, read_response, tls_connect

pytestmark = pytest.mark.skipif(shutil.which("openssl") is None, reason="needs the openssl command")

HOST = "pc-1.lan.invented"
LAN = "192.168.50.20"
WID = "pc-1"


class Clock:
    def __init__(self):
        self.t = time.time()

    def __call__(self):
        return self.t


class Machines:
    """Two HERA homes in one process: `worker()` and `coordinator()` switch HERA_HOME."""

    def __init__(self, tmp_path, monkeypatch, capsys):
        self.tmp, self.mp, self.capsys = tmp_path, monkeypatch, capsys
        self.worker_home, self.coord_home = tmp_path / "worker-home", tmp_path / "coord-home"
        self.srv = None
        self.connects = []
        self.clock = Clock()
        for home in (self.worker_home, self.coord_home):
            self.mp.setenv("HERA_HOME", str(home))
            paths.ensure_layout()
            assert cli.main(["init"]) == 0
        self.capsys.readouterr()

        def connector(address, port, host, timeout, context):
            self.connects.append((address, port, host))
            return G._WorkerConnection("127.0.0.1", self.srv.address[1], host, timeout, context)
        self.resolved = [LAN]
        self.mp.setattr(cli, "_WORKER_SEAMS", {"resolver": lambda h, p: list(self.resolved),
                                               "worker_connector": connector})

    def worker(self):
        self.mp.setenv("HERA_HOME", str(self.worker_home))

    def coordinator(self, home=None):
        self.mp.setenv("HERA_HOME", str(home or self.coord_home))

    def run(self, *args):
        code = cli.main(list(args))
        out = self.capsys.readouterr()
        return code, out.out, out.err

    def worker_pair(self, *extra, address=HOST):
        self.worker()
        args = ["worker", "pair", *extra] + (["--address", address] if address is not None else [])
        code, out, err = self.run(*args)
        return code, (out.strip().splitlines()[-1] if out.strip() else ""), err

    def config(self, **kw):
        h = self.worker_home
        base = dict(worker_id=WID, host="127.0.0.1", port=0, cert_file=str(h / "certs" / "worker.crt"),
                    key_file=str(h / "certs" / "worker.key"), coordinator_cert=str(h / "paired-coordinator.crt"),
                    coordinator_pin="", pairing_file=str(h / "worker-pairing.json"),
                    store_root=str(h / "worker-store"), workspace_root=str(h / "worker-ws"), mechanism="none",
                    allow_unsandboxed=True, handshake_timeout_s=5.0, request_timeout_s=5.0)
        base.update(kw)
        return S.WorkerConfig(**base)

    def start(self, **kw):
        self.srv = S.WorkerServer(self.config(**kw), pair_clock=self.clock).start()
        return self.srv

    def pair(self, line, name=WID, home=None):
        self.coordinator(home)
        return self.run("pair", name, line)

    def rows(self, sql, home=None):
        c = sqlite3.connect((home or self.coord_home) / "state.sqlite")
        try:
            return c.execute(sql).fetchall()
        finally:
            c.close()

    def close(self):
        if self.srv is not None:
            self.srv.close()


@pytest.fixture
def m(tmp_path, monkeypatch, capsys):
    machines = Machines(tmp_path, monkeypatch, capsys)
    yield machines
    machines.close()


def handled(srv):
    """An event set when the listener has closed its next connection (it is single-threaded)."""
    done = threading.Event()
    orig = srv.server.close_request

    def close_request(request):
        orig(request)
        done.set()
    srv.server.close_request = close_request
    return done


def with_code(line, code):
    return re.sub(r"code=\S+", f"code={code}", line)


def other_code(line):
    good = PR.parse_line(line).code
    return next(c for c in ("0000-0000-0000-0000", "1111-1111-1111-1111") if c != good)


# ================================================================ the happy path

def test_happy_path_then_a_pinned_mtls_call(m):
    code, line, err = m.worker_pair()
    assert code == 0, err
    parsed = PR.parse_line(line)
    assert (parsed.host, parsed.port) == (HOST, 8443)
    assert parsed.fingerprint == certs.fingerprint(m.worker_home / "certs" / "worker.crt")
    assert os.stat(m.worker_home / "certs" / "worker.key").st_mode & 0o777 == 0o600
    arm = (m.worker_home / "worker-pairing.json").read_bytes()
    assert parsed.code.encode() not in arm and PR.code_hash(parsed.code).encode() in arm   # only the hash at rest
    srv = m.start()
    assert srv.server.pairing.armed() and not srv.paired
    assert not (m.worker_home / "worker-pairing.json").exists()                           # taken once

    code, out, err = m.pair(line)
    assert code == 0, err
    assert "paired with worker pc-1" in out
    assert m.connects == [(LAN, 8443, HOST)]
    url = "https://pc-1.lan.invented:8443/v1/dhca"
    assert m.rows("SELECT worker_id, endpoint_url, cert_fingerprint, allowed_labels_json, enabled FROM workers") == [
        (WID, url, parsed.fingerprint, '["public"]', 1)]
    coord_crt = m.coord_home / "certs" / "coordinator.crt"
    assert os.stat(m.coord_home / "certs" / "coordinator.key").st_mode & 0o777 == 0o600
    assert (m.worker_home / "paired-coordinator.crt").read_text() == coord_crt.read_text()
    assert srv.paired and srv.server.pin == certs.fingerprint(coord_crt) and not srv.server.pairing.armed()

    code, out, err = m.run("worker", "probe", WID)                  # normal pinned mutual TLS from now on
    assert code == 0, err
    assert "worker pc-1 answered" in out
    assert m.rows("SELECT destination, purpose, decision FROM transmissions") == [
        (WID, "dhca:pair", "sent"), (WID, "dhca:probe", "sent")]


def test_a_restarted_worker_keeps_the_pairing(m):
    _, line, _ = m.worker_pair()
    m.start()
    assert m.pair(line)[0] == 0
    m.srv.close()
    m.srv = S.WorkerServer(m.config())                                # pin read from the stored certificate
    m.srv.start()
    assert m.srv.paired and not m.srv.server.pairing.armed()
    m.coordinator()
    assert m.run("worker", "probe", WID)[0] == 0


# ================================================================ fingerprint checked before any byte

def test_a_wrong_fingerprint_sends_zero_application_bytes(m, tmp_path):
    _, line, _ = m.worker_pair()
    srv = m.start()
    _, other_crt = certs.make_keypair("other", tmp_path / "elsewhere")
    wrong = re.sub(r"fingerprint=\S+", f"fingerprint={certs.fingerprint(other_crt)}", line)
    done = handled(srv)
    code, out, err = m.pair(wrong)
    assert code == 1 and "does NOT match" in err and "nothing was sent" in err
    assert done.wait(10)                                              # the listener saw the connection...
    assert m.connects == [(LAN, 8443, HOST)]
    assert srv.server.bytes_received == 0                             # ...and not one byte after the handshake
    assert srv.server.pairing.state.tries_left == PR.MAX_TRIES and srv.server.pairing.armed()
    assert not srv.paired and not (m.worker_home / "paired-coordinator.crt").exists()
    assert m.rows("SELECT decision, reason FROM transmissions") == [("blocked", G.PIN_MISMATCH)]
    assert m.rows("SELECT * FROM workers") == []
    assert m.pair(line)[0] == 0                                        # the right line still works


# ================================================================ the code: tries, expiry, burn

def test_three_wrong_codes_lock_pairing(m):
    _, line, _ = m.worker_pair()
    srv = m.start()
    bad = with_code(line, other_code(line))
    code, _, err = m.pair(bad)
    assert code == 1 and "code was wrong" in err
    assert srv.server.pairing.state.tries_left == 2
    assert m.pair(bad)[0] == 1
    code, _, err = m.pair(bad)
    assert code == 1 and "locked" in err
    assert not srv.server.pairing.armed()
    code, _, err = m.pair(line)                                       # even the right code is dead now
    assert code == 1 and "not reached" in err
    assert not srv.paired and m.rows("SELECT * FROM workers") == []
    assert not (m.worker_home / "paired-coordinator.crt").exists()


def test_the_code_expires_after_ten_minutes(m):
    _, line, _ = m.worker_pair()
    srv = m.start()
    m.clock.t += PR.TTL_S + 1
    code, _, err = m.pair(line)
    assert code == 1 and "not reached" in err
    assert not srv.server.pairing.armed() and not srv.paired


def test_pairing_state_is_pure_and_ends_at_its_deadline():
    code = "7K4Q-9XM2-PD8F-3WTH"
    st = PR.PairingState(PR.code_hash(code), 1000)
    assert st.is_open(999.9)
    assert st.attempt(code.lower(), 999.9) == "paired"
    assert st.attempt(code, 999.9) == "closed"                        # burned
    st = PR.PairingState(PR.code_hash(code), 1000)
    assert st.attempt(code, 1000) == "expired" and not st.is_open(0)
    st = PR.PairingState(PR.code_hash(code), 1000)
    assert [st.attempt("0000-0000-0000-0000", 1) for _ in range(4)] == ["wrong_code", "wrong_code", "locked",
                                                                        "locked"]
    assert st.attempt(code, 1) == "locked"


def test_the_arm_file_refuses_an_expired_or_overlong_code():
    fp, h = "ab" * 32, PR.code_hash("7K4Q-9XM2-PD8F-3WTH")
    assert PR.decode_arm(PR.encode_arm(h, 1600, fp), 1000) == (h, 1600, fp)
    with pytest.raises(PR.PairingError, match="expired"):
        PR.decode_arm(PR.encode_arm(h, 1600, fp), 1600)
    with pytest.raises(PR.PairingError, match="longer"):
        PR.decode_arm(PR.encode_arm(h, 1000 + PR.TTL_S + 61, fp), 1000)
    for bad in (b"", b"{}", PR.encode_arm(h, 1600, fp) + b" ", PR.encode_arm(h, 1600, fp).replace(b'"v":1', b'"v":true')):
        with pytest.raises(PR.PairingError):
            PR.decode_arm(bad, 1000)


def test_the_code_burns_on_success_so_a_replay_fails(m, tmp_path):
    _, line, _ = m.worker_pair()
    srv = m.start()
    assert m.pair(line)[0] == 0
    pin = srv.server.pin
    code, _, err = m.pair(line, name="pc-2")                          # same coordinator, same line again
    assert code == 1 and "not understood" in err                     # a pinned call now: the codec refuses it
    stranger = tmp_path / "stranger-home"                            # a different coordinator replays the line
    m.mp.setenv("HERA_HOME", str(stranger))
    paths.ensure_layout()
    assert cli.main(["init"]) == 0
    code, _, err = m.pair(line, home=stranger)
    assert code == 1 and "not reached" in err                        # it cannot even finish the handshake
    assert srv.server.pin == pin
    assert (m.worker_home / "paired-coordinator.crt").read_text() == (m.coord_home / "certs" / "coordinator.crt").read_text()
    assert m.rows("SELECT worker_id FROM workers") == [(WID,)]
    assert m.rows("SELECT * FROM workers", home=stranger) == []


# ================================================================ the pasted line

def test_the_line_round_trips_and_the_code_is_80_bits():
    code = PR.new_code(lambda n: bytes(range(n)))
    assert PR.CODE_RE.fullmatch(code) and len(code.replace("-", "")) * 5 == PR.CODE_BITS
    assert PR.new_code(lambda n: b"\xff" * n) == "ZZZZ-ZZZZ-ZZZZ-ZZZZ"
    assert len({PR.new_code() for _ in range(200)}) == 200
    line = PR.format_line(HOST, 8443, "ab" * 32, code)
    p = PR.parse_line("  " + line + "\n")
    assert (p.host, p.port, p.fingerprint, p.code, p.url) == (HOST, 8443, "ab" * 32, code,
                                                              "https://pc-1.lan.invented:8443/v1/dhca")
    assert code not in repr(p)


GOOD = f"hera-pair:1 address={HOST}:8443 fingerprint={'ab' * 32} code=7K4Q-9XM2-PD8F-3WTH"


@pytest.mark.parametrize("bad", [
    "", "hera-pair:1", GOOD.replace("hera-pair:1", "hera-pair:2"), GOOD.replace(" code=", "  code="),
    GOOD + " extra", GOOD.replace("address=", "addr="), " ".join(GOOD.split(" ")[i] for i in (0, 2, 1, 3)),
    GOOD.replace(":8443", ""), GOOD.replace(":8443", ":0"), GOOD.replace(":8443", ":70000"),
    GOOD.replace(":8443", ":08443"), GOOD.replace("ab" * 32, "AB" * 32), GOOD.replace("ab" * 32, "ab" * 31),
    GOOD.replace("7K4Q", "7K4I"), GOOD.replace("7K4Q-9XM2", "7K4Q9XM2"), GOOD.replace("-3WTH", "-3WTH-0000"),
    GOOD.replace(HOST, PR.PLACEHOLDER_HOST), GOOD.replace(HOST, "[::1]"), GOOD.replace(HOST, "pc 1"),
    GOOD.replace(HOST, "pc_1.lan"), GOOD.replace(" code", "\ncode"), "'" + GOOD + "'",
    GOOD.replace(HOST, "https://" + HOST)])
def test_a_malformed_line_is_refused_before_any_connection(m, bad):
    _, line, _ = m.worker_pair()
    m.start()
    code, _, err = m.pair(bad)
    assert code == 2 and "\nerror: " in "\n" + err
    assert "7K4Q-9XM2-PD8F-3WTH" not in err                         # the error never repeats a code
    assert m.connects == [] and m.rows("SELECT * FROM transmissions") == []


def test_without_an_address_the_line_has_a_placeholder_the_coordinator_refuses(m):
    code, line, err = m.worker_pair(address=None)
    assert code == 0 and PR.PLACEHOLDER_HOST in line and "Replace" in err
    m.start()
    code, _, err = m.pair(line)
    assert code == 2 and "replace" in err.lower() and m.connects == []
    assert m.pair(line.replace(PR.PLACEHOLDER_HOST, HOST))[0] == 0   # edited by the owner: it works


# ================================================================ never loopback

@pytest.mark.parametrize("address", ["127.0.0.1", "localhost", "LOCALHOST", "x.localhost", "0.0.0.0", "127.8.9.1",
                                     "::1", "224.0.0.1"])
def test_loopback_is_refused_as_an_address(m, address):
    code, line, err = m.worker_pair(address=address)
    assert code == 2 and line == "" and not (m.worker_home / "worker-pairing.json").exists()
    code, _, err = m.pair(GOOD.replace(HOST, address))
    assert code == 2 and m.connects == []


def test_a_name_that_resolves_to_loopback_is_refused_by_the_gateway(m):
    _, line, _ = m.worker_pair()
    m.start()
    m.resolved = ["127.0.0.1"]
    code, _, err = m.pair(line)
    assert code == 1 and "local address" in err and m.connects == []


# ================================================================ secrets: the key and the code

def every_file(*roots):
    for root in roots:
        for p in Path(root).rglob("*"):
            if p.is_file():
                yield p, p.read_bytes()


def test_the_private_key_is_never_sent_and_the_code_never_logged(m):
    _, line, _ = m.worker_pair()
    code = PR.parse_line(line).code
    srv = m.start()
    seen = []
    orig = srv.server.pair

    def recording_pair(body):
        seen.append(body)
        return orig(body)
    srv.server.pair = recording_pair
    rc, out, err = m.pair(line)
    assert rc == 0, err
    rc, pout, perr = m.run("worker", "probe", WID)
    assert rc == 0
    out_after = out + err + pout + perr + "".join(m.capsys.readouterr())   # coordinator output + listener stderr
    coord_key = (m.coord_home / "certs" / "coordinator.key").read_text()
    worker_key = (m.worker_home / "certs" / "worker.key").read_text()
    key_bodies = ["".join(k.strip().splitlines()[1:-1]) for k in (coord_key, worker_key)]
    (body,) = seen
    assert b"PRIVATE KEY" not in body and not any(kb.encode() in body.replace(b"\\n", b"") for kb in key_bodies)
    _, pem, _ = PR.decode_pair_request(body)
    assert pem == (m.coord_home / "certs" / "coordinator.crt").read_text()   # the public certificate, only
    assert code not in out_after and code.replace("-", "") not in out_after
    assert not any(kb in out_after for kb in key_bodies) and "PRIVATE KEY" not in out_after
    for path, data in every_file(m.worker_home, m.coord_home):        # logs, events, the state store, files
        assert code.encode() not in data and code.replace("-", "").encode() not in data, path
        if path.name not in ("coordinator.key", "worker.key"):
            assert not any(kb.encode() in data for kb in key_bodies), path
            assert b"PRIVATE KEY" not in data, path


# ================================================================ the pairing route grants nothing else

def raw(srv, request, cert=None):
    s = tls_connect(srv.address[1], cert)
    try:
        s.sendall(request)
        return read_response(s)
    finally:
        s.close()


def test_the_pairing_route_serves_only_the_pair_message(m):
    _, line, _ = m.worker_pair()
    srv = m.start()
    probe = P.frame(P.encode(P.ProbeRequest(worker_id=WID)))
    assert raw(srv, http_bytes(probe))[0] == 400                      # a DHCA request is not served while pairing
    assert srv.service.handled == 0
    assert raw(srv, http_bytes(b"x" * 10, length=PR.MAX_PAIR_BYTES + 1))[0] == 413
    assert raw(srv, http_bytes(b"{}\n"))[0] == 400
    assert raw(srv, http_bytes(b"", method="GET"))[0] == 501
    assert raw(srv, http_bytes(probe, path="/other"))[0] == 404
    assert srv.server.pairing.state.tries_left == PR.MAX_TRIES       # malformed messages test no code
    status, body = raw(srv, http_bytes(PR.encode_pair_request("0000-0000-0000-0000",
                                                              (m.worker_home / "certs" / "worker.crt").read_text())
                                       + b"\n"))
    assert status == 200 and PR.decode_pair_reply(body) in ("wrong_code",)
    assert not srv.paired


def test_an_unpaired_worker_without_pairing_mode_accepts_no_connection(m):
    m.worker()
    certs.make_keypair("worker", m.worker_home / "certs")
    srv = m.start()
    assert not srv.paired and not srv.server.pairing.armed()
    with pytest.raises((ssl.SSLError, OSError)):
        raw(srv, http_bytes(b"{}\n"))


def test_the_arm_file_must_be_private_and_name_this_listener(m, tmp_path):
    _, line, _ = m.worker_pair()
    arm = m.worker_home / "worker-pairing.json"
    os.chmod(arm, 0o644)
    srv = m.start()
    assert not srv.server.pairing.armed() and not arm.exists()        # refused and removed
    assert "pairing file refused" in m.capsys.readouterr().err
    _, other_crt = certs.make_keypair("other", tmp_path / "elsewhere")
    fp = certs.fingerprint(other_crt)
    fd = os.open(arm, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.write(fd, PR.encode_arm(PR.code_hash("7K4Q-9XM2-PD8F-3WTH"), int(time.time()) + 300, fp))
    os.close(fd)
    srv.server.pairing.tick()
    assert not srv.server.pairing.armed() and "different certificate" in m.capsys.readouterr().err
    target = tmp_path / "planted.json"
    target.write_bytes(b"{}")
    os.symlink(target, arm)
    srv.server.pairing.tick()
    assert not srv.server.pairing.armed() and not os.path.lexists(arm) and target.exists()
    assert m.worker_pair()[0] == 0                                    # a fresh, proper file arms it
    srv.server.pairing.tick()
    assert srv.server.pairing.armed()


def test_config_rules_for_pairing(m):
    m.worker()
    certs.make_keypair("worker", m.worker_home / "certs")
    with pytest.raises(ValueError, match="pairing_file"):
        m.config(pairing_file="")                                    # an empty pin needs pairing
    with pytest.raises(ValueError, match="leave coordinator_pin empty"):
        m.config(coordinator_pin="ab" * 32)
    ctx = S.pairing_tls_context(m.config())
    assert ctx.verify_mode == ssl.CERT_NONE and ctx.minimum_version == ssl.TLSVersion.TLSv1_3 and ctx.num_tickets == 0


# ================================================================ the gateway's typed view

def make_cert(tmp_path, subject):
    exe = shutil.which("openssl")
    key = tmp_path / "s.key"
    key.write_bytes(subprocess.run([exe, "ecparam", "-genkey", "-name", "prime256v1", "-noout"],
                                   capture_output=True, check=True).stdout)
    return subprocess.run([exe, "req", "-x509", "-new", "-sha256", "-key", str(key), "-subj", subject, "-days", "1"],
                          capture_output=True, check=True).stdout.decode()


def test_the_gateway_view_matches_the_pairing_rules(tmp_path):
    assert G._PAIR_CODE.pattern == PR.CODE_RE.pattern and G._PAIR_PEM.pattern == PR._PEM.pattern
    assert G._PAIR_MAX_DER == PR.MAX_CERT_DER
    pem = make_cert(tmp_path, "/CN=hera-coordinator")
    der = ssl.PEM_cert_to_DER_cert(pem)
    msg = PR.encode_pair_request("7K4Q-9XM2-PD8F-3WTH", pem)
    copy = G.pair_scan_copy(msg, der)
    assert copy == b'{"cert":"typed-x509-certificate","code":"typed-pair-code","kind":"pair","v":1}'
    assert [n for s in default_scanners() for n in s(msg)]           # the message as it is would be flagged
    assert G.pair_scan_copy(msg, None) == msg and G.pair_scan_copy(msg, der[:-1] + b"\x00") == msg
    obj = json.loads(msg)
    key_pem = (tmp_path / "s.key").read_text()
    for bad in (msg + b" ", msg.replace(b'"v":1', b'"v":2'),
                json.dumps({**obj, "x": 1}, sort_keys=True, separators=(",", ":")).encode(),
                json.dumps({**obj, "cert": key_pem}, sort_keys=True, separators=(",", ":")).encode(),
                json.dumps({**obj, "cert": pem + pem}, sort_keys=True, separators=(",", ":")).encode(),
                json.dumps({**obj, "code": "7k4q-9xm2-pd8f-3wth"}, sort_keys=True, separators=(",", ":")).encode(),
                json.dumps({**obj, "cert": pem.replace("\n", "\r\n")}, sort_keys=True, separators=(",", ":")).encode()):
        assert G.pair_scan_copy(bad, der) == bad                     # not exactly the pair form: scanned as is
    with pytest.raises(PR.PairingError):
        PR.encode_pair_request("7K4Q-9XM2-PD8F-3WTH", key_pem)


class _FakeWorker:
    """A connection that accepts anything and records what would be sent (gateway-level tests)."""

    def __init__(self, der, log):
        self.der, self.log, self.sock = der, log, None

    def connect(self):
        pass

    def peer_certificate(self):
        return self.der

    def request(self, method, url, body=None, headers=None):
        self.log.append(body)

    def getresponse(self):
        class R:
            status = 200

            def read(self, n=None):
                return PR.encode_pair_reply("paired")
        return R()

    def close(self):
        pass


def gateway(tmp_path, log):
    """A gateway with the default scanners and one worker destination; returns (store, gw, the
    destination's own client certificate PEM)."""
    conn = db.connect(tmp_path / "gw.sqlite")
    der = ssl.PEM_cert_to_DER_cert(make_cert(tmp_path, "/CN=hera-worker"))
    key, crt = certs.make_keypair("coordinator", tmp_path / "c")
    dest = G.Destination(WID, f"https://{HOST}:8443/v1/dhca",
                         worker=G.WorkerEndpoint(fingerprint=content_hash(der), client_cert=str(crt), client_key=str(key)))
    store = LabelStore(conn)
    gw = G.Gateway(conn, store, GrantStore(conn), {WID: dest}, scanners=default_scanners(), blocking=BLOCKING,
                   resolver=lambda h, p: [LAN], worker_connector=lambda *a: _FakeWorker(der, log))
    return store, gw, crt.read_text()


def send_pair(store, gw, msg, extra=None, aid=None, origin=(G.PAIR_ORIGIN,)):
    digest = content_hash(msg)
    aid = aid or G.PAIR_ID_PREFIX + digest
    store.put(Label(aid, RepoClass.PUBLIC, digest, (), origin))
    segs = [G.Segment(aid, msg)]
    if extra is not None:
        store.put(Label("public-extra", RepoClass.PUBLIC, content_hash(extra), (), ()))
        segs.append(G.Segment("public-extra", extra))
    return gw.send(WID, segs, purpose="dhca:pair", envelope=lambda ss: b"\n".join(x.data for x in ss) + b"\n")


def to_pem(der):
    b64 = base64.b64encode(der).decode()
    return "-----BEGIN CERTIFICATE-----\n" + "".join(b64[i:i + 64] + "\n" for i in range(0, len(b64), 64)) \
        + "-----END CERTIFICATE-----\n"


def der_tlv(tag, content):
    n = len(content)
    length = bytes([n]) if n < 0x80 else (bytes([0x81, n]) if n < 0x100 else bytes([0x82, n >> 8, n & 0xFF]))
    return bytes([tag]) + length + content


def test_only_the_destinations_own_certificate_gets_the_typed_view(tmp_path):
    log = []
    store, gw, own_pem = gateway(tmp_path, log)
    msg = PR.encode_pair_request("7K4Q-9XM2-PD8F-3WTH", own_pem)
    r = gw.send(WID, [G.Segment(*_label(store, msg))], purpose="dhca:pair", envelope=PR.envelope)
    assert r.sent and log == [msg + b"\n"]                             # the real coordinator certificate passes
    other = PR.encode_pair_request("7K4Q-9XM2-PD8F-3WTH", make_cert(tmp_path, "/CN=hera-coordinator"))
    assert send_pair(store, gw, other).reason == "restricted data finding"     # a real but different certificate
    digest = content_hash(msg)
    for aid, origin in ((f"public-note:{digest}", (G.PAIR_ORIGIN,)), (G.PAIR_ID_PREFIX + digest[::-1], (G.PAIR_ORIGIN,)),
                        (G.PAIR_ID_PREFIX + digest, ("elsewhere",))):
        assert send_pair(store, gw, msg, aid=aid, origin=origin).reason == "restricted data finding"
    assert len(log) == 1


def _label(store, msg):
    digest = content_hash(msg)
    store.put(Label(G.PAIR_ID_PREFIX + digest, RepoClass.PUBLIC, digest, (), (G.PAIR_ORIGIN,)))
    return G.PAIR_ID_PREFIX + digest, msg


def test_a_forged_certificate_full_of_secrets_is_blocked(tmp_path):
    log = []
    store, gw, _ = gateway(tmp_path, log)
    secrets_ = (b"-----BEGIN PRIVATE KEY-----\nMIGHAgEAMBMGByqGSM49AgEGCCqGSM49AwEHBG0wawIBAQQg\n-----END PRIVATE KEY-----\n"
                b" AKIAIOSFODNN7EXAMPLE card 4111 1111 1111 1111 ") * 20
    forged = der_tlv(0x30, der_tlv(0x30, der_tlv(0x02, b"\x01")) + der_tlv(0x30, der_tlv(0x06, b"\x2a"))
                     + der_tlv(0x03, b"\x00" + secrets_[:3400]))
    pem = to_pem(forged)
    PR.decode_pair_request(PR.encode_pair_request("7K4Q-9XM2-PD8F-3WTH", pem) + b"\n")   # the shape alone passes
    r = send_pair(store, gw, PR.encode_pair_request("7K4Q-9XM2-PD8F-3WTH", pem))
    assert not r.sent and r.reason == "restricted data finding" and log == []


def test_a_pair_message_with_a_second_segment_is_refused(tmp_path):
    log = []
    store, gw, own_pem = gateway(tmp_path, log)
    r = send_pair(store, gw, PR.encode_pair_request("7K4Q-9XM2-PD8F-3WTH", own_pem), extra=b"invented extra")
    assert not r.sent and r.reason == "a pair message is sent alone" and log == []
    with pytest.raises(PR.PairingError):
        PR.envelope([G.Segment("a", b"x"), G.Segment("b", b"y")])


# ================================================================ the worker's trust files and leases

def test_a_paired_certificate_others_can_write_is_refused_at_start(m):
    _, line, _ = m.worker_pair()
    m.start()
    assert m.pair(line)[0] == 0
    m.srv.close()
    m.srv = None
    crt = m.worker_home / "paired-coordinator.crt"
    os.chmod(crt, 0o664)
    with pytest.raises(ValueError, match="writable"):
        S.WorkerServer(m.config())
    os.chmod(crt, 0o644)
    if os.geteuid() == 0:                                             # only root can give a file away
        os.chown(crt, 65534, -1)
        with pytest.raises(ValueError, match="belong"):
            S.WorkerServer(m.config())
        os.chown(crt, 0, -1)
    real = m.worker_home / "real.crt"
    crt.rename(real)
    os.symlink(real, crt)
    with pytest.raises(ValueError, match="link"):
        S.WorkerServer(m.config())


def test_without_ownership_checks_pairing_is_refused(m, monkeypatch):
    m.worker_pair()
    monkeypatch.delattr(os, "geteuid")
    srv = m.start()
    assert not srv.server.pairing.armed() and "cannot check who owns" in m.capsys.readouterr().err
    with pytest.raises(ValueError, match="cannot check who owns"):
        S.check_private_file(str(m.worker_home / "certs" / "worker.crt"), "x")


def test_arming_is_refused_while_a_lease_is_held(m):
    from hera.dhca.leases import WEv
    m.worker()
    certs.make_keypair("worker", m.worker_home / "certs")
    srv = m.start()
    job = "0f8e2a64-5b1c-4d3e-9a7f-1c2b3d4e5f60"
    srv.service.slot.apply(WEv.OFFER, job_id=job, epoch=1, lease_nonce="ab" * 32, ttl_ms=600_000)
    assert srv.service.lease_held()
    assert m.worker_pair()[0] == 0
    srv.server.pairing.tick()
    assert not srv.server.pairing.armed()
    assert "still running" in m.capsys.readouterr().err
    srv.service.slot.apply(WEv.RELEASE, job_id=job, epoch=1, lease_nonce="ab" * 32)
    assert not srv.service.lease_held()
    _, line, _ = m.worker_pair()
    srv.server.pairing.tick()
    assert srv.server.pairing.armed() and m.pair(line)[0] == 0


def rearm_and_send(m, cert_pem, before_send=lambda: None):
    _, line, _ = m.worker_pair()
    m.srv.server.pairing.tick()
    assert m.srv.server.pairing.armed()
    before_send()
    msg = PR.encode_pair_request(PR.parse_line(line).code, cert_pem) + b"\n"
    return raw(m.srv, http_bytes(msg))


def test_a_failed_adoption_leaves_disk_and_memory_unchanged(m, monkeypatch):
    _, line, _ = m.worker_pair()
    srv = m.start()
    assert m.pair(line)[0] == 0
    crt = m.worker_home / "paired-coordinator.crt"
    before, pin, ctx = crt.read_bytes(), srv.server.pin, srv.server.context
    forged = to_pem(der_tlv(0x30, der_tlv(0x30, b"") + der_tlv(0x30, b"") + der_tlv(0x03, b"\x00")))
    status, body = rearm_and_send(m, forged)                        # right code, unusable certificate
    assert status == 200 and PR.decode_pair_reply(body) == "failed"
    assert crt.read_bytes() == before and srv.server.pin == pin and srv.server.context is ctx
    assert not (m.worker_home / "paired-coordinator.crt.pairing-tmp").exists()
    real_replace = os.replace

    def fail_rename():
        monkeypatch.setattr(S.os, "replace", lambda *a: (_ for _ in ()).throw(OSError("invented disk full")))
    status, body = rearm_and_send(m, make_cert(m.tmp, "/CN=hera-coordinator-2"), fail_rename)
    assert PR.decode_pair_reply(body) == "failed"
    assert crt.read_bytes() == before and srv.server.pin == pin and srv.server.context is ctx
    assert not (m.worker_home / "paired-coordinator.crt.pairing-tmp").exists()
    monkeypatch.setattr(S.os, "replace", real_replace)
    m.coordinator()
    assert m.run("worker", "probe", WID)[0] == 0                      # the old coordinator still works


def test_the_worker_listener_still_loads_no_gateway():
    out = subprocess.run([os.sys.executable, "-c", "import sys, hera.worker.server; "
                          "print(' '.join(m for m in sys.modules if m.startswith('hera')))"],
                         capture_output=True, text=True, timeout=60, check=True).stdout.split()
    assert "hera.dhca.pairing" in out and "hera.privacy.gateway" not in out


def test_pairing_and_listener_help_is_plain(capsys):
    for argv in (["worker", "pair"], ["pair"]):
        with pytest.raises(SystemExit) as e:
            cli.main([*argv, "--help"])
        assert e.value.code == 0 and len(capsys.readouterr().out) > 200
