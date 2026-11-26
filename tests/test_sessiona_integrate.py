"""Session A cross-file follow-ups: the wiring the per-file fixes left for other files.

- ids 14/31: `timeout_s` per provider in hera.toml reaches the gateway Destination (600 s by default for
  a local provider, the gateway's 60 s for a remote one); a timeout is ProviderError kind 'timeout' and
  the agent loop does not resend a local request that timed out;
- id 32 (and 16): a local provider with no host gets [local_model] settings when the user set them;
- id 22: a task workspace records its source in meta.json, which candidate code cannot rewrite;
- id 47: a process that left the sandbox's process group (setsid) is killed when the run ends (macOS).
Invented data only; every server is on 127.0.0.1."""
from __future__ import annotations

import math
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from hera import config, sandbox
from hera.agent import loop
from hera.config import Budget, Config, ProviderSpec, TierPrice
from hera.ledger import Ledger
from hera.privacy.gateway import TOOL_TIMEOUT, Destination, Gateway
from hera.privacy.grants import GrantStore
from hera.privacy.labels import LabelStore
from hera.providers import OpenAICompatProvider, build_providers
from hera.providers.base import Message, ProviderError
from test_cli_run import world  # noqa: F401  (fixture)

PRICES = {"default": TierPrice(2.0, 10.0), "local": TierPrice(0.0, 0.0)}
SECRET = "sk-invented-" + "integrate-test-key-0099"


def cfg(local_model=None, **specs) -> Config:
    return Config(Budget(), PRICES, "", {}, dict(local_model or {}),
                  {n: ProviderSpec(name=n, **kw) for n, kw in specs.items()})


@pytest.fixture
def parts(conn):
    return Gateway(conn, LabelStore(conn), GrantStore(conn), {}), Ledger(conn, Budget(), PRICES)


# ---- ids 14 / 31: timeout_s ------------------------------------------------------------------
@pytest.mark.parametrize("bad", [0, -1, math.nan, math.inf, 601, True, "5"])
def test_config_rejects_a_bad_timeout(bad):
    with pytest.raises(ValueError, match="timeout_s must be a number of seconds above 0 and at most 600"):
        config._provider_spec("p", {"kind": "openai_compat", "timeout_s": bad})


@pytest.mark.parametrize("good", [600, 0.5, 120])
def test_config_accepts_a_timeout_up_to_600(good):
    assert config._provider_spec("p", {"kind": "openai_compat", "timeout_s": good}).timeout_s == float(good)
    assert config._provider_spec("p", {"kind": "openai_compat"}).timeout_s is None


def test_config_load_reads_timeout_s(tmp_path):
    p = tmp_path / "hera.toml"
    p.write_text('[providers.lm]\nkind = "openai_compat"\nurl = "http://127.0.0.1:9/v1/chat/completions"\n'
                 'model = "m"\nlocal = true\ntier = "local"\ntimeout_s = 90\n', encoding="utf-8")
    assert config.load(p).providers["lm"].timeout_s == 90.0


def test_registry_gives_local_600_remote_the_gateway_default_and_honours_timeout_s(parts):
    gw, ledger = parts
    got = build_providers(cfg(
        lm=dict(kind="openai_compat", url="http://127.0.0.1:9/v1/chat/completions", model="m",
                local=True, tier="local"),
        fast=dict(kind="openai_compat", url="http://127.0.0.1:9/v1/chat/completions", model="m",
                  local=True, tier="local", timeout_s=30.0),
        remote=dict(kind="openai_compat", url="https://api.example.invalid/v1/chat/completions", model="m",
                    key_env="K", tier="default")), gw, ledger, {"K": SECRET})
    assert set(got) == {"lm", "fast", "remote"}, got.absent
    assert gw.destinations["lm"].timeout_s == 600
    assert gw.destinations["fast"].timeout_s == 30.0
    assert gw.destinations["remote"].timeout_s is None         # the gateway's own 60 s applies


class _Slow(BaseHTTPRequestHandler):
    hits = 0

    def do_POST(self):
        type(self).hits += 1
        self.rfile.read(int(self.headers["Content-Length"]))
        time.sleep(2)
        try:
            self.send_response(200)
            self.end_headers()
        except OSError:
            pass

    def log_message(self, *a):
        pass


def test_a_local_timeout_is_kind_timeout_and_the_loop_does_not_resend(conn):
    _Slow.hits = 0
    srv = HTTPServer(("127.0.0.1", 0), _Slow)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{srv.server_address[1]}/v1/chat/completions"
        gw = Gateway(conn, LabelStore(conn), GrantStore(conn),
                     {"lm": Destination("lm", url, {"content-type": "application/json"}, local=True,
                                        timeout_s=0.3)})
        p = OpenAICompatProvider("lm", "local", "mock-model", gw, Ledger(conn, Budget(), PRICES))
        with pytest.raises(ProviderError) as e:
            loop._complete(p, [Message("user", "u1", b"hello")], (), 16, "t1", "implement")
        assert e.value.kind == "timeout" and TOOL_TIMEOUT in str(e.value)
        assert _Slow.hits == 1                                   # no immediate second request
    finally:
        srv.shutdown()
        srv.server_close()


class _Fails:
    def __init__(self, tier, kind):
        self.tier, self.kind, self.calls = tier, kind, 0

    def complete(self, *a, **kw):
        self.calls += 1
        raise ProviderError("the provider could not be reached (x)", kind=self.kind)


@pytest.mark.parametrize("tier,kind,calls", [("local", "timeout", 1), ("default", "timeout", 2),
                                             ("local", "", 2)])
def test_only_a_local_timeout_skips_the_resend(tier, kind, calls):
    p = _Fails(tier, kind)
    with pytest.raises(ProviderError):
        loop._complete(p, [], (), 16, "t1", "implement")
    assert p.calls == calls


# ---- id 32 / 16: [local_model] settings without a host ---------------------------------------
LOCAL = dict(kind="openai_compat", url="http://127.0.0.1:9/v1/chat/completions", model="m", local=True,
             tier="local")


def test_local_settings_are_passed_only_when_the_user_set_one(parts):
    gw, ledger = parts
    got = build_providers(cfg({"max_context_tokens": 12000, "enable_thinking": False}, lm=dict(LOCAL)),
                          gw, ledger, {})
    assert got["lm"].host is None and got["lm"].local_settings is not None
    assert got["lm"].local_settings.max_context_tokens == 12000
    got2 = build_providers(cfg(None, lm2=dict(LOCAL)), gw, ledger, {})
    assert got2["lm2"].local_settings is None                  # no such key: the request is unchanged


def test_local_settings_never_reach_a_remote_tier(parts):
    gw, ledger = parts
    got = build_providers(cfg({"enable_thinking": False},
                              remote=dict(kind="openai_compat", url="https://api.example.invalid/v1/x",
                                          model="m", key_env="K", tier="default")), gw, ledger, {"K": SECRET})
    assert got["remote"].local_settings is None


# ---- id 22: the recorded source ---------------------------------------------------------------
def test_workspace_records_its_source_outside_repo_git(toy, tmp_path):
    from hera.workspace import TaskRepo
    assert toy.repo.source() == str(toy.source.resolve())
    toy.repo._g(["config", "remote.origin.url", str(tmp_path / "elsewhere")])   # what a candidate could do
    assert TaskRepo.open(toy.repo.task_id).source() == str(toy.source.resolve())


def test_refreeze_checks_the_recorded_source_not_a_rewritten_origin(world, tmp_path, capsys):
    import shutil
    from hera.workspace import TaskRepo
    from test_sessiona_3 import freeze_from, task_repo_id
    from toyrepo import approve_toy_summary
    secret = tmp_path / "secret-repo"                       # not in the privacy policy: sensitive
    shutil.copytree(world.toy.source, secret)
    summary = approve_toy_summary("sx9", world.specdir)
    assert freeze_from(world, "sx9", secret, summary) == 0
    # candidate code shares repo.git/config and could point origin at the public repository
    TaskRepo.open("sx9")._g(["config", "remote.origin.url", str(Path(world.toy.source).resolve())])
    capsys.readouterr()
    assert freeze_from(world, "sx9", world.toy.source, summary) == 2
    assert "different source repository" in capsys.readouterr().err
    assert task_repo_id("sx9") == [("",)]


# ---- id 47: a setsid straggler does not outlive the run --------------------------------------
@pytest.mark.skipif(sys.platform != "darwin" or sandbox.detect_mechanism() != "sandbox-exec",
                    reason="sandbox-exec only (bwrap's pid namespace already covers this)")
def test_a_setsid_straggler_is_killed_when_the_run_ends(tmp_path):
    code = ("import os, time\n"
            "if os.fork() == 0:\n    os.setsid()\n    if os.fork() == 0:\n"
            "        open('pid', 'w').write(str(os.getpid()))\n        time.sleep(60)\n    os._exit(0)\n"
            "time.sleep(0.5)\n")
    r = sandbox.run([sys.executable, "-c", code], cwd=tmp_path, mechanism="sandbox-exec")
    assert r.returncode == 0
    pid = int((tmp_path / "pid").read_text())
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        os.kill(pid, 9)
        pytest.fail("the straggler that left the process group was still running")


def test_profile_marks_are_optional_and_quoted():
    prof = sandbox._sbpl_profile(cwd="/c", tmp="/t", read_only=[], writable=[], deny_read=[])
    assert "/m/ok" not in prof
    prof = sandbox._sbpl_profile(cwd="/c", tmp="/t", read_only=[], writable=[], deny_read=[],
                                 marks=("/m/ok", "/m/no"))
    lines = prof.strip().splitlines()
    assert lines[-2:] == ['(allow file-read-data (literal "/m/ok"))', '(deny file-read-data (literal "/m/no"))']


# ---- id 55: the transmission log is append-only in the store (schema v13) --------------------
def test_transmissions_refuse_update_and_delete(conn):
    import sqlite3
    from hera.privacy import translog
    from hera.store import db
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 14 == db.SCHEMA_VERSION
    translog.append(conn, destination="d", purpose="p", decision="sent", payload=b"x")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("UPDATE transmissions SET decision='blocked' WHERE seq=1")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("DELETE FROM transmissions")
    translog.append(conn, destination="d", purpose="p", decision="sent", payload=b"y")   # appends still work
    assert translog.verify(conn) == (True, None)


def test_a_v12_store_gets_the_guards(tmp_path):
    import sqlite3
    from hera.store import db
    p = tmp_path / "s.sqlite"
    db.connect(p).close()
    raw = sqlite3.connect(p)
    for (name,) in raw.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='transmissions'"):
        raw.execute(f"DROP TRIGGER {name}")
    raw.execute("PRAGMA user_version=12")
    raw.commit()
    raw.close()
    c = db.connect(p)
    names = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='trigger' "
                                     "AND tbl_name='transmissions'")}
    assert {"transmissions_no_update", "transmissions_no_delete", "transmissions_no_replace"} <= names
    c.close()


# ---- id 53: the decoded layer and the terms are cleaned like the plain text ------------------
AWS = "AKIA" + "TESTFAKE0000KEY1"


def test_an_escaped_word_joiner_cannot_split_a_decoded_secret():
    from hera.privacy.scanners.secrets import scan_secrets
    for joiner in ("\\u2060", "\\u00ad", "\\u200b"):        # a \\uXXXX escape turns back into the real character
        data = ("x=" + AWS[:8] + joiner + AWS[8:]).encode()
        assert "secret:aws_access_key (decoded)" in scan_secrets(data), joiner


def test_an_escaped_word_joiner_cannot_split_a_decoded_email():
    from hera.privacy.scanners.pii import scan_pii
    assert "pii:email (decoded)" in scan_pii(b"mail jane.doe@corp\\u2060mail.org now")


@pytest.mark.parametrize("mode", ["exact", "case_insensitive", "word"])
def test_a_term_in_another_unicode_form_still_matches(mode):
    import unicodedata
    from hera.privacy.scanners.terms import make_term_scanner
    term = unicodedata.normalize("NFD", "Café Noir")            # written decomposed in the policy
    scan = make_term_scanner([{"term": term, "match": mode, "action": "block"}])
    assert scan("we met at Café Noir today".encode()) == ["term:block#0"]       # NFC in the text
    assert scan("we met at Ｃａｆé Ｎｏｉｒ today".encode()) == ["term:block#0"]   # fullwidth


def test_a_term_of_only_invisible_characters_is_skipped_not_matching_everything():
    from hera.privacy.scanners.terms import make_term_scanner
    scan = make_term_scanner([{"term": "​⁠­​", "match": "exact"}])
    assert scan.skipped == [0] and scan(b"anything at all") == []
