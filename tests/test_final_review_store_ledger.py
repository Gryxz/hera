"""Regressions from the final review of the store, ledger and artifact gc."""
from __future__ import annotations

import os
import sqlite3
import threading
import time

import pytest

from hera.artifacts import gc, index
from hera.artifacts.store import ArtifactNotFound, LocalArtifactStore
from hera.config import Budget, TierPrice
from hera.ledger import BudgetExceeded, Ledger
from hera.store.db import connect
from hera.types import Usage

PRICES = {"cheap": TierPrice(input=1, output=1, cache_read=1, cache_write=1)}


def _age(path, days=10):
    old = time.time() - days * 86400
    os.utime(path, (old, old), follow_symlinks=False)


# ---- ledger: a failed record() must never let release() erase a billed call

def test_release_after_failed_record_keeps_the_hold(tmp_path):
    p = tmp_path / "s.db"
    conn = connect(p)
    conn.execute("PRAGMA busy_timeout=100")
    led = Ledger(conn, Budget(), PRICES)
    held = led.reserve(task_id="t", tier="cheap", estimate_usd=0.5)
    other = connect(p)
    other.execute("BEGIN IMMEDIATE")            # another process holds the write lock
    with pytest.raises(sqlite3.OperationalError):
        led.record(tier="cheap", usage=Usage(input_tokens=10, output_tokens=10), task_id="t",
                   reservation_id=held)
    other.execute("COMMIT")
    led.release(held)                           # base.py's except path
    assert conn.execute("SELECT COUNT(*) FROM spend_reservations").fetchone()[0] == 1
    assert led._held_task("t") == pytest.approx(0.5)     # still counted against the caps


def test_release_still_drops_an_unsent_reservation(tmp_path):
    conn = connect(tmp_path / "s.db")
    led = Ledger(conn, Budget(), PRICES)
    held = led.reserve(task_id="t", tier="cheap", estimate_usd=0.5)
    led.release(held)
    assert conn.execute("SELECT COUNT(*) FROM spend_reservations").fetchone()[0] == 0


def test_reused_reservation_id_after_a_recorded_call_is_releasable(tmp_path):
    conn = connect(tmp_path / "s.db")
    led = Ledger(conn, Budget(), PRICES)
    a = led.reserve(task_id="t", tier="cheap", estimate_usd=0.1)
    led.record(tier="cheap", usage=Usage(), task_id="t", reservation_id=a)
    b = led.reserve(task_id="t", tier="cheap", estimate_usd=0.1)
    led.release(b)                              # b may reuse a's rowid
    assert conn.execute("SELECT COUNT(*) FROM spend_reservations").fetchone()[0] == 0


# ---- ledger: a lock at construction must not disable reservations for good

def test_lock_at_construction_does_not_disable_reservations(tmp_path):
    p = tmp_path / "s.db"
    connect(p).close()                          # migrated store, no spend_reservations table yet
    holder = connect(p)
    holder.execute("BEGIN IMMEDIATE")
    b = sqlite3.connect(str(p), isolation_level=None, timeout=0.1)
    led = Ledger(b, Budget(), PRICES)
    assert led._reservations is False
    holder.execute("COMMIT")
    assert led.reserve(task_id="t", tier="cheap", estimate_usd=0.01) is not None


def test_read_only_store_still_fails_closed(tmp_path):
    p = tmp_path / "s.db"
    connect(p).close()
    ro = sqlite3.connect(f"file:{p}?mode=ro", uri=True, isolation_level=None)
    led = Ledger(ro, Budget(), PRICES)
    with pytest.raises(BudgetExceeded):
        led.reserve(task_id="t", tier="cheap", estimate_usd=0.01)


# ---- gc: an indexed candidate re-put after plan() is kept

def test_gc_keeps_indexed_candidate_reput_after_plan(tmp_path):
    conn = connect(tmp_path / "s.db")
    st = LocalArtifactStore(tmp_path / "arts")
    h = st.put(b"payload")
    index.record(conn, st, h, kind="dataset", label="public", origin="local:t")
    _age(st.object_path(h))
    p = gc.plan(conn, st)
    assert [(c.kind, c.ident) for c in p.candidates] == [("indexed", h)]
    assert st.put(b"payload") == h              # producer re-puts: mtime renewed
    removed, skipped = gc.apply(conn, p)
    assert removed == [] and len(skipped) == 1
    assert st.get(h) == b"payload"
    assert conn.execute("SELECT 1 FROM artifacts WHERE hash=?", (h,)).fetchone()


def test_gc_still_removes_old_indexed_candidate(tmp_path):
    conn = connect(tmp_path / "s.db")
    st = LocalArtifactStore(tmp_path / "arts")
    h = st.put(b"old")
    index.record(conn, st, h, kind="dataset", label="public", origin="local:t")
    _age(st.object_path(h))
    removed, skipped = gc.apply(conn, gc.plan(conn, st))
    assert [c.ident for c in removed] == [h] and skipped == []
    assert not st.has(h)
    assert conn.execute("SELECT 1 FROM artifacts WHERE hash=?", (h,)).fetchone() is None


# ---- gc: a put() racing the unindexed unlink never returns a hash for a deleted object

def test_put_racing_gc_unlink_ends_with_the_object_stored(tmp_path, monkeypatch):
    conn = connect(tmp_path / "s.db")
    st = LocalArtifactStore(tmp_path / "arts")
    h = st.put(b"orphan")
    _age(st.object_path(h))
    p = gc.plan(conn, st)
    assert [(c.kind, c.ident) for c in p.candidates] == [("unindexed", h)]
    real_unlink = os.unlink
    put_result = {}
    threads = []

    def racing_unlink(path, *a, **k):
        if str(path) == str(st.object_path(h)) and not threads:
            # a second store instance (as another process would have) puts the same bytes now
            other = LocalArtifactStore(tmp_path / "arts")
            t = threading.Thread(target=lambda: put_result.setdefault("h", other.put(b"orphan")))
            threads.append(t)
            t.start()
            t.join(0.3)                          # without the lock it finishes here, pre-unlink
        return real_unlink(path, *a, **k)

    monkeypatch.setattr(gc.os, "unlink", racing_unlink)
    gc.apply(conn, p)
    monkeypatch.setattr(gc.os, "unlink", real_unlink)
    threads[0].join(5)
    assert put_result.get("h") == h
    try:
        assert st.get(h) == b"orphan"           # put returned the hash: the object must exist
    except ArtifactNotFound:
        pytest.fail("put() returned a hash for an object gc deleted")
    index.record(conn, st, h, kind="dataset", label="public", origin="local:t")
