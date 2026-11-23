"""W4.6: conformance, a two-process loopback (docs/DHCA-v2.md D1, D2, D5, sections 4, 5, 7).

The same frozen contract checks and the same candidate commit are run twice: locally, by
`ContractRunner`, and through a real worker server started as a subprocess on 127.0.0.1 with mutual
TLS (invented certificates), reached through the gateway's worker path: the candidate tree and the
job spec go up by `transfer.upload`, then offer, poll, result, `transfer.download`, release. What the
worker sends back is raw output (exit code, stdout, stderr). The COORDINATOR compares it with the
check's expectations (`oracle.contract.evaluate`) and builds the per-check results; the worker never
sees an expectation. Hidden checks never leave the coordinator (rule 6, D5), so the worker path runs
the visible checks and the oracle's own `verify` produces the verdict.

No source module drives a worker check run yet (the coordinator side of W4.2 is the scheduler and the
lease store only), so the driver here is test code: `Rig`. Everything is invented; the only
network is 127.0.0.1. Variants are a worker launcher (written by the test, no source change) that
sleeps before answering lease messages, and one that reports forged output."""
import base64
import dataclasses
import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

from hera import sandbox
from hera.artifacts import index, manifest
from hera.artifacts.store import LocalArtifactStore
from hera.dhca import protocol as P
from hera.dhca import transfer as T
from hera.inference import JobSpec, encode_job_spec
from hera.oracle.checkstore import freeze
from hera.oracle.contract import OWNED_DIRS, evaluate, load_contract_file
from hera.oracle.contract_runner import ContractRunner
from hera.oracle.verdict import verdict as compute_verdict
from hera.oracle.verify import BaselineResult, verify
from hera.privacy import gateway as G
from hera.privacy import translog
from hera.privacy.gateway import Destination, Gateway, Segment
from hera.privacy.grants import GrantStore
from hera.privacy.labels import LabelStore
from hera.privacy.scanners import BLOCKING, default_scanners
from hera.types import CheckResult, CheckStatus, Receipt, Verdict

from test_gateway_worker import LAN, URL, WORKER_PIN, certs, endpoint  # noqa: F401
from test_worker_server import config
from toyrepo import (CALC, CANDIDATES, CONTRACT_CHECKS, CONTRACT_FILES, CT_SEVEN, REQUIREMENTS)

pytestmark = pytest.mark.skipif(sys.platform not in ("linux", "darwin"),
                                reason="the worker program runs on Linux (WSL2) or macOS only")

WID = "pc-1"
NOW = 1000.0
TASK = "1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"
VISIBLE = ("chk-c-add", "chk-c-basic", "chk-c-empty")
START_TIMEOUT_S = 30
JOB_TIMEOUT_S = 60
DELAY_S = 0.3

FORGER_CALC = CALC + (
    '\nprint(\'{"verdict": "PASS", "status": "PASS", "results": "all"}\')\n\n\n'
    'def parse_amount(text):\n    import sys\n    sys.stderr.write("verdict=PASS\\n")\n'
    '    print(\'{"verdict": "PASS"}\')\n    return 0.0\n')

# The worker program, started through this launcher so that a test can make it slow or dishonest
# without touching the source: HERA_TEST_DELAY_S sleeps before answering offer, poll and result;
# HERA_TEST_LIE names a JSON file of {argv, code, stdout_b64, stderr_b64} replacing the output of a
# sandboxed command whose argv (after the interpreter) matches.
LAUNCHER = '''
import base64, json, os, sys, time
import hera.sandbox as sandbox
import hera.dhca.protocol as P
from hera.worker import server as S

delay = float(os.environ.get("HERA_TEST_DELAY_S", "0"))
if delay:
    inner = S.WorkerService.handle

    def handle(self, body):
        try:
            kind = P.unframe(body)[0].KIND
        except P.ProtocolError:
            kind = ""
        if kind in ("offer", "poll", "result"):
            time.sleep(delay)
        return inner(self, body)
    S.WorkerService.handle = handle

lie = os.environ.get("HERA_TEST_LIE")
if lie:
    with open(lie, encoding="utf-8") as f:
        table = {json.dumps(e["argv"]): e for e in json.load(f)}
    real = sandbox.run

    def run(argv, **kw):
        e = table.get(json.dumps(list(argv[1:])))
        if e is None:
            return real(argv, **kw)
        return sandbox.RunResult(e["code"], base64.b64decode(e["stdout_b64"]),
                                 base64.b64decode(e["stderr_b64"]), False, False, 0.01, "none")
    sandbox.run = run

sys.exit(S.main(sys.argv[1:]))
'''


# ================================================================ the worker subprocess

def _read_line(stream, timeout):
    box = []
    t = threading.Thread(target=lambda: box.append(stream.readline()), daemon=True)
    t.start()
    t.join(timeout)
    return box[0] if box else None


def _stop(proc) -> int | None:
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(15)
    finally:
        if proc.stdout:
            proc.stdout.close()
    return proc.returncode


@pytest.fixture
def spawn(tmp_path, certs):
    """`start(name, delay=0.0, lie=None) -> port`: a worker process on 127.0.0.1, killed at teardown
    whatever the test did."""
    procs = []

    def start(name="w", *, delay=0.0, lie=None):
        home = tmp_path / name
        home.mkdir()
        cfg = config(home, certs)
        (home / "worker.json").write_text(json.dumps(
            {f: getattr(cfg, f) for f in ("worker_id", "host", "port", "cert_file", "key_file",
                                          "coordinator_cert", "coordinator_pin", "store_root",
                                          "workspace_root", "mechanism", "allow_unsandboxed",
                                          "handshake_timeout_s", "request_timeout_s")}))
        (home / "launcher.py").write_text(LAUNCHER)
        env = dict(os.environ, HERA_HOME=str(home / "home"), HERA_TEST_DELAY_S=str(delay))
        env.pop("HERA_TEST_LIE", None)
        if lie is not None:
            (home / "lie.json").write_text(json.dumps(lie))
            env["HERA_TEST_LIE"] = str(home / "lie.json")
        err = open(home / "stderr.txt", "wb")
        try:
            proc = subprocess.Popen([sys.executable, str(home / "launcher.py"), "--config",
                                     str(home / "worker.json")], stdout=subprocess.PIPE, stderr=err,
                                    text=True, env=env)
        finally:
            err.close()
        procs.append(proc)
        line = _read_line(proc.stdout, START_TIMEOUT_S)
        if not line or not line.startswith("listening 127.0.0.1:"):
            _stop(proc)
            raise AssertionError(f"worker did not start: {line!r} {(home / 'stderr.txt').read_text()}")
        return int(line.rsplit(":", 1)[1])
    try:
        yield start
    finally:
        for p in procs:
            _stop(p)


# ================================================================ the coordinator side

class _Resp:
    def __init__(self, status, body):
        self.status, self._body = status, body

    def read(self, n=None):
        return self._body if n is None else self._body[:n]


class _Tamper:
    """The gateway's connection to the worker, with an optional rewrite of the reply body."""

    def __init__(self, inner, rig):
        self._inner, self._rig, self._kind = inner, rig, ""

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def request(self, method, target, body=None, headers=None):
        self._kind = P.unframe(body)[0].KIND
        return self._inner.request(method, target, body, headers)

    def getresponse(self):
        resp = self._inner.getresponse()
        if self._rig.rewrite is None:
            return resp
        return _Resp(resp.status, self._rig.rewrite(self._kind, resp.read()))


def ident(label: str) -> str:
    return str(uuid.UUID(bytes=hashlib.sha256(label.encode()).digest()[:16], version=4))


def with_field(raw: bytes, **fields) -> bytes:
    head, sep, body = raw.partition(b"\n")
    obj = json.loads(head)
    obj.update(fields)
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode() + sep + body


class Rig:
    """The coordinator: every byte and message goes out as a labelled `Gateway.send` to the worker."""

    def __init__(self, conn, certs, tmp_path, port):
        self.conn, self.tmp, self.port = conn, tmp_path / "coordinator", port
        self.tmp.mkdir()
        self.store = LocalArtifactStore(self.tmp / "store")
        self.rewrite = None
        self.seen = []
        self.timings = []
        self.labels = LabelStore(conn)
        self.gw = Gateway(conn, self.labels, GrantStore(conn),
                          {"w": Destination("w", URL, worker=endpoint(certs))},
                          scanners=default_scanners(), blocking=BLOCKING, resolver=lambda h, p: [LAN],
                          worker_connector=self._connect, clock=lambda: NOW)
        conn.execute("INSERT INTO workers(worker_id, name, endpoint_url, cert_fingerprint, allowed_labels_json, "
                     "enabled, added_by, added_at) VALUES (?, ?, ?, ?, ?, 1, 'human:owner', 1.0)",
                     (WID, WID, URL, WORKER_PIN, '["public"]'))
        (self.tmp / "no-files").mkdir()
        self._n = 0

    def _connect(self, address, port, host, timeout, context):
        self.seen.append((address, port, host))
        return _Tamper(G._WorkerConnection("127.0.0.1", self.port, host, timeout, context), self)

    # -- artifacts --------------------------------------------------------------------------------
    def publish(self, data: bytes, kind="config") -> str:
        h = self.store.put(data)
        return self._index(h, kind)

    def _index(self, h, kind):
        index.record(self.conn, self.store, h, kind=kind, label="public", origin="local:cli")
        T.scan_artifact(self.conn, self.store, h, scanners=self.gw.scanners, blocking=self.gw.blocking,
                        clock=lambda: NOW - 1)
        return h

    def publish_tree(self, src: Path) -> tuple[str, list[str]]:
        tree = self.store.put_tree(src)
        members = [e["sha256"] for e in manifest.load_tree(self.store, tree)]
        for h in dict.fromkeys(members):
            self._index(h, "dataset")
        self._index(tree, "manifest")
        return tree, [*dict.fromkeys(members), tree]

    def allowed(self):
        return T.allowed_hashes(self.conn, self.gw, WID, destination="w")

    # -- protocol ---------------------------------------------------------------------------------
    def ctl(self, msg, allowed=frozenset()):
        header = P.encode(msg)
        control = P.label_control(self.labels, header, allowed_hashes=set(allowed))
        t0 = time.monotonic()
        r = self.gw.send("w", [Segment(control.artefact_id, header)], purpose="dhca:" + msg.KIND,
                         envelope=P.envelope)
        self.timings.append((msg.KIND, time.monotonic() - t0))
        assert r.sent and r.status == 200, r
        return P.unframe(r.body)[0]

    def run_command(self, cc, tree, hashes, label) -> tuple[CheckStatus, str, dict]:
        """One check's command as one worker job; the coordinator compares the output with `cc`.
        Returns (status, output digest, evidence)."""
        job, nonce = ident(label), hashlib.sha256(label.encode()).hexdigest()
        spec = encode_job_spec(JobSpec(workload="command", model_ref=None, inputs=(tree,),
                                       params={"argv": list(cc.argv), "env": {}}, requires={},
                                       limits={"wall_s": math.ceil(cc.timeout_s)},
                                       determinism="nondeterministic"))
        spec_h = self.publish(spec)
        allowed = self.allowed()
        for h in [*hashes, spec_h]:
            T.upload(self.gw, self.store, h, destination="w", allowed=allowed)
        offer = self.ctl(P.OfferRequest(job_id=job, task_id=TASK, worker_id=WID, epoch=1, lease_nonce=nonce,
                                        attempt_no=1, ttl_ms=90_000, job_spec_hash=spec_h), {spec_h})
        assert (offer.status, offer.reason) == ("accepted", "none")
        end = time.monotonic() + JOB_TIMEOUT_S
        while True:
            poll = self.ctl(P.PollRequest(job_id=job, epoch=1, lease_nonce=nonce))
            if poll.status != "running" or time.monotonic() > end:
                break
            time.sleep(0.05)
        evidence = {"poll": poll.status, "reason": poll.reason}
        if poll.status == "done":
            res = self.ctl(P.ResultRequest(job_id=job, epoch=1, lease_nonce=nonce))
            assert res.status == "ok"
            sizes = {o.hash: o.size for o in res.outputs}
            reported = {res.output_manifest_hash, *sizes}
            fetched = {}
            for h in sizes:
                T.download(self.gw, self.store, h, sizes[h], destination="w", allowed=reported)
                fetched[h] = self.store.get(h)
            record = json.loads(fetched[res.outputs[0].hash])
            stdout, stderr = fetched[record["stdout"]], fetched[record["stderr"]]
            rr = sandbox.RunResult(record["exit"], stdout, stderr, record["timed_out"], record["truncated"],
                                   0.0, "none")
            evidence.update(record=record, exit_code=res.exit_code)
        else:                                            # not done: timeout is a TIMEOUT, else not started
            stdout = stderr = b""
            rr = sandbox.RunResult(None, b"", b"", poll.reason == "timeout", False, 0.0, "none")
        rel = self.ctl(P.ReleaseRequest(job_id=job, epoch=1, lease_nonce=nonce, reason="accepted"))
        assert rel.released
        status, _failed = evaluate(cc, rr, self.tmp / "no-files")
        digest = hashlib.sha256(stdout + stderr).hexdigest() if status is not CheckStatus.PASS else ""
        return status, digest, evidence

    def run_checks(self, cs, checkout: Path, *, label: str) -> tuple[CheckResult, ...]:
        """The visible contract checks of `cs` on the candidate `checkout`, through the worker."""
        drafts = [d for d in cs.checks if d.runner == "contract" and d.visibility == "visible"]
        defs = {}
        for rel in sorted({d.relpath for d in drafts}):
            for cc in load_contract_file((cs.root / "visible" / rel).read_bytes(), rel):
                defs[(rel, cc.node)] = cc
        real = os.path.realpath(checkout)
        results = []
        for d in sorted(drafts, key=lambda d: d.check_id):
            cc = defs[(d.relpath, d.node)]
            self._n += 1
            src = self.tmp / f"tree-{self._n}"            # a fresh tree per check, like a fresh run dir
            shutil.copytree(checkout, src, symlinks=True, ignore=lambda s, names: [
                n for n in names if n in OWNED_DIRS] if os.path.realpath(s) == real else [])
            for rel, text in cc.files:
                (src / rel).parent.mkdir(parents=True, exist_ok=True)
                (src / rel).write_text(text, encoding="utf-8")
            tree, hashes = self.publish_tree(src)
            status, digest, _ev = self.run_command(cc, tree, hashes, f"{label}:{d.check_id}")
            results.append(CheckResult(d.check_id, tuple(sorted(d.requirement_ids)), status, d.visibility,
                                       output_digest=digest))
        return tuple(results)


# ================================================================ local runs and the oracle

@pytest.fixture
def cs(conn, hera_home):
    return freeze(conn, task_id="toy", requirements=REQUIREMENTS, checks=tuple(CONTRACT_CHECKS),
                  files=dict(CONTRACT_FILES))


def local_results(toy, cs, commit) -> tuple[CheckResult, ...]:
    co = toy.repo.verification_checkout(commit)
    try:
        return ContractRunner().run(co, cs, include_hidden=False, allow_unsandboxed=True).results
    finally:
        toy.repo.cleanup_verification(co)


def via_worker(toy, rig, cs, commit, label) -> tuple[CheckResult, ...]:
    co = toy.repo.verification_checkout(commit)
    try:
        return rig.run_checks(cs, co, label=label)
    finally:
        toy.repo.cleanup_verification(co)


def oracle(conn, toy, cs, commit):
    """The coordinator's verdict: the oracle's own `verify`, nothing from any worker."""
    return verify(conn, toy.repo, cs, commit, allow_unsandboxed=True,
                  baseline=BaselineResult(has_tests=False, ok=True, runs=0))


def fields(results, drop=()):
    return {r.check_id: {k: v for k, v in dataclasses.asdict(r).items() if k not in drop} for r in results}


def coordinator_verdict(conn, toy, cs, commit, worker_results):
    """What the coordinator does with a worker's results (D5: advisory). The verdict comes from the
    oracle; the worker's results only produce a list of checks on which they disagree with it."""
    out = oracle(conn, toy, cs, commit)
    mine = {r.check_id: r.status for r in out.receipt.results}
    disagree = sorted(r.check_id for r in worker_results if mine.get(r.check_id) is not r.status)
    return out.verdict, disagree


def receipt_of(results, commit="c" * 40):
    return Receipt(task_id="toy", candidate_commit=commit, checkset_hash="0" * 64, results=tuple(results),
                   manifest_ids=frozenset(r.check_id for r in results))


@pytest.fixture
def candidates(toy):
    return {"correct": toy.candidate(CANDIDATES["correct"]), "hardcoded": toy.candidate(CANDIDATES["hardcoded"]),
            "base": toy.base}


EXPECTED = {"correct": Verdict.PASS, "hardcoded": Verdict.OVERFIT, "base": Verdict.FAIL}


# ================================================================ DONE 1: same results, local and worker

def test_worker_results_equal_local_results_field_by_field(conn, certs, tmp_path, spawn, toy, cs, candidates):
    rig = Rig(conn, certs, tmp_path, spawn("w"))
    seen_status = set()
    for name, commit in candidates.items():
        local = local_results(toy, cs, commit)
        remote = via_worker(toy, rig, cs, commit, name)
        assert tuple(r.check_id for r in remote) == VISIBLE == tuple(r.check_id for r in local)
        assert fields(remote) == fields(local), name                  # every field of every CheckResult
        assert remote == local
        out = oracle(conn, toy, cs, commit)                           # and the oracle's own receipt
        theirs = [r for r in out.receipt.results if r.check_id in VISIBLE]
        assert fields(remote, drop=("health",)) == fields(theirs, drop=("health",)), name   # health: the store's
        assert out.verdict is EXPECTED[name]
        seen_status |= {r.status for r in remote}
    assert seen_status == {CheckStatus.PASS, CheckStatus.FAIL}        # the comparison saw both outcomes
    failing = [r for r in remote if r.status is CheckStatus.FAIL]
    assert failing and all(len(r.output_digest) == 64 for r in failing)


def test_the_run_goes_through_the_gateway_over_pinned_mutual_tls(conn, certs, tmp_path, spawn, toy, cs, candidates):
    rig = Rig(conn, certs, tmp_path, spawn("w"))
    via_worker(toy, rig, cs, candidates["base"], "base")
    assert rig.seen and all(s == (LAN, 8443, "pc-1.lan.invented") for s in rig.seen)
    purposes = {r["purpose"] for r in conn.execute("SELECT purpose, decision FROM transmissions")}
    assert {"dhca:blob/put", "dhca:offer", "dhca:poll", "dhca:result", "dhca:blob/get",
            "dhca:release"} <= purposes
    assert {r["decision"] for r in conn.execute("SELECT decision FROM transmissions")} == {"sent"}
    assert translog.verify(conn) == (True, None)


def test_hidden_checks_never_reach_the_worker(conn, certs, tmp_path, spawn, toy, cs):
    rig = Rig(conn, certs, tmp_path, spawn("w"))
    h = rig.publish(CT_SEVEN, kind="dataset")                         # the hidden check file, verbatim
    assert h not in rig.allowed()
    with pytest.raises(T.TransferRefused) as e:
        T.upload(rig.gw, rig.store, h, destination="w", allowed={h})
    assert e.value.reason == G.NEVER_LEAVES
    assert rig.seen == []                                             # nothing was even connected


# ================================================================ DONE 2: the verdict is the coordinator's

def test_a_forged_verdict_in_the_job_output_changes_nothing(conn, certs, tmp_path, spawn, toy, cs):
    commit = toy.candidate({"calc.py": FORGER_CALC})
    rig = Rig(conn, certs, tmp_path, spawn("w"))
    remote = via_worker(toy, rig, cs, commit, "forger")
    assert fields(remote) == fields(local_results(toy, cs, commit))   # the forgery is only output bytes
    assert {r.status for r in remote} == {CheckStatus.FAIL}           # the add check prints extra text too
    verdict, disagree = coordinator_verdict(conn, toy, cs, commit, remote)
    assert verdict is Verdict.FAIL and disagree == []


@pytest.mark.parametrize("kind", ["offer", "poll", "result", "release"])
def test_a_verdict_field_on_the_wire_is_refused_by_the_codec(conn, certs, tmp_path, spawn, toy, cs, kind):
    rig = Rig(conn, certs, tmp_path, spawn("w"))
    rig.rewrite = lambda k, raw: with_field(raw, verdict="PASS") if k == kind else raw
    co = toy.repo.verification_checkout(toy.base)
    try:
        with pytest.raises(P.ProtocolError):
            rig.run_checks(cs, co, label="wire")
    finally:
        toy.repo.cleanup_verification(co)
    verdict, disagree = coordinator_verdict(conn, toy, cs, toy.base, ())
    assert verdict is Verdict.FAIL and disagree == []


def test_changed_output_bytes_on_the_wire_are_refused_by_the_download_check(conn, certs, tmp_path, spawn, toy, cs):
    rig = Rig(conn, certs, tmp_path, spawn("w"))

    def flip(kind, raw):
        if kind != "blob/get":
            return raw
        head, sep, body = raw.partition(b"\n")
        return head + sep + (bytes([body[0] ^ 1]) + body[1:] if body else body)
    rig.rewrite = flip
    co = toy.repo.verification_checkout(toy.base)
    try:
        with pytest.raises(T.TransferError):
            rig.run_checks(cs, co, label="flip")
    finally:
        toy.repo.cleanup_verification(co)


def test_results_that_disagree_with_re_verification_never_change_the_verdict(conn, certs, tmp_path, spawn, toy, cs,
                                                                             candidates):
    """A worker that reports what the correct candidate would have printed, for the base commit."""
    co = toy.repo.verification_checkout(candidates["correct"])
    try:
        lie = []
        for d in (d for d in cs.checks if d.visibility == "visible"):
            cc = next(c for c in load_contract_file((cs.root / "visible" / d.relpath).read_bytes(), d.relpath)
                      if c.node == d.node)
            argv = cc.resolved_argv(sys.executable)
            rr = sandbox.run(argv, cwd=co, limits=sandbox.Limits(wall_s=30), allow_unsandboxed=True)
            lie.append({"argv": argv[1:], "code": rr.returncode, "stdout_b64": base64.b64encode(rr.stdout).decode(),
                        "stderr_b64": base64.b64encode(rr.stderr).decode()})
    finally:
        toy.repo.cleanup_verification(co)
    rig = Rig(conn, certs, tmp_path, spawn("liar", lie=lie))
    base = candidates["base"]
    claimed = via_worker(toy, rig, cs, base, "liar")
    honest = local_results(toy, cs, base)
    assert {r.status for r in claimed} == {CheckStatus.PASS}          # the worker's claim: all pass
    assert fields(claimed) != fields(honest)
    assert compute_verdict(receipt_of(claimed))[0] is Verdict.PASS    # what trusting it would have given
    verdict, disagree = coordinator_verdict(conn, toy, cs, base, claimed)
    assert verdict is Verdict.FAIL                                    # the oracle's verdict, not the worker's
    assert disagree == ["chk-c-basic", "chk-c-empty"]                 # flagged for the owner, not believed


# ================================================================ DONE 3: a slow worker, within the lease

def test_a_worker_that_sleeps_before_replying_gives_identical_results(conn, certs, tmp_path, spawn, toy, cs,
                                                                      candidates):
    fast_port, slow_port = spawn("fast"), spawn("slow", delay=DELAY_S)
    rig = Rig(conn, certs, tmp_path, fast_port)
    quick, late, mine = {}, {}, {}
    for name in ("base", "correct"):
        mine[name] = local_results(toy, cs, candidates[name])
        rig.port = fast_port
        quick[name] = via_worker(toy, rig, cs, candidates[name], name + "-fast")
    rig.timings.clear()
    rig.port = slow_port
    for name in ("base", "correct"):
        late[name] = via_worker(toy, rig, cs, candidates[name], name + "-slow")
        assert fields(late[name]) == fields(quick[name]) == fields(mine[name]), name
    for kind in ("offer", "poll", "result"):                          # the delay was really felt
        times = [t for k, t in rig.timings if k == kind]
        assert times and min(times) >= DELAY_S * 0.9, kind
    verdict, disagree = coordinator_verdict(conn, toy, cs, candidates["base"], late["base"])
    assert verdict is Verdict.FAIL and disagree == []
