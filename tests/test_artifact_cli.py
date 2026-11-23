"""`hera artifact put/get/ls/verify/gc` (docs/ARTIFACTS.md W1.4, acceptance 16 to 18)."""
import os
import time

import pytest

from hera import cli, paths
from hera.artifacts import index
from hera.artifacts.store import LocalArtifactStore
from hera.store import db

DAY = 24 * 3600


@pytest.fixture
def home(hera_home):
    assert cli.main(["init"]) == 0
    return hera_home


def run(capsys, *args):
    code = cli.main(["artifact", *args])
    out = capsys.readouterr()
    return code, out.out, out.err


def put(capsys, path, *args):
    code, out, _ = run(capsys, "put", str(path), *args)
    assert code == 0
    return out.strip()


def age(store, h, seconds):
    p = store.object_path(h)
    t = time.time() - seconds
    os.utime(p, (t, t))


def dbc():
    return db.connect(paths.db_path())


def test_put_file_get_roundtrip(home, tmp_path, capsys):
    src = tmp_path / "a.bin"
    src.write_bytes(b"invented bytes" * 1000)
    h = put(capsys, src)
    assert len(h) == 64
    dest = tmp_path / "out.bin"
    assert run(capsys, "get", h, str(dest))[0] == 0
    assert dest.read_bytes() == src.read_bytes()
    assert run(capsys, "get", h, str(dest))[0] == 1          # no overwrite


def test_put_directory_makes_tree_and_get_tree(home, tmp_path, capsys):
    d = tmp_path / "t"
    (d / "sub").mkdir(parents=True)
    (d / "x.txt").write_bytes(b"one")
    (d / "sub" / "y.txt").write_bytes(b"two")
    h = put(capsys, d, "--kind", "weights", "--label", "personal")
    dest = tmp_path / "back"
    assert run(capsys, "get", h, str(dest), "--tree")[0] == 0
    assert (dest / "x.txt").read_bytes() == b"one"
    assert (dest / "sub" / "y.txt").read_bytes() == b"two"
    assert put(capsys, d) == h
    conn = dbc()
    assert conn.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0] == 3
    assert index.get(conn, h)["kind"] == "weights"


def test_ls_lists_kind_size_label(home, tmp_path, capsys):
    f = tmp_path / "c.json"
    f.write_bytes(b"{}")
    h = put(capsys, f, "--kind", "config", "--label", "public")
    code, out, _ = run(capsys, "ls")
    assert code == 0
    fields = out.strip().split("\t")
    assert fields[:4] == [h, "config", "2", "public"]
    assert run(capsys, "ls", "--kind", "weights")[1] == ""


def test_put_without_label_is_sensitive(home, tmp_path, capsys):
    f = tmp_path / "u.bin"
    f.write_bytes(b"unlabelled")
    h = put(capsys, f)
    conn = dbc()
    assert index.get(conn, h)["label"] == "sensitive"
    assert conn.execute("SELECT repo_class FROM labels WHERE artefact_id=?",
                        (index.label_id(h),)).fetchone()[0] == "sensitive"


def test_verify_ok_and_corrupt(home, tmp_path, capsys):
    f = tmp_path / "v.bin"
    f.write_bytes(b"verify me")
    h = put(capsys, f)
    code, out, _ = run(capsys, "verify", h)
    assert (code, out.strip()) == (0, f"{h} ok")
    assert run(capsys, "verify", "--all")[0] == 0
    p = LocalArtifactStore().object_path(h)
    os.chmod(p, 0o644)
    p.write_bytes(b"verify mE")
    code, out, _ = run(capsys, "verify", h)
    assert code != 0 and "corrupt" in out
    code, out, _ = run(capsys, "verify", "--all")
    assert code != 0 and f"{h} corrupt" in out
    code, _, err = run(capsys, "get", h, str(tmp_path / "bad"))
    assert code != 0 and not (tmp_path / "bad").exists()


def test_verify_bad_arguments(home, capsys):
    assert run(capsys, "verify")[0] == 1
    assert run(capsys, "verify", "xyz")[0] == 1
    assert run(capsys, "verify", "0" * 64)[0] == 1


def make_old(tmp_path, capsys, data, label="public"):
    f = tmp_path / f"f{abs(hash(data))}.bin"
    f.write_bytes(data)
    h = put(capsys, f, "--label", label)
    age(LocalArtifactStore(), h, 3 * DAY)
    return h


def test_gc_dry_run_changes_nothing(home, tmp_path, capsys):
    h = make_old(tmp_path, capsys, b"old unreferenced")
    store = LocalArtifactStore()
    stale = store.tmp_dir / "stale.tmp"
    stale.write_bytes(b"x")
    os.utime(stale, (time.time() - 3 * DAY,) * 2)
    code, out, _ = run(capsys, "gc")
    assert code == 0 and h in out and "stale.tmp" in out and "dry run" in out
    assert store.has(h) and stale.exists()
    assert index.get(dbc(), h) is not None


def test_gc_apply_removes_old_unreferenced_and_stale_tmp(home, tmp_path, capsys):
    h = make_old(tmp_path, capsys, b"old unreferenced")
    store = LocalArtifactStore()
    orphan = store.put(b"object with no index row")
    age(store, orphan, 3 * DAY)
    stale = store.tmp_dir / "stale.tmp"
    stale.write_bytes(b"x")
    os.utime(stale, (time.time() - 3 * DAY,) * 2)
    fresh = store.tmp_dir / "fresh.part"
    fresh.write_bytes(b"x")
    assert run(capsys, "gc", "--apply")[0] == 0
    assert not store.has(h) and not store.has(orphan) and not stale.exists()
    assert fresh.exists()
    assert index.get(dbc(), h) is None


def test_gc_keeps_young_pinned_and_pinned_tree_members(home, tmp_path, capsys):
    store = LocalArtifactStore()
    young = tmp_path / "young.bin"
    young.write_bytes(b"young")
    hy = put(capsys, young)                                   # fresh mtime
    pinned = make_old(tmp_path, capsys, b"pinned one")
    d = tmp_path / "tree"
    d.mkdir()
    (d / "m.txt").write_bytes(b"member of pinned tree")
    tree = put(capsys, d)
    from hera.artifacts import manifest
    member = manifest.load_tree(store, tree)[0]["sha256"]
    for h in (tree, member):
        age(store, h, 3 * DAY)
    conn = dbc()
    index.pin(conn, pinned, "keep", actor="human:test")
    index.pin(conn, tree, "keep-tree", actor="human:test")
    conn.commit()
    conn.close()
    assert run(capsys, "gc", "--apply")[0] == 0
    for h in (hy, pinned, tree, member):
        assert store.has(h), h
        assert index.get(dbc(), h) is not None


def test_gc_keeps_artifact_referenced_from_referencing_tables(home, tmp_path, capsys, monkeypatch):
    kept = make_old(tmp_path, capsys, b"referenced by a ledger row")
    gone = make_old(tmp_path, capsys, b"not referenced by anything")
    conn = dbc()
    conn.execute("CREATE TABLE test_only_refs(id INTEGER PRIMARY KEY, "
                 "artifact_hash TEXT REFERENCES artifacts(hash) ON DELETE RESTRICT)")
    conn.execute("INSERT INTO test_only_refs(artifact_hash) VALUES(?)", (kept,))
    conn.commit()
    conn.close()
    monkeypatch.setattr(index, "REFERENCING_TABLES", (("test_only_refs", "artifact_hash"),))
    assert run(capsys, "gc", "--apply")[0] == 0
    store = LocalArtifactStore()
    assert store.has(kept) and index.get(dbc(), kept) is not None
    assert not store.has(gone)
