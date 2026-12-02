"""T11: recording and labelling coordinator-written artifacts. Invented data only."""
import array

import pytest

from hera.artifacts import index
from hera.artifacts.store import LocalArtifactStore
from hera.dacp import labels as L
from hera.dacp import records, tensorfile
from hera.privacy.gateway import Gateway
from hera.privacy.grants import GrantStore
from hera.privacy.labels import LabelStore
from hera.privacy.scanners import BLOCKING, default_scanners
from hera.types import Label, RepoClass

NOW = 1000.0
H = "ab" * 32


@pytest.fixture
def env(conn, tmp_path):
    store = LocalArtifactStore(tmp_path / "store")
    gw = Gateway(conn, LabelStore(conn), GrantStore(conn), {}, scanners=default_scanners(), blocking=BLOCKING,
                 resolver=lambda h, p: ["10.0.0.5"], clock=lambda: NOW)
    return conn, store, gw


def parent(env, cls=RepoClass.PUBLIC, data=b"parent bytes"):
    conn, store, _ = env
    h = store.put(data)
    index.record(conn, store, h, kind="dataset", label=cls, origin="local:cli")
    return index.label_id(h), h


def rec():
    # not the job manifest: its field `tokens_train` + a hash trips `secret:generic_assignment` (see ledger)
    return records.HeadAnnouncement(job="cd" * 32, checkpoint="ef" * 32, round=1, seq=1, coordinator_id="coord-a",
                                    salt=0)


def count(conn):
    return conn.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0]


def test_record_public_refuses_a_non_public_parent(env):
    conn, store, _ = env
    pid, _ = parent(env, RepoClass.PERSONAL)
    before = count(conn)
    with pytest.raises(L.LabelRefused):
        L.record_public(conn, store, b"child", kind="config", parents=[pid])
    assert count(conn) == before
    from hera.dhca.transfer import content_hash
    assert index.get(conn, content_hash(b"child")) is None


def test_record_public_refuses_an_unlabelled_parent(env):
    conn, store, _ = env
    with pytest.raises(L.LabelRefused):
        L.record_public(conn, store, b"child", kind="config", parents=["artifact:" + H])
    with pytest.raises(L.LabelRefused):
        L.record_public(conn, store, b"child", kind="config", parents=["slice:" + H])


def test_record_public_labels_and_derives(env):
    conn, store, _ = env
    pid, _ = parent(env)
    h = L.record_public(conn, store, b"child", kind="config", parents=[pid])
    lab = LabelStore(conn).get(index.label_id(h))
    assert lab.repo_class is RepoClass.PUBLIC and lab.derived_from == (pid,)
    assert index.get(conn, h)["origin"] == L.ORIGIN
    L.require_public(conn, [h])


def test_put_record_salts_until_clean(env, monkeypatch):
    conn, store, gw = env
    real = L.blocked_by

    def fake(g):
        inner = real(g)
        seen = []

        def blocked(data):
            try:
                salt = records.decode(data).salt
            except Exception:
                return inner(data)           # the JSON-quoted digest
            seen.append(salt)
            return salt < 2
        return blocked
    monkeypatch.setattr(L, "blocked_by", fake)
    h, salted = L.put_record(conn, store, gw, rec(), kind="config", parents=[])
    assert salted.salt == 2
    assert records.decode(store.get(h)).salt == 2
    row = index.get(conn, h)
    assert row["label"] == "public" and row["kind"] == "config" and row["origin"] == "local:dacp"
    assert row["scanned_at"] is not None


def test_scan_raises_unsendable_when_the_scanner_blocks_the_body(env):
    conn, store, gw = env
    body = b"config\nAWS_SECRET_ACCESS_KEY=AKIAIOSFODNN7EXAMPLE\nghp_" + b"a1B2c3D4e5" * 4 + b"\n"
    h = L.record_public(conn, store, body, kind="config", parents=[])
    with pytest.raises(L.Unsendable) as e:
        L.scan(conn, store, gw, h)
    assert e.value.content_hash == h


def test_put_tensors_is_scanned_and_public(env):
    conn, store, gw = env
    t = {"l0.q_proj.b": ((2,), array.array("f", [1.0, 2.0]))}
    h = L.put_tensors(conn, store, gw, t, kind="checkpoint", parents=[])
    row = index.get(conn, h)
    assert row["label"] == "public" and row["scanned_at"] is not None
    assert tensorfile.decode(store.get(h))[0]["l0.q_proj.b"][1].tolist() == [1.0, 2.0]


def test_record_root_needs_a_human(env):
    conn, store, _ = env
    h = store.put(b"base model tree")
    with pytest.raises(ValueError):
        L.record_root(conn, store, h, kind="dataset", declared_public_by="rule:x")
    with pytest.raises(ValueError):
        L.record_root(conn, store, h, kind="dataset", declared_public_by="human:")
    assert index.get(conn, h) is None
    L.record_root(conn, store, h, kind="dataset", declared_public_by="human:connor")
    lab = LabelStore(conn).get(index.label_id(h))
    assert lab.repo_class is RepoClass.PUBLIC and lab.derived_from == ("dacp-import:human:connor",)
    assert index.get(conn, h)["origin"] == "local:dacp-import"


def test_labels_never_get_looser(env):
    conn, store, _ = env
    data = b"already proprietary"
    h = store.put(data)
    index.record(conn, store, h, kind="dataset", label=RepoClass.PROPRIETARY, origin="local:cli")
    assert L.record_public(conn, store, data, kind="dataset", parents=[]) == h
    assert LabelStore(conn).get(index.label_id(h)).repo_class is RepoClass.PROPRIETARY
    with pytest.raises(L.LabelRefused):
        L.require_public(conn, [h])
    with pytest.raises(L.LabelRefused):
        L.require_public(conn, ["cd" * 32])
