"""Artifact GC races with a concurrent put()/record() (session C finders). Invented data."""
import os
import time

import pytest

from hera.artifacts import LocalArtifactStore, gc, index
from hera.store import db

DATA = b"invented weights bytes: gc race blob\n"
OLD = time.time() - 3 * 86400


@pytest.fixture
def store(tmp_path):
    return LocalArtifactStore(tmp_path / "artifacts")


@pytest.fixture
def c(tmp_path):
    conn = db.connect(tmp_path / "state.sqlite")
    yield conn
    conn.close()


def _age(store, h):
    os.utime(store.object_path(h), (OLD, OLD))


def test_dedup_put_renews_the_grace_window(store, c):
    h = store.put(DATA)            # an orphan from an earlier crashed run
    _age(store, h)
    assert store.put(DATA) == h    # a running task re-puts the same bytes (dedup)
    assert time.time() - os.stat(store.object_path(h)).st_mtime < gc.GRACE_SECONDS
    assert h not in {cand.ident for cand in gc.plan(c, store).candidates}


def test_apply_skips_unindexed_candidate_indexed_after_plan(store, c):
    h = store.put(DATA)
    _age(store, h)
    p = gc.plan(c, store)
    assert [(cand.kind, cand.ident) for cand in p.candidates] == [("unindexed", h)]
    index.record(c, store, h, kind="dataset", label="public", origin="local:test")   # B indexes it
    removed, skipped = gc.apply(c, p)
    assert removed == [] and [s[0].ident for s in skipped] == [h]
    assert index.get(c, h) is not None and store.object_path(h).exists()


def test_apply_skips_unindexed_candidate_renewed_after_plan(store, c):
    h = store.put(DATA)
    _age(store, h)
    p = gc.plan(c, store)
    store.put(DATA)                # B re-puts between plan and apply, has not recorded yet
    removed, skipped = gc.apply(c, p)
    assert removed == [] and [s[0].ident for s in skipped] == [h]
    assert store.object_path(h).exists()


def test_apply_still_removes_an_old_orphan(store, c):
    h = store.put(DATA)
    _age(store, h)
    removed, skipped = gc.apply(c, gc.plan(c, store))
    assert [r.ident for r in removed] == [h] and skipped == []
    assert not store.object_path(h).exists()
    assert not c.in_transaction
