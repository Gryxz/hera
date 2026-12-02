"""W1.1 LocalArtifactStore (docs/ARTIFACTS.md sections 2, 4, 5 and 10). Invented data only."""
import hashlib
import os
import stat
import typing

import pytest

from hera import interfaces
from hera.artifacts import store as store_mod
from hera.artifacts import ArtifactCorrupt, ArtifactNotFound, LocalArtifactStore
from hera.privacy import labels

DATA = b"invented artifact bytes: tiny-adapter v0\n"
BAD_IDS = ["", "abc", "A" * 64, "g" * 64, "0" * 63, "0" * 65, "../" + "0" * 61,
           "0" * 64 + "\n", None, 7]


@pytest.fixture
def store(tmp_path):
    return LocalArtifactStore(tmp_path / "artifacts")


def objects(s):
    return sorted(p for p in s.objects_dir.rglob("*") if p.is_file())


def tmp_names(s):
    return sorted(p.name for p in s.tmp_dir.iterdir())


def flip_byte(path, offset=0):
    os.chmod(path, 0o644)
    raw = bytearray(path.read_bytes())
    raw[offset] ^= 0x01
    path.write_bytes(bytes(raw))


# 1 -------------------------------------------------------------------------------------------
def test_same_bytes_twice_one_object(store, tmp_path):
    a = store.put(DATA)
    b = store.put(DATA)
    src = tmp_path / "src.bin"
    src.write_bytes(DATA)
    c = store.put_file(src)
    assert a == b == c
    assert len(objects(store)) == 1
    assert tmp_names(store) == []
    assert store.put(b"other invented bytes") != a
    assert len(objects(store)) == 2


# 2 -------------------------------------------------------------------------------------------
def test_identifier_is_label_content_hash_and_path_is_fanned_out(store):
    h = store.put(DATA)
    assert h == labels.content_hash(DATA) == hashlib.sha256(DATA).hexdigest()
    assert objects(store) == [store.root / "sha256" / h[:2] / h[2:]]
    assert store.has(h) and store.verify(h)
    assert store.get(h) == DATA
    with store.open(h) as f:
        assert f.read() == DATA
    empty = store.put(b"")
    assert empty == labels.content_hash(b"") and store.get(empty) == b""


# 3 -------------------------------------------------------------------------------------------
def test_flipped_byte_fails_verify_get_and_open(store):
    h = store.put(DATA)
    flip_byte(store.object_path(h), 5)
    assert store.has(h)  # has() does not re-hash
    assert store.verify(h) is False
    with pytest.raises(ArtifactCorrupt):
        store.get(h)
    with store.open(h) as f, pytest.raises(ArtifactCorrupt):
        f.read()
    with store.open(h) as f:
        f.read(3)  # a partial read cannot know yet
        with pytest.raises(ArtifactCorrupt):
            while f.read(4096):
                pass


def test_missing_object_raises_not_found(store):
    h = labels.content_hash(b"never stored")
    assert store.has(h) is False
    with pytest.raises(ArtifactNotFound):
        store.get(h)
    with pytest.raises(KeyError):
        store.open(h)
    with pytest.raises(ArtifactNotFound):
        store.verify(h)


# 4 -------------------------------------------------------------------------------------------
def test_interrupted_write_leaves_no_object(store, tmp_path, monkeypatch):
    src = tmp_path / "big.bin"
    src.write_bytes(b"\x5a" * (3 * store_mod.BLOCK_SIZE))
    calls = {"n": 0}
    real_read = store_mod._read

    def failing_read(fd, n):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("simulated interruption mid-stream")
        return real_read(fd, n)

    monkeypatch.setattr(store_mod, "_read", failing_read)
    with pytest.raises(OSError, match="simulated"):
        store.put_file(src)
    assert calls["n"] == 2
    assert objects(store) == []
    assert list(store.objects_dir.iterdir()) == []
    assert all(n.endswith(".tmp") for n in tmp_names(store))

    def exploding_blocks():
        yield b"first block"
        raise RuntimeError("simulated interruption in put")

    with pytest.raises(RuntimeError):
        store._write(exploding_blocks())
    assert objects(store) == []
    assert all(n.endswith(".tmp") for n in tmp_names(store))


# 5 -------------------------------------------------------------------------------------------
def test_one_gb_sparse_file_streams_in_blocks(store, tmp_path, monkeypatch):
    size = 1 << 30
    src = tmp_path / "sparse.bin"
    with open(src, "wb") as f:
        f.truncate(size)
    seen = {"max_request": 0, "max_chunk": 0, "total": 0}
    real_read = store_mod._read

    def measuring_read(fd, n):
        seen["max_request"] = max(seen["max_request"], n)
        chunk = real_read(fd, n)
        seen["max_chunk"] = max(seen["max_chunk"], len(chunk))
        seen["total"] += len(chunk)
        return chunk

    monkeypatch.setattr(store_mod, "_read", measuring_read)
    expected = hashlib.sha256()
    zeros = bytes(store_mod.BLOCK_SIZE)
    for _ in range(size // store_mod.BLOCK_SIZE):
        expected.update(zeros)
    h = None
    try:
        h = store.put_file(src)
        assert h == expected.hexdigest()
        assert seen["total"] == size
        assert 0 < seen["max_chunk"] <= store_mod.BLOCK_SIZE == 1 << 20
        assert seen["max_request"] <= store_mod.BLOCK_SIZE
        assert store.object_path(h).stat().st_size == size
    finally:
        if h is not None:
            os.chmod(store.object_path(h), 0o644)
            os.unlink(store.object_path(h))
        src.unlink()


# 6 (spec 6) ----------------------------------------------------------------------------------
def test_put_file_expected_mismatch_stores_nothing(store, tmp_path):
    src = tmp_path / "src.bin"
    src.write_bytes(DATA)
    with pytest.raises(ArtifactCorrupt):
        store.put_file(src, expected=labels.content_hash(b"something else"))
    assert objects(store) == [] and tmp_names(store) == []
    assert store.put_file(src, expected=labels.content_hash(DATA)) == labels.content_hash(DATA)


def test_put_file_refuses_symlink_and_non_regular(store, tmp_path):
    real = tmp_path / "real.bin"
    real.write_bytes(DATA)
    link = tmp_path / "link.bin"
    link.symlink_to(real)
    with pytest.raises(ValueError):
        store.put_file(link)
    with pytest.raises(ValueError):
        store.put_file(tmp_path)
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    with pytest.raises(ValueError):
        store.put_file(fifo)
    assert objects(store) == []


@pytest.mark.parametrize("bad", BAD_IDS)
def test_malformed_identifier_raises_value_error_everywhere(store, tmp_path, bad):
    src = tmp_path / "src.bin"
    src.write_bytes(DATA)
    for call in (lambda: store.get(bad), lambda: store.open(bad), lambda: store.has(bad),
                 lambda: store.verify(bad), lambda: store.verify(bad, deep=True),
                 lambda: store.object_path(bad), lambda: store.adopt_part(bad, 1)):
        with pytest.raises(ValueError):
            call()
    if bad is not None:
        with pytest.raises(ValueError):
            store.put_file(src, expected=bad)
    assert objects(store) == []


# 7 (spec 7) ----------------------------------------------------------------------------------
def test_streaming_protocol_in_interfaces_and_artifact_store_unchanged(store):
    assert interfaces.ArtifactStore in interfaces.StreamingArtifactStore.__mro__
    assert getattr(interfaces.StreamingArtifactStore, "_is_protocol", False)
    base = {n for n in vars(interfaces.ArtifactStore) if not n.startswith("_")}
    assert base == {"put", "get"}
    hints = typing.get_type_hints(interfaces.ArtifactStore.put)
    assert hints == {"data": bytes, "return": str}
    assert typing.get_type_hints(interfaces.ArtifactStore.get) == {"content_hash": str,
                                                                   "return": bytes}
    for name in ("put_file", "open", "has", "verify", "put_tree"):
        assert name in vars(interfaces.StreamingArtifactStore)
        assert callable(getattr(store, name))


# Read-only objects ---------------------------------------------------------------------------
def test_stored_objects_are_read_only(store, tmp_path):
    src = tmp_path / "src.bin"
    src.write_bytes(b"invented file for put_file")
    for h in (store.put(DATA), store.put_file(src)):
        mode = os.stat(store.object_path(h)).st_mode
        assert stat.S_ISREG(mode) and stat.S_IMODE(mode) == 0o444
        if os.geteuid() != 0:  # root ignores permission bits
            with pytest.raises(PermissionError):
                open(store.object_path(h), "ab")


# adopt_part (spec 7a to 7c) ------------------------------------------------------------------
def write_part(store, data, name=None):
    part = store.tmp_dir / f"{name or labels.content_hash(data)}.part"
    part.write_bytes(data)
    return part


def snapshot(store):
    return sorted((str(p.relative_to(store.root)), p.is_symlink())
                  for p in store.root.rglob("*"))


def test_adopt_part_takes_no_path():
    import inspect
    params = list(inspect.signature(LocalArtifactStore.adopt_part).parameters)
    assert params == ["self", "expected", "size"]


def test_adopt_part_success(store):
    h = labels.content_hash(DATA)
    write_part(store, DATA)
    assert store.adopt_part(h, len(DATA)) == h
    assert store.get(h) == DATA
    assert stat.S_IMODE(os.stat(store.object_path(h)).st_mode) == 0o444
    assert tmp_names(store) == []


def test_adopt_part_dedups_against_existing_object(store):
    h = store.put(DATA)
    write_part(store, DATA)
    assert store.adopt_part(h, len(DATA)) == h
    assert len(objects(store)) == 1 and tmp_names(store) == []


def test_adopt_part_refuses_missing_symlink_and_directory(store, tmp_path):
    h = labels.content_hash(DATA)
    before = snapshot(store)
    with pytest.raises(ArtifactNotFound):
        store.adopt_part(h, len(DATA))
    assert snapshot(store) == before

    target = tmp_path / "elsewhere.bin"
    target.write_bytes(DATA)
    (store.tmp_dir / f"{h}.part").symlink_to(target)
    before = snapshot(store)
    with pytest.raises(ValueError):
        store.adopt_part(h, len(DATA))
    assert snapshot(store) == before and target.read_bytes() == DATA
    (store.tmp_dir / f"{h}.part").unlink()

    (store.tmp_dir / f"{h}.part").mkdir()
    before = snapshot(store)
    with pytest.raises(ValueError):
        store.adopt_part(h, len(DATA))
    assert snapshot(store) == before
    assert objects(store) == []


@pytest.mark.parametrize("bad_size", [-1, 1.5, "41", True, None])
def test_adopt_part_rejects_bad_size_argument(store, bad_size):
    write_part(store, DATA)
    with pytest.raises(ValueError):
        store.adopt_part(labels.content_hash(DATA), bad_size)


def test_adopt_part_wrong_size_deletes_and_raises(store):
    h = labels.content_hash(DATA)
    write_part(store, DATA)
    with pytest.raises(ArtifactCorrupt):
        store.adopt_part(h, len(DATA) + 1)
    assert objects(store) == [] and tmp_names(store) == []


def test_adopt_part_wrong_content_deletes_and_raises(store):
    h = labels.content_hash(DATA)
    write_part(store, b"tampered invented bytes!!!!!!!!!!!!!!!!!!", name=h)
    assert len(b"tampered invented bytes!!!!!!!!!!!!!!!!!!") == len(DATA)
    with pytest.raises(ArtifactCorrupt):
        store.adopt_part(h, len(DATA))
    assert objects(store) == [] and tmp_names(store) == []


def test_adopt_part_renames_before_hashing_so_racing_append_misses(store):
    h = labels.content_hash(DATA)
    part = write_part(store, DATA)
    seen = []

    def racing_blob_put():
        seen.append(part.exists())  # the .part is already gone: committed size 0
        with open(part, "ab") as f:
            f.write(b"appended slice")

    store._adopt_hook = racing_blob_put
    assert store.adopt_part(h, len(DATA)) == h
    assert seen == [False]
    assert store.get(h) == DATA
    assert part.read_bytes() == b"appended slice"  # a fresh .part, not in the object


def test_adopt_part_refuses_when_size_changes_through_old_descriptor(store):
    h = labels.content_hash(DATA)
    part = write_part(store, DATA)
    held = open(part, "ab")  # a writer that held the file open before adoption
    try:
        def write_through_old_fd():
            held.write(b"late bytes")
            held.flush()

        store._adopt_hook = write_through_old_fd
        with pytest.raises(ArtifactCorrupt, match="changed size"):
            store.adopt_part(h, len(DATA))
    finally:
        held.close()
    assert objects(store) == [] and tmp_names(store) == []


def test_adopt_part_streams_large_part_in_blocks(store, monkeypatch):
    data = b"\x00\x01" * (store_mod.BLOCK_SIZE + 7)
    h = labels.content_hash(data)
    write_part(store, data)
    sizes = []
    real_read = store_mod._read
    monkeypatch.setattr(store_mod, "_read", lambda fd, n: sizes.append(n) or real_read(fd, n))
    assert store.adopt_part(h, len(data)) == h
    assert max(sizes) <= store_mod.BLOCK_SIZE and len(sizes) >= 3


def test_default_root_is_under_hera_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERA_HOME", str(tmp_path / "home"))
    s = LocalArtifactStore()
    assert s.root == tmp_path / "home" / "artifacts"
    assert s.objects_dir.is_dir() and s.tmp_dir.is_dir()


# ---- W1.2 tree artifacts (docs/ARTIFACTS.md sections 3, 4 and 10, items 8 to 11) -----------------
import json  # noqa: E402
import unicodedata  # noqa: E402

from hera.artifacts import TreeError, manifest as manifest_mod  # noqa: E402


def make_tree(root, files):
    for rel, data in files:
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    return root


FILES = [("adapter/config.json", b'{"r": 8}\n'), ("adapter/weights.bin", b"\x00\x01invented"),
         ("README.txt", b"invented readme\n")]


def tree_snapshot(root):
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def put_manifest_bytes(store, data):
    return store.put(data)


def test_tree_id_independent_of_order_mtime_and_mode(store, tmp_path):
    a = make_tree(tmp_path / "a", FILES)
    b = make_tree(tmp_path / "b", list(reversed(FILES)))
    for i, p in enumerate(sorted(b.rglob("*"))):
        if p.is_file():
            os.utime(p, (1_000_000 + i, 2_000_000 + i))
            os.chmod(p, 0o755 if i % 2 else 0o600)
    (b / "emptydir").mkdir()
    assert store.put_tree(a) == store.put_tree(b)


def test_manifest_golden_bytes(store, tmp_path):
    root = make_tree(tmp_path / "t", [("b/y.txt", b"two"), ("a.txt", b"one"), ("b/x.txt", b"")])
    tree_id = store.put_tree(root)
    h = lambda d: hashlib.sha256(d).hexdigest()  # noqa: E731
    expected = (
        '{"entries":[{"path":"a.txt","sha256":"%s","size":3},'
        '{"path":"b/x.txt","sha256":"%s","size":0},'
        '{"path":"b/y.txt","sha256":"%s","size":3}],"format":"hera-tree/1"}'
        % (h(b"one"), h(b""), h(b"two"))).encode()
    assert store.get(tree_id) == expected
    assert tree_id == hashlib.sha256(expected).hexdigest()


def test_utf8_paths_sorted_by_bytes_not_ascii_escaped(store, tmp_path):
    root = make_tree(tmp_path / "t", [("é.txt", b"1"), ("z.txt", b"2")])
    data = store.get(store.put_tree(root))
    assert data.index(b"z.txt") < data.index("é.txt".encode())
    assert b"\\u" not in data


def test_empty_tree_allowed(store, tmp_path):
    (tmp_path / "e").mkdir()
    assert store.get(store.put_tree(tmp_path / "e")) == b'{"entries":[],"format":"hera-tree/1"}'


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="no symlinks")
def test_symlinks_refused(store, tmp_path):
    root = make_tree(tmp_path / "t", FILES)
    (tmp_path / "outside.txt").write_bytes(b"x")
    os.symlink(tmp_path / "outside.txt", root / "link-file")
    with pytest.raises(TreeError):
        store.put_tree(root)
    os.unlink(root / "link-file")
    os.symlink(tmp_path, root / "link-dir")
    with pytest.raises(TreeError):
        store.put_tree(root)
    os.unlink(root / "link-dir")
    os.symlink(root, tmp_path / "rootlink")
    with pytest.raises(TreeError):
        store.put_tree(tmp_path / "rootlink")
    assert objects(store) == []


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no fifo")
def test_fifo_refused(store, tmp_path):
    root = make_tree(tmp_path / "t", FILES)
    os.mkfifo(root / "pipe")
    with pytest.raises(TreeError):
        store.put_tree(root)
    assert objects(store) == []


def test_root_must_be_directory(store, tmp_path):
    f = tmp_path / "f"
    f.write_bytes(b"x")
    with pytest.raises(TreeError):
        store.put_tree(f)


@pytest.mark.parametrize("path", ["../x", "a/../x", "/abs", "a//b", "./a", "a/./b", "a\\b", "",
                                  "a\x00b", "a\x1fb", "a\x7fb", "a/", "a/b/.."])
def test_bad_paths_refused(path):
    with pytest.raises(TreeError):
        manifest_mod.check_path(path)


def test_case_and_nfc_collisions_refused():
    h = "0" * 64
    ent = lambda p: {"path": p, "sha256": h, "size": 0}  # noqa: E731
    with pytest.raises(TreeError):
        manifest_mod.encode_manifest([ent("Readme"), ent("README")])
    nfc, nfd = unicodedata.normalize("NFC", "é"), unicodedata.normalize("NFD", "é")
    with pytest.raises(TreeError):
        manifest_mod.encode_manifest([ent(nfc), ent(nfd)])
    with pytest.raises(TreeError):
        manifest_mod.encode_manifest([ent("a"), ent("a/b")])
    manifest_mod.encode_manifest([ent("a"), ent("b")])


def test_put_tree_refuses_case_collision_on_disk(store, tmp_path):
    root = tmp_path / "t"
    root.mkdir()
    (root / "Name.txt").write_bytes(b"1")
    (root / "name.txt").write_bytes(b"2")
    if len(list(root.iterdir())) < 2:
        pytest.skip("case-insensitive file system")
    with pytest.raises(TreeError):
        store.put_tree(root)
    assert objects(store) == []


def test_roundtrip_materialize_and_reput(store, tmp_path):
    root = make_tree(tmp_path / "t", FILES + [("empty.bin", b"")])
    tree_id = store.put_tree(root)
    dest = tmp_path / "out"
    store.materialize(tree_id, dest)
    assert tree_snapshot(dest) == tree_snapshot(root)
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o644 for p in dest.rglob("*") if p.is_file())
    assert store.put_tree(dest) == tree_id
    # copies, not links: editing the copy cannot touch the store
    (dest / "README.txt").write_bytes(b"changed")
    assert store.verify(tree_id, deep=True)


def test_materialize_into_existing_empty_dir(store, tmp_path):
    tree_id = store.put_tree(make_tree(tmp_path / "t", FILES))
    (tmp_path / "empty").mkdir()
    manifest_mod.materialize(store, tree_id, tmp_path / "empty")
    assert tree_snapshot(tmp_path / "empty") == tree_snapshot(tmp_path / "t")


def test_materialize_refuses_non_empty_dest(store, tmp_path):
    tree_id = store.put_tree(make_tree(tmp_path / "t", FILES))
    dest = tmp_path / "full"
    make_tree(dest, [("keep.txt", b"mine")])
    with pytest.raises(TreeError):
        store.materialize(tree_id, dest)
    assert tree_snapshot(dest) == {"keep.txt": b"mine"}
    f = tmp_path / "afile"
    f.write_bytes(b"x")
    with pytest.raises(TreeError):
        store.materialize(tree_id, f)


def test_materialize_missing_or_corrupt_member_writes_nothing(store, tmp_path):
    root = make_tree(tmp_path / "t", FILES)
    tree_id = store.put_tree(root)
    member = store.object_path(hashlib.sha256(b"\x00\x01invented").hexdigest())
    flip_byte(member)
    with pytest.raises(ArtifactCorrupt):
        store.materialize(tree_id, tmp_path / "out")
    assert not (tmp_path / "out").exists()
    os.unlink(member)
    with pytest.raises(ArtifactNotFound):
        store.materialize(tree_id, tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_deep_verify_detects_corrupt_and_missing_member(store, tmp_path):
    tree_id = store.put_tree(make_tree(tmp_path / "t", FILES))
    assert store.verify(tree_id) and store.verify(tree_id, deep=True)
    member = store.object_path(hashlib.sha256(b"invented readme\n").hexdigest())
    flip_byte(member)
    assert store.verify(tree_id) is True
    assert store.verify(tree_id, deep=True) is False
    os.unlink(member)
    assert store.verify(tree_id, deep=True) is False


def test_deep_verify_of_plain_file_and_missing_tree(store):
    h = store.put(DATA)
    assert store.verify(h, deep=True) is True
    with pytest.raises(ArtifactNotFound):
        store.verify("0" * 64, deep=True)


def test_deep_verify_detects_corrupt_manifest_object(store, tmp_path):
    tree_id = store.put_tree(make_tree(tmp_path / "t", FILES))
    flip_byte(store.object_path(tree_id), 5)
    assert store.verify(tree_id, deep=True) is False


H0 = "0" * 64


def _entry(path, data=b""):
    return {"path": path, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}


def _bad_manifests():
    good = {"entries": [_entry("a")], "format": "hera-tree/1"}
    enc = lambda o, **kw: json.dumps(o, **kw).encode()  # noqa: E731
    compact = dict(sort_keys=True, separators=(",", ":"))
    yield "pretty", enc(good, sort_keys=True, indent=1)
    yield "trailing newline", enc(good, **compact) + b"\n"
    yield "unsorted keys", enc(good, separators=(",", ":"))[::-1][::-1].replace(
        b'"entries"', b'"entries"') if False else b'{"format":"hera-tree/1","entries":[]}'
    yield "unsorted entries", enc({"entries": [_entry("b"), _entry("a")], "format": "hera-tree/1"},
                                  **compact)
    yield "duplicate", enc({"entries": [_entry("a"), _entry("a")], "format": "hera-tree/1"}, **compact)
    for bad in ("/abs", "../x", "a/../b", "a\\b"):
        yield "path " + bad, enc({"entries": [_entry(bad)], "format": "hera-tree/1"}, **compact)
    yield "wrong format", enc({"entries": [], "format": "hera-tree/2"}, **compact)
    yield "extra key", enc({"entries": [], "format": "hera-tree/1", "x": 1}, **compact)
    yield "upper hex", enc({"entries": [{"path": "a", "sha256": "A" * 64, "size": 0}],
                            "format": "hera-tree/1"}, **compact)
    yield "float size", b'{"entries":[{"path":"a","sha256":"%s","size":1.0}],"format":"hera-tree/1"}' \
        % H0.encode()
    yield "negative size", enc({"entries": [{"path": "a", "sha256": H0, "size": -1}],
                                "format": "hera-tree/1"}, **compact)
    yield "ascii escaped", enc({"entries": [_entry("é")], "format": "hera-tree/1"}, **compact)
    yield "bom", b"\xef\xbb\xbf" + enc({"entries": [], "format": "hera-tree/1"}, **compact)


@pytest.mark.parametrize("name,data", list(_bad_manifests()), ids=lambda v: v if isinstance(v, str) else "")
def test_bad_manifest_refused_by_verify_and_materialize(store, tmp_path, name, data):
    store.put(b"")
    store.put(b"x")
    tree_id = store.put(data)
    assert store.verify(tree_id, deep=True) is False
    dest = tmp_path / "out"
    with pytest.raises(ArtifactCorrupt):
        store.materialize(tree_id, dest)
    assert not dest.exists()
    assert not any(p.name != "out" for p in tmp_path.iterdir() if p != store.root)


def test_materialize_with_traversal_manifest_writes_nothing_outside(store, tmp_path):
    h = store.put(b"payload")
    data = json.dumps({"entries": [{"path": "../escape.txt", "sha256": h, "size": 7}],
                       "format": "hera-tree/1"}, sort_keys=True, separators=(",", ":")).encode()
    tree_id = store.put(data)
    dest = tmp_path / "sub" / "out"
    with pytest.raises(ArtifactCorrupt):
        store.materialize(tree_id, dest)
    assert not (tmp_path / "sub").exists() and not (tmp_path / "escape.txt").exists()


def test_materialize_rejects_bad_id_and_non_manifest(store, tmp_path):
    with pytest.raises(ValueError):
        store.materialize("nope", tmp_path / "o")
    with pytest.raises(ArtifactCorrupt):
        store.materialize(store.put(DATA), tmp_path / "o")
    with pytest.raises(ArtifactNotFound):
        store.materialize("1" * 64, tmp_path / "o")


def test_put_tree_stores_members_then_manifest(store, tmp_path):
    root = make_tree(tmp_path / "t", FILES)
    tree_id = store.put_tree(root)
    assert len(objects(store)) == len(FILES) + 1
    assert tmp_names(store) == []
    assert store.has(tree_id)
    assert store.put_tree(root) == tree_id
    assert len(objects(store)) == len(FILES) + 1


def test_duplicate_file_content_in_tree_stored_once(store, tmp_path):
    root = make_tree(tmp_path / "t", [("a", b"same"), ("b/c", b"same")])
    store.put_tree(root)
    assert len(objects(store)) == 2
    dest = tmp_path / "o"
    store.materialize(store.put_tree(root), dest)
    assert tree_snapshot(dest) == tree_snapshot(root)


def test_gc_refuses_when_a_tree_manifest_is_over_the_size_limit(tmp_path, monkeypatch):
    import time
    from hera.artifacts import gc, manifest
    from hera.store import db
    s = LocalArtifactStore(tmp_path / "artifacts-gc")
    conn = db.connect(":memory:")
    big = manifest.encode_manifest([{"path": "a.txt", "sha256": "0" * 64, "size": 1}])
    monkeypatch.setattr(manifest, "MAX_MANIFEST_BYTES", len(big) - 1)
    h = s.put(big)
    old = time.time() - 3 * 24 * 3600
    os.utime(s.object_path(h), (old, old))
    from hera.artifacts import index
    index.record(conn, s, h, kind="manifest", label="public", origin="local:test")
    index.pin(conn, h, "keep", actor="human:test")
    if conn.in_transaction:
        conn.commit()
    with pytest.raises(gc.GcError):
        gc.plan(conn, s)
    conn.close()
