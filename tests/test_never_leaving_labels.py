"""W4.5b: the oracle mints the never-leaving labels at the source.

Freezing a check set writes a sensitive ``hidden-check:<checkset>:<check_id>`` label row for every hidden
check, and storing a receipt writes a sensitive ``receipt:<id>`` row, each in the oracle's own transaction and
by SQL (oracle/ imports nothing from privacy/, SEC.1 rule 2). Rows recorded before this are backfilled by the
same functions, which are safe to run twice. With the parent rows in place, anything labelled as derived from
a hidden check or a receipt (a gzipped copy, which the byte matcher cannot recognise) is refused by transfer
before ``blob/has`` and by the gateway before any send. Verdict output is unchanged."""
from __future__ import annotations

import ast
import gzip
import json
import sqlite3
from types import SimpleNamespace

import pytest

from hera.artifacts import index
from hera.dhca import transfer as T
from hera.oracle import checkstore, verify as V
from hera.oracle.checkstore import freeze
from hera.oracle.verify import render_feedback
from hera.privacy import gateway as G
from hera.privacy.gateway import Segment
from hera.privacy.labels import LabelStore, content_hash, derive
from hera.store import db
from hera.types import Label, RepoClass, Verdict

from test_dhca_transfer import NULL_SCANNER, NOW, Env, add_receipt, no_bytes_left
from test_gateway_worker import certs  # noqa: F401
from toyrepo import CANDIDATES, CHECK_FILES, CHECKS, HIDDEN_NEW, REQUIREMENTS, VISIBLE_NEW

HIDDEN_ID = "chk-hidden-r1-seven"
RECEIPT = '{"evidence":{"notes":["invented"]},"receipt":{"task_id":"t-invented","verdict":"PASS"}}'


def label_rows(conn, prefix=""):
    return [tuple(r) for r in conn.execute(
        "SELECT artefact_id, repo_class, content_hash, findings_json, derived_from_json FROM labels "
        "WHERE artefact_id LIKE ? ORDER BY artefact_id", (prefix + "%",))]


@pytest.fixture
def checkset(conn, hera_home):
    return freeze(conn, task_id="toy", requirements=REQUIREMENTS, checks=CHECKS, files=dict(CHECK_FILES))


@pytest.fixture
def env(conn, certs, tmp_path):  # noqa: F811
    return Env(conn, certs, tmp_path)


# ================================================================ DONE 1: minted at the source

def test_freezing_writes_a_sensitive_label_for_each_hidden_check_only(conn, checkset):
    hid = f"hidden-check:{checkset.hash}:{HIDDEN_ID}"
    assert label_rows(conn, "hidden-check:") == [
        (hid, "sensitive", content_hash(HIDDEN_NEW.encode()), "[]", "[]")]
    lab = LabelStore(conn).get(hid)
    assert lab.repo_class is RepoClass.SENSITIVE and lab.content_hash == checkset.files["test_parse_hidden_zq.py"]
    # visible checks get no such row
    assert not any(r[2] == content_hash(VISIBLE_NEW.encode()) for r in label_rows(conn))
    # freezing again changes nothing
    before = label_rows(conn)
    freeze(conn, task_id="toy", requirements=REQUIREMENTS, checks=CHECKS, files=dict(CHECK_FILES))
    assert label_rows(conn) == before


def test_the_hidden_check_label_is_written_in_the_freeze_transaction(conn, hera_home):
    conn.execute("CREATE TEMP TRIGGER refuse_hidden BEFORE INSERT ON labels "
                 "WHEN substr(NEW.artefact_id, 1, 13) = 'hidden-check:' BEGIN SELECT RAISE(ABORT, 'invented'); END")
    with pytest.raises(sqlite3.IntegrityError, match="invented"):
        freeze(conn, task_id="toy", requirements=REQUIREMENTS, checks=CHECKS, files=dict(CHECK_FILES))
    for table in ("checksets", "checks", "requirements", "labels"):
        assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0, table


def _persist(conn, rid, stored):
    receipt = SimpleNamespace(task_id="t-invented", candidate_commit="c0", checkset_hash="cd" * 32)
    V._persist(conn, receipt, rid, "e0", stored, Verdict.PASS, (), None, ())


def test_storing_a_receipt_writes_a_sensitive_label_in_the_same_transaction(conn):
    stored = {"receipt": {"task_id": "t-invented"}, "evidence": {"notes": ["invented"]}}
    _persist(conn, "r1", stored)
    text = conn.execute("SELECT receipt_json FROM receipts WHERE id='r1'").fetchone()[0]
    assert label_rows(conn, "receipt:") == [("receipt:r1", "sensitive", content_hash(text.encode()), "[]", "[]")]

    conn.execute("CREATE TEMP TRIGGER refuse_receipt BEFORE INSERT ON labels "
                 "WHEN substr(NEW.artefact_id, 1, 8) = 'receipt:' BEGIN SELECT RAISE(ABORT, 'invented'); END")
    with pytest.raises(sqlite3.IntegrityError, match="invented"):
        _persist(conn, "r2", stored)
    assert conn.execute("SELECT COUNT(*) FROM receipts WHERE id='r2'").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM verdicts WHERE receipt_id='r2'").fetchone()[0] == 0


# ================================================================ DONE 2: backfill, idempotent

def test_existing_rows_are_backfilled_and_backfill_is_idempotent(conn, checkset):
    hid = f"hidden-check:{checkset.hash}:{HIDDEN_ID}"
    labels = LabelStore(conn)
    # rows recorded before minting existed: no label, or a looser one written by someone else
    conn.execute("DELETE FROM labels")
    add_receipt(conn, "old1", RECEIPT)
    add_receipt(conn, "old2", RECEIPT + " ")
    for aid, found, parents in (("receipt:old2", "[]", "[]"), (hid, '["term:invented"]', '["task"]')):
        conn.execute("INSERT OR REPLACE INTO labels(artefact_id,repo_class,content_hash,findings_json,"
                     "derived_from_json) VALUES(?,?,?,?,?)", (aid, "public", "00" * 32, found, parents))
    assert derive(labels, artefact_id="x", inputs=[hid], data=b"x").repo_class is RepoClass.PUBLIC

    for _ in range(2):
        checkstore.mint_hidden_check_labels(conn)
        V.mint_receipt_labels(conn)
    rows = label_rows(conn)
    assert (hid, "sensitive", content_hash(HIDDEN_NEW.encode()), '["term:invented"]', '["task"]') in rows
    assert ("receipt:old1", "sensitive", content_hash(RECEIPT.encode()), "[]", "[]") in rows
    assert ("receipt:old2", "sensitive", content_hash((RECEIPT + " ").encode()), "[]", "[]") in rows
    assert derive(labels, artefact_id="y", inputs=[hid], data=b"y").repo_class is RepoClass.SENSITIVE

    # a third run, and a receipt store / freeze that calls them, change nothing
    before = label_rows(conn, "hidden-check:") + label_rows(conn, "receipt:")
    checkstore.mint_hidden_check_labels(conn)
    V.mint_receipt_labels(conn)
    freeze(conn, task_id="toy", requirements=REQUIREMENTS, checks=CHECKS, files=dict(CHECK_FILES))
    assert label_rows(conn, "hidden-check:") + label_rows(conn, "receipt:") == before


def test_storing_a_new_receipt_backfills_older_ones(conn):
    add_receipt(conn, "old", RECEIPT)
    _persist(conn, "new", {"receipt": {"task_id": "t-invented"}, "evidence": {}})
    checkstore.backfill_never_leaving(conn)
    assert [r[0] for r in label_rows(conn, "receipt:")] == ["receipt:new", "receipt:old"]


# ================================================================ DONE 3: a gzipped copy declaring its parent

def _derived_artifact(env, data, parent):
    h = env.store.put(data)
    index.record(env.conn, env.store, h, kind="dataset", label="sensitive", origin="local:cli")
    lab = derive(env.labels, artefact_id=index.label_id(h), inputs=[parent], data=data)
    assert lab.repo_class is RepoClass.SENSITIVE              # the minted parent makes it sensitive
    T.scan_artifact(env.conn, env.store, h, scanners=NULL_SCANNER, clock=lambda: NOW - 1)
    return h, env.labels.get(index.label_id(h))


@pytest.mark.parametrize("kind", ["hidden-check", "receipt"])
def test_a_gzipped_copy_declaring_its_parent_is_refused_before_blob_has_and_before_send(env, checkset, kind):
    if kind == "hidden-check":
        parent, inner = f"hidden-check:{checkset.hash}:{HIDDEN_ID}", HIDDEN_NEW.encode()
    else:
        add_receipt(env.conn, "r9", RECEIPT)
        _persist(env.conn, "r10", {"receipt": {}, "evidence": {}})     # stores r10
        checkstore.backfill_never_leaving(env.conn)                    # and the backfill labels r9
        parent, inner = "receipt:r9", RECEIPT.encode()
    assert env.labels.get(parent).repo_class is RepoClass.SENSITIVE
    gz = gzip.compress(inner, mtime=0)
    assert inner not in gz                                       # the byte matcher cannot see it
    h, lab = _derived_artifact(env, gz, parent)
    assert parent in lab.derived_from

    # transfer: refused before blob/has, nothing sent, nothing logged
    assert h not in env.allowed()
    with pytest.raises(T.TransferRefused) as e:
        env.upload(h, allowed={h})
    assert e.value.reason == G.NEVER_LEAVES
    no_bytes_left(env)

    # gateway: the artifact, a slice of it, and a summary derived from it, even with a declassified grant
    summary = b"invented summary"
    derive(env.labels, artefact_id="summary", inputs=[lab.artefact_id], data=summary)
    sl, piece = T.label_slice(env.labels, env.store, h, 0)
    env.grant([h, content_hash(summary), sl.content_hash], declassified=True)
    for seg in (Segment(lab.artefact_id, gz), Segment(sl.artefact_id, piece), Segment("summary", summary)):
        r = env.gw.send("w", [seg], purpose="dhca:blob/put")
        assert (r.sent, r.reason) == (False, G.NEVER_LEAVES)
    assert env.bridge.requests == []
    assert [d for d in env.decisions() if d[0] == "sent"] == []


# ================================================================ DONE 4: verdict output byte-identical

def _canon(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _without_durations(row: tuple) -> tuple:
    """A stored receipts row whose receipt_json (index 5) is split into the text without its "timing" member and
    the ids of the checks that member times. ``verify`` stores each check's wall-clock duration there, outside the
    hashed body (docs/ORACLE.md, step 7); it follows the machine's load, not minting (LABELS-5). The stored text is
    canonical JSON, so nothing but the durations is left out of the comparison."""
    doc = json.loads(row[5])
    assert _canon(doc) == row[5]
    timing = doc.pop("timing")
    return (*row[:5], _canon(doc), sorted(timing), *row[6:])


def _outcome(conn, toy, commit):
    cs = freeze(conn, task_id="toy", requirements=REQUIREMENTS, checks=CHECKS, files=dict(CHECK_FILES))
    out = V.verify(conn, toy.repo, cs, commit, allow_unsandboxed=True)
    rows = (
        [_without_durations(tuple(r)) for r in conn.execute(
            "SELECT id, task_id, candidate_commit, checkset_hash, env_hash, receipt_json, subject_hash FROM receipts"
            " ORDER BY id")],
        [tuple(r) for r in conn.execute("SELECT * FROM verdicts ORDER BY receipt_id")],
        [tuple(r) for r in conn.execute("SELECT receipt_id, label, confidence, rule, evidence_json FROM attributions"
                                        " ORDER BY id")],
    )
    return (out.receipt_id, out.verdict, out.reasons, out.attribution, out.receipt, render_feedback(out),
            out.notes, out.advisories, rows)


def test_verdict_output_is_byte_identical_with_and_without_minting(toy, monkeypatch):
    commit = toy.candidate(CANDIDATES["hardcoded"])
    with_labels = db.connect(":memory:")
    without = db.connect(":memory:")
    try:
        minted = _outcome(with_labels, toy, commit)
        with monkeypatch.context() as m:
            m.setattr(checkstore, "mint_hidden_check_labels", lambda conn: None)
            m.setattr(V, "mint_receipt_labels", lambda *a, **k: None)
            plain = _outcome(without, toy, commit)
        assert minted == plain
        assert repr(minted).encode() == repr(plain).encode()
        assert label_rows(without, "receipt:") == [] and label_rows(without, "hidden-check:") == []
        rid = minted[0]
        text = with_labels.execute("SELECT receipt_json FROM receipts WHERE id=?", (rid,)).fetchone()[0]
        assert label_rows(with_labels, "receipt:") == [(f"receipt:{rid}", "sensitive", content_hash(text.encode()),
                                                        "[]", "[]")]
        assert len(label_rows(with_labels, "hidden-check:")) == 1
    finally:
        with_labels.close()
        without.close()


# ================================================================ DONE 5: no collision with the artifact mirror

def test_minted_rows_do_not_touch_the_artifact_mirror_triggers(env, checkset):
    add_receipt(env.conn, "r1", RECEIPT)
    V.mint_receipt_labels(env.conn)
    minted = label_rows(env.conn, "hidden-check:") + label_rows(env.conn, "receipt:")
    assert len(minted) == 2 and not any(r[0].startswith("artifact:") for r in minted)
    assert env.conn.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0] == 0   # no index row was needed
    # the mirror triggers still guard artifact:* rows
    with pytest.raises(sqlite3.IntegrityError, match="artifact label differs from index"):
        env.labels.put(Label("artifact:" + "ab" * 32, RepoClass.SENSITIVE, "ab" * 32))
    h = env.artifact(b"invented public")
    with pytest.raises(sqlite3.IntegrityError, match="artifact label differs from index"):
        env.labels.put(Label(index.label_id(h), RepoClass.SENSITIVE, h))
    # and an artifact indexed after minting is unaffected by the minted rows
    assert env.labels.get(index.label_id(h)).derived_from == () and h in env.allowed()


# ================================================================ SEC.1 rule 2: written by SQL, no privacy import

def test_the_oracle_writes_the_rows_without_importing_privacy():
    for mod in (checkstore, V):
        tree = ast.parse(open(mod.__file__, encoding="utf-8").read())
        names = [n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)] + \
                [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names]
        assert not any("privacy" in n for n in names), mod.__name__
    assert checkstore.HIDDEN_CHECK_LABEL_PREFIX == G.HIDDEN_CHECK_PREFIX
    assert V.RECEIPT_LABEL_PREFIX == G.RECEIPT_PREFIX
