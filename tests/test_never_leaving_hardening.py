"""W4.5c: never-leaving label hardening (W4.5b review follow-ups)."""
from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest

import hera
from hera.oracle import checkstore, verify as V
from hera.oracle.checkstore import freeze
from hera.privacy.labels import LabelStore, content_hash
from hera.types import Label, RepoClass, Verdict

from test_dhca_transfer import add_receipt
from toyrepo import CHECK_FILES, CHECKS, REQUIREMENTS

SRC = Path(hera.__file__).resolve().parent
RECEIPT = '{"evidence":{"notes":["invented"]},"receipt":{"task_id":"t-invented","verdict":"PASS"}}'


def rows(conn, prefix):
    return [tuple(r) for r in conn.execute(
        "SELECT artefact_id, repo_class, content_hash FROM labels WHERE artefact_id LIKE ? ORDER BY 1", (prefix + "%",))]


def _persist(conn, rid):
    receipt = SimpleNamespace(task_id="t-invented", candidate_commit="c0", checkset_hash="cd" * 32)
    V._persist(conn, receipt, rid, "e0", {"receipt": {"task_id": "t-invented"}, "evidence": {}},
               Verdict.PASS, (), None, ())


# (1) put refuses a non-sensitive never-leaving label
@pytest.mark.parametrize("aid", ["hidden-check:abc:c1", "receipt:r1"])
@pytest.mark.parametrize("cls", [RepoClass.PUBLIC, RepoClass.PERSONAL, RepoClass.PROPRIETARY, None])
def test_put_refuses_a_loose_never_leaving_label(conn, aid, cls):
    with pytest.raises(ValueError):
        LabelStore(conn).put(Label(aid, cls, "00" * 32))
    assert rows(conn, "") == []


def test_put_still_accepts_sensitive_never_leaving_and_other_ids(conn):
    s = LabelStore(conn)
    s.put(Label("receipt:r1", RepoClass.SENSITIVE, "00" * 32))
    s.put(Label("other:1", RepoClass.PUBLIC, "00" * 32))
    assert len(rows(conn, "")) == 2


# (2) the only SQL writers of the labels table
def test_only_known_modules_write_the_labels_table():
    pat = re.compile(r"(INSERT|UPDATE|REPLACE)(\s+OR\s+\w+)?(\s+INTO)?\s+labels\b|DELETE\s+FROM\s+labels\b", re.I)
    found = sorted(str(p.relative_to(SRC)) for p in SRC.rglob("*.py") if pat.search(p.read_text()))
    assert found == ["oracle/checkstore.py", "oracle/verify.py", "privacy/labels.py"]


# (3) backfill_never_leaving
def test_backfill_is_safe_with_nothing_recorded_and_idempotent(conn, hera_home):
    checkstore.backfill_never_leaving(conn)
    assert rows(conn, "") == []
    freeze(conn, task_id="toy", requirements=REQUIREMENTS, checks=CHECKS, files=dict(CHECK_FILES))
    add_receipt(conn, "old", RECEIPT)
    conn.execute("DELETE FROM labels")
    checkstore.backfill_never_leaving(conn)
    first = rows(conn, "")
    assert len(first) == 2 and not conn.in_transaction
    checkstore.backfill_never_leaving(conn)
    assert rows(conn, "") == first


def test_backfill_is_one_transaction(conn, monkeypatch):
    add_receipt(conn, "old", RECEIPT)
    conn.execute("DELETE FROM labels")
    monkeypatch.setattr(V, "mint_receipt_labels", lambda c, *a: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        checkstore.backfill_never_leaving(conn)
    assert not conn.in_transaction and rows(conn, "") == []


# (4) stale hash refreshed on an already-sensitive row
def test_mint_receipt_labels_refreshes_a_stale_hash(conn):
    add_receipt(conn, "r1", RECEIPT)
    V.mint_receipt_labels(conn)
    conn.execute("UPDATE labels SET content_hash='00' WHERE artefact_id='receipt:r1'")
    V.mint_receipt_labels(conn, "r1")
    assert rows(conn, "receipt:") == [("receipt:r1", "sensitive", content_hash(RECEIPT.encode()))]


# (5) scoped mint; backfill never runs in, nor breaks, a verdict write
def test_persist_labels_only_the_new_receipt_and_ignores_backfill_errors(conn, monkeypatch):
    add_receipt(conn, "old", RECEIPT)
    monkeypatch.setattr(checkstore, "backfill_never_leaving", lambda c: (_ for _ in ()).throw(RuntimeError("boom")))
    _persist(conn, "new")
    assert [r[0] for r in rows(conn, "receipt:")] == ["receipt:new"]
    assert conn.execute("SELECT COUNT(*) FROM verdicts WHERE receipt_id='new'").fetchone()[0] == 1
