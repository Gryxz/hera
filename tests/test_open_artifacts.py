"""Open bugs in src/hera/artifacts/ (store, gc, index, manifest). Invented data only."""
import os
import time

import pytest

from hera.artifacts import TreeError, gc, index, manifest
from hera.artifacts.store import LocalArtifactStore
from hera.store import db

DAY = 24 * 3600


@pytest.fixture
def store(tmp_path):
    return LocalArtifactStore(tmp_path / "artifacts")


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "state.sqlite")
    yield c
    c.close()


def _age(path, seconds=3 * DAY):
    t = time.time() - seconds
    os.utime(path, (t, t), follow_symlinks=False)


def _commit(c):
    if c.in_transaction:
        c.commit()


@pytest.mark.xfail(strict=True, reason='OPEN BUG ARTIFACTS-1: gc.apply re-check ignores tree membership, so a member of a tree pinned/referenced after plan() is deleted')
def test_gc_apply_deletes_member_of_tree_pinned_after_plan(conn, store, tmp_path):
    # An old tree and its old member, neither rooted when gc plans.
    d = tmp_path / "tree"
    d.mkdir()
    (d / "m.txt").write_bytes(b"invented member bytes")
    tree = store.put_tree(d)
    member = manifest.load_tree(store, tree)[0]["sha256"]
    index.record(conn, store, tree, kind="manifest", label="public", origin="local:test")
    for h in (tree, member):
        _age(store.object_path(h))
    p = gc.plan(conn, store)
    assert {c.ident for c in p.candidates} >= {tree, member}
    # Between plan and apply the tree becomes a root (pinned). Its members are now roots too.
    index.pin(conn, tree, "keep", actor="human:test")
    _commit(conn)
    gc.apply(conn, p)
    assert store.has(tree)
    assert store.has(member), "gc deleted a member of a pinned tree"


@pytest.mark.xfail(strict=True, reason='OPEN BUG ARTIFACTS-2: gc.apply deletes temp/.part candidates without re-checking mtime, killing a transfer that resumed after plan()')
def test_gc_apply_deletes_part_file_that_resumed_after_plan(conn, store):
    part = store.tmp_dir / ("ab" * 32 + ".part")
    part.write_bytes(b"first slice")
    _age(part)
    p = gc.plan(conn, store)
    assert any(c.kind == "temp" and c.path == part for c in p.candidates)
    # The transfer resumes: a new slice is appended, so the .part has a fresh mtime again.
    with open(part, "ab") as f:
        f.write(b"second slice")
    gc.apply(conn, p)
    assert part.exists(), "gc deleted a .part that was receiving slices (fresh mtime)"


@pytest.mark.xfail(strict=True, reason="OPEN BUG ARTIFACTS-3: put_tree allows manifests over MAX_MANIFEST_BYTES but gc then ignores their members, deleting a pinned tree's files")
def test_gc_deletes_members_of_pinned_tree_with_large_manifest(conn, store, tmp_path, monkeypatch):
    # Simulate a tree with ~500k files (manifest > MAX_MANIFEST_BYTES) with a small limit.
    monkeypatch.setattr(manifest, "MAX_MANIFEST_BYTES", 150)
    d = tmp_path / "big"
    d.mkdir()
    for i in range(3):
        (d / f"file{i}.bin").write_bytes(b"invented row %d" % i)
    try:
        tree = store.put_tree(d)
    except TreeError:
        return  # refusing such a tree at put time would also be a fix
    members = [e["sha256"] for e in manifest.load_tree(store, tree)]
    index.record(conn, store, tree, kind="dataset", label="public", origin="local:test")
    index.pin(conn, tree, "keep", actor="human:test")
    _commit(conn)
    for h in [tree, *members]:
        _age(store.object_path(h))
    p = gc.plan(conn, store)
    doomed = {c.ident for c in p.candidates} & set(members)
    assert not doomed, "members of a pinned tree are gc candidates"


@pytest.mark.xfail(strict=True, reason="OPEN BUG ARTIFACTS-4: _check_set compares casefold-only file keys with re-NFC'd dir keys, missing file/dir conflicts")
def test_manifest_accepts_path_that_is_both_file_and_directory_after_casefold():
    h = "0" * 64
    # U+01F0 casefolds to "j" + U+030C (not NFC); the directory check re-applies NFC, the file
    # check does not, so the two never compare equal and the conflict is missed.
    with pytest.raises(TreeError):
        manifest.encode_manifest([
            {"path": "ǰ", "sha256": h, "size": 0},
            {"path": "ǰ/x", "sha256": h, "size": 0},
        ])


@pytest.mark.xfail(strict=True, reason='OPEN BUG ARTIFACTS-5: check_path has no component length limit; materialize raises raw OSError (ENAMETOOLONG), not TreeError')
def test_materialize_overlong_component_escapes_as_oserror(store, tmp_path):
    # check_path accepts any component length; a hostile manifest (e.g. a tree a coordinator sends
    # a worker, whose runtime only catches ArtifactNotFound/ArtifactCorrupt/TreeError) then makes
    # materialize raise a raw OSError (ENAMETOOLONG) instead of TreeError.
    member = store.put(b"invented")
    tree = store.put(manifest.encode_manifest([{"path": "a" * 300, "sha256": member, "size": 8}]))
    with pytest.raises(TreeError):
        manifest.materialize(store, tree, tmp_path / "dest")
