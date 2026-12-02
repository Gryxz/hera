"""Session C integration of deferred cross-file edits. Invented data; a 127.0.0.1 scripted model only.

- #42: BaseProvider.complete holds its estimate with Ledger.reserve while the call is in flight, and
  every path records against the hold or releases it.
- #45: row events may carry up to 1 MiB (schema v14), free events stay at 4 KiB, and a v13 store's
  events survive the table rebuild with every seq and hash unchanged.
- #49: lone surrogates are scrubbed where provider replies are parsed.
- #25: a source folder that is not a git repository gets a clear message.
- #5: the setup scripts offer the shortcut before the doctor run.
- #43: `hera dataset show` prints the sandboxed_only filter.
"""
from __future__ import annotations

import json
import re
import sqlite3
import subprocess
from pathlib import Path

import pytest

from hera.config import Budget
from hera.experiments import store as ledger
from hera.experiments.store import LedgerError
from hera.ledger import BudgetExceeded, Ledger
from hera.privacy.gateway import Destination, Gateway
from hera.privacy.grants import GrantStore
from hera.privacy.labels import LabelStore, label_builtin
from hera.providers import OpenAICompatProvider
from hera.providers.base import Message, ProviderBlocked, ProviderError, make_tool_call, scrub_surrogates
from hera.store import db
from scripted_llm import KEY, PRICES, ScriptedLLM, step
from test_dataset_cli import build, field, home, seeded  # noqa: F401
from test_experiments_promotion import World, objects  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]


# ---- #42: reservations around a paid call ---------------------------------------------------------
class Rig:
    def __init__(self, conn, *, fail_on=None, budget=None, label=True):
        self.conn = conn
        self.llm = ScriptedLLM("openai", [step("ok")], fail_on=fail_on)
        labels = LabelStore(conn)
        headers = {"content-type": "application/json", "Authorization": "Bearer " + KEY}
        self.gw = Gateway(conn, labels, GrantStore(conn), {"mock": Destination("mock", self.llm.url, headers)},
                          timeout=10)
        self.ledger = Ledger(conn, budget or Budget(), PRICES)
        self.provider = OpenAICompatProvider("mock", "default", "mock-model", self.gw, self.ledger)
        self.messages = []
        for role, aid, text in (("system", "hera:sys:c", b"You are a test."), ("user", "hera:user:c", b"Hi.")):
            if label:
                label_builtin(labels, artefact_id=aid, data=text)
            self.messages.append(Message(role, aid, text))

    def complete(self):
        return self.provider.complete(self.messages, max_tokens=64, task_id="t")

    def holds(self):
        return self.conn.execute("SELECT count(*) FROM spend_reservations").fetchone()[0]

    def calls(self):
        return [r["purpose"] for r in self.conn.execute("SELECT purpose FROM model_calls ORDER BY id")]


@pytest.fixture
def rig(conn):
    made = []

    def make(**kw):
        r = Rig(conn, **kw)
        made.append(r)
        return r
    yield make
    for r in made:
        r.llm.close()


def test_a_paid_call_is_held_while_in_flight_and_recorded_against_the_hold(rig):
    r = rig()
    seen = []
    send = r.gw.send

    def spy(*a, **kw):
        seen.append(r.holds())
        return send(*a, **kw)
    r.gw.send = spy
    assert r.complete().text == "ok"
    assert seen == [1]                       # the estimate counted against the caps during the send
    assert r.holds() == 0 and r.calls() == ["implement"]


def test_a_non_2xx_reply_releases_the_hold_and_records_nothing(rig):
    r = rig(fail_on={1: 500})
    with pytest.raises(ProviderError):
        r.complete()
    assert r.holds() == 0 and r.calls() == []


def test_a_blocked_send_releases_the_hold(rig):
    r = rig(label=False)                     # unlabelled text: the gateway refuses to send
    with pytest.raises(ProviderBlocked):
        r.complete()
    assert r.holds() == 0 and r.calls() == [] and r.llm.requests == []


def test_an_error_inside_send_releases_the_hold(rig):
    r = rig()

    def boom(*a, **kw):
        raise RuntimeError("invented failure")
    r.gw.send = boom
    with pytest.raises(RuntimeError):
        r.complete()
    assert r.holds() == 0


def test_a_call_in_flight_elsewhere_counts_against_the_cap(rig):
    r = rig(budget=Budget(per_task_usd=0.01))
    other = r.ledger.reserve(task_id="t", tier="default", estimate_usd=0.0099)
    assert other is not None
    with pytest.raises(BudgetExceeded):
        r.complete()
    assert r.llm.requests == [] and r.holds() == 1      # the other call's hold is untouched
    r.ledger.release(other)
    assert r.complete().text == "ok"


def test_a_ledger_without_a_store_refuses_a_paid_call_before_sending(rig, conn):
    r = rig()
    r.provider.ledger = Ledger(None, Budget(), PRICES)
    with pytest.raises(BudgetExceeded):
        r.complete()
    assert r.llm.requests == []


# ---- #45: row events up to 1 MiB, schema v14 ---------------------------------------------------------
OLD_EVENTS = (
    "CREATE TABLE experiment_events_old ("
    "seq INTEGER PRIMARY KEY AUTOINCREMENT, "
    "experiment_id TEXT NOT NULL REFERENCES experiments(id), at REAL NOT NULL, "
    "type TEXT NOT NULL CHECK (type IN ('created','started','metric','checkpoint','linked','contribution',"
    "'evaluation','decision','finished','failed','censored','note')), "
    "payload_json TEXT NOT NULL CHECK (length(CAST(payload_json AS BLOB)) <= 4096), "
    "prev_hash TEXT NOT NULL, this_hash TEXT NOT NULL);")


def _events(c):
    return [tuple(r) for r in c.execute("SELECT seq, experiment_id, at, type, payload_json, prev_hash, this_hash "
                                        "FROM experiment_events ORDER BY seq")]


def _to_v13(path):
    """Put the pre-v14 experiment_events table back, as a v13 store had it."""
    raw = sqlite3.connect(path, isolation_level=None)
    raw.executescript("BEGIN;" + OLD_EVENTS +
                      "INSERT INTO experiment_events_old SELECT * FROM experiment_events;"
                      "DROP TABLE experiment_events;"
                      "ALTER TABLE experiment_events_old RENAME TO experiment_events;"
                      "PRAGMA user_version=13;COMMIT;")
    raw.close()


def test_a_v13_store_keeps_its_chain_through_the_v14_rebuild(tmp_path, objects):  # noqa: F811
    p = tmp_path / "state.sqlite"
    c = db.connect(p)
    w = World(c, objects)
    e, _ = w.exp("x", status=None)
    ledger.append(c, e, "started")
    ledger.append(c, e, "note", {"n": 1})
    before = _events(c)
    c.close()
    _to_v13(p)
    raw = sqlite3.connect(p)
    with pytest.raises(sqlite3.IntegrityError):         # the old cap really is back
        raw.execute("INSERT INTO experiment_events(experiment_id,at,type,payload_json,prev_hash,this_hash) "
                    "VALUES(?,1,'decision',?,?,?)", (e, "x" * 5000, "0" * 64, "0" * 64))
    raw.close()
    c = db.connect(p)
    assert c.execute("PRAGMA user_version").fetchone()[0] == 16 == db.SCHEMA_VERSION
    assert _events(c) == before
    assert ledger.verify(c) == (True, None)
    names = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE tbl_name='experiment_events'")}
    assert {"experiment_events_exp", "experiment_events_no_update", "experiment_events_no_delete",
            "experiment_events_no_replace"} <= names
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        c.execute("UPDATE experiment_events SET at=2")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        c.execute("DELETE FROM experiment_events")
    with pytest.raises(sqlite3.IntegrityError, match="never replaced"):
        c.execute("INSERT OR REPLACE INTO experiment_events(seq,experiment_id,at,type,payload_json,prev_hash,"
                  "this_hash) VALUES(1,?,1,'note','{}',?,?)", (e, "0" * 64, "0" * 64))
    ledger.append(c, e, "finished")                      # the chain continues from the kept head
    assert ledger.verify(c) == (True, None)
    c.close()


def test_the_schema_caps_free_events_at_4_kib_and_row_events_at_1_mib(c):
    e = "exp-" + "0" * 32
    ins = ("INSERT INTO experiment_events(experiment_id,at,type,payload_json,prev_hash,this_hash) "
           "VALUES(?,1,?,?,?,?)")
    c.execute("PRAGMA foreign_keys=OFF")
    with pytest.raises(sqlite3.IntegrityError):
        c.execute(ins, (e, "note", "x" * 4097, "0" * 64, "0" * 64))
    c.execute(ins, (e, "decision", "x" * 5000, "0" * 64, "0" * 64))
    with pytest.raises(sqlite3.IntegrityError):
        c.execute(ins, (e, "decision", "x" * (1048576 + 1), "0" * 64, "0" * 64))


def test_the_store_caps_match_the_schema():
    assert ledger.MAX_PAYLOAD == 4096 and ledger.MAX_ROW_PAYLOAD == 1048576


@pytest.fixture
def c(tmp_path):
    conn = db.connect(tmp_path / "state.sqlite")
    yield conn
    conn.close()


def test_a_free_event_over_4_kib_is_refused_by_append(c, objects):  # noqa: F811
    w = World(c, objects)
    e, _ = w.exp("x", status=None)
    with pytest.raises(LedgerError, match="over 4096 bytes"):
        ledger.append(c, e, "note", {f"k{i:04d}": "v" * 200 for i in range(30)})


# ---- #49: lone surrogates ----------------------------------------------------------------------------
def test_scrub_surrogates_covers_the_whole_range_and_dict_keys():
    bad = {"\ud83d": ["a\udfff", ("\ud800",)], "n": 1}
    out = scrub_surrogates(bad)
    assert out == {"�": ["a�", ("�",)], "n": 1}
    json.dumps(out, ensure_ascii=False).encode("utf-8")


def test_make_tool_call_scrubs_parsed_and_raw_arguments():
    call = make_tool_call(0, "c1", "x_echo", '{"a": "\\ud83d"}', set())
    assert call.arguments == {"a": "�"}
    call = make_tool_call(0, "c1", "x_echo", {"\ud800": "v"}, set())
    assert call.arguments == {"�": "v"}
    call = make_tool_call(0, "c1", "x_echo", "not json \ud83d", set())
    assert call.arguments["raw"] == "not json �"


def test_a_reply_body_with_an_escaped_lone_surrogate_parses_to_encodable_text():
    from hera.providers.normalise import _load
    obj = _load(b'{"choices": [{"message": {"content": "hi \\ud83d"}}]}')
    text = obj["choices"][0]["message"]["content"]
    assert text == "hi �"
    text.encode("utf-8")


# ---- #25: a non-git source -------------------------------------------------------------------------
def test_a_plain_folder_is_not_a_git_repository(tmp_path, hera_home):
    from hera.workspace import TaskRepo
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(ValueError, match="not a git repository"):
        TaskRepo.create("t-plain", plain)


def test_a_folder_inside_another_repository_is_not_a_git_repository(tmp_path, hera_home):
    from hera.workspace import TaskRepo
    outer = tmp_path / "outer"
    (outer / "sub").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(outer)], check=True)
    with pytest.raises(ValueError, match="not a git repository"):
        TaskRepo.create("t-sub", outer / "sub")


# ---- #5: shortcut before doctor -------------------------------------------------------------------
@pytest.mark.parametrize("script", ["setup-mac.sh", "setup-linux.sh"])
def test_the_shortcut_is_offered_before_the_doctor_runs(script):
    text = (ROOT / "scripts" / script).read_text(encoding="utf-8")
    offer = text.index('printf \'%s\\n\' "$line" >> "$RCFILE"')
    doctor = text.index('set +e; "$VENV/bin/hera" doctor; rc=$?; set -e')
    assert offer < doctor
    assert text.rstrip().endswith('exit "$rc"')


# ---- #43: dataset show -------------------------------------------------------------------------------
def test_dataset_show_prints_sandboxed_only(seeded, capsys):  # noqa: F811
    from hera import cli
    out = build(capsys)[1]
    assert cli.main(["dataset", "show", field(out, "dataset id")]) == 0
    assert re.search(r"\bsandboxed_only=true\b", capsys.readouterr().out)
