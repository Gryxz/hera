"""Tree artifacts: canonical manifest, put_tree, materialize (docs/ARTIFACTS.md sections 3, 4; W1.2).

A tree's identifier is the SHA-256 of its canonical manifest bytes. Standard library only.
"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import stat
import unicodedata
from typing import Any, Iterator

from .store import BLOCK_SIZE, ArtifactCorrupt, ArtifactNotFound, check_id

FORMAT = "hera-tree/1"
# A file larger than this is never treated as a manifest by verify(deep=True).
MAX_MANIFEST_BYTES = 64 << 20
_HEX = re.compile(r"[0-9a-f]{64}")


class TreeError(ValueError):
    """A tree or manifest breaks the path rules, the canonical form or the file-type rules."""


# -- paths -------------------------------------------------------------------------------------
def check_path(path: object) -> str:
    """Return ``path`` if it obeys the section 3 path rules, else raise TreeError."""
    if not isinstance(path, str) or not path:
        raise TreeError(f"bad tree path: {path!r}")
    try:
        path.encode("utf-8")
    except UnicodeEncodeError:
        raise TreeError(f"tree path is not valid UTF-8: {path!r}") from None
    if path.startswith("/") or "\\" in path:
        raise TreeError(f"tree path must be relative with '/' separators: {path!r}")
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in path):
        raise TreeError(f"tree path contains a control character: {path!r}")
    for part in path.split("/"):
        if part in ("", ".", ".."):
            raise TreeError(f"tree path has an empty, '.' or '..' component: {path!r}")
    return path


def _fold(path: str) -> str:
    return unicodedata.normalize("NFC", path).casefold()


def _check_set(paths: list[str]) -> None:
    """Refuse duplicates, case/NFC collisions, and a path that is also another path's directory."""
    seen: dict[str, str] = {}
    folded_dirs: dict[str, str] = {}
    for p in paths:
        key = _fold(p)
        if key in seen:
            raise TreeError(f"tree paths collide after NFC and casefold: {seen[key]!r}, {p!r}")
        seen[key] = p
    for p in paths:
        parts = _fold(p).split("/")
        for i in range(1, len(parts)):
            folded_dirs["/".join(parts[:i])] = p
    for key, other in folded_dirs.items():
        if key in seen:
            raise TreeError(f"tree path {seen[key]!r} is both a file and a directory ({other!r})")


# -- manifest ----------------------------------------------------------------------------------
def encode_manifest(entries: list[dict[str, Any]]) -> bytes:
    """Canonical manifest bytes for ``entries`` (each with path, sha256, size); validates them."""
    clean = []
    for e in entries:
        if not isinstance(e, dict) or set(e) != {"path", "sha256", "size"}:
            raise TreeError(f"bad manifest entry: {e!r}")
        size = e["size"]
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise TreeError(f"bad entry size: {size!r}")
        if not isinstance(e["sha256"], str) or not _HEX.fullmatch(e["sha256"]):
            raise TreeError(f"bad entry sha256: {e['sha256']!r}")
        clean.append({"path": check_path(e["path"]), "sha256": e["sha256"], "size": size})
    clean.sort(key=lambda e: e["path"].encode("utf-8"))
    _check_set([e["path"] for e in clean])
    obj = {"entries": clean, "format": FORMAT}
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _no_dupes(pairs):
    d = dict(pairs)
    if len(d) != len(pairs):
        raise TreeError("duplicate key in manifest")
    return d


def parse_manifest(data: bytes) -> list[dict[str, Any]]:
    """Parse ``data`` strictly; it must be exactly the canonical encoding of its own content."""
    if len(data) > MAX_MANIFEST_BYTES:
        raise TreeError("manifest is larger than the limit")
    try:
        obj = json.loads(data.decode("utf-8"), object_pairs_hook=_no_dupes)
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        if isinstance(exc, TreeError):
            raise
        raise TreeError(f"manifest is not valid JSON: {exc}") from None
    if not isinstance(obj, dict) or set(obj) != {"entries", "format"} or obj["format"] != FORMAT:
        raise TreeError("manifest is not a hera-tree/1 object")
    entries = obj["entries"]
    if not isinstance(entries, list):
        raise TreeError("manifest entries must be a list")
    if encode_manifest(entries) != data:  # also validates every entry and path
        raise TreeError("manifest is not in canonical form")
    return entries


def load_tree(store, tree_id: str) -> list[dict[str, Any]]:
    """Read and parse the manifest stored under ``tree_id``; ArtifactCorrupt if it is not one."""
    check_id(tree_id)
    data = store.get(tree_id)
    try:
        return parse_manifest(data)
    except TreeError as exc:
        raise ArtifactCorrupt(f"artifact {tree_id} is not a valid tree manifest: {exc}") from None


# -- put_tree ----------------------------------------------------------------------------------
def _walk(root: str, rel: str = "") -> Iterator[tuple[str, str]]:
    """Yield (relative path, absolute path) of every regular file; refuse anything else."""
    with os.scandir(root) as it:
        children = sorted(it, key=lambda e: e.name.encode("utf-8", "surrogateescape"))
    for child in children:
        name = child.name
        r = f"{rel}/{name}" if rel else name
        st = child.stat(follow_symlinks=False)
        if stat.S_ISREG(st.st_mode):
            yield r, child.path
        elif stat.S_ISDIR(st.st_mode):
            yield from _walk(child.path, r)
        else:
            raise TreeError(f"refusing {r!r}: symlink, device, FIFO or socket")


def put_tree(store, root: str | os.PathLike) -> str:
    """Store every file under ``root``, then the manifest; return the manifest identifier."""
    root = os.fspath(root)
    st = os.lstat(root)
    if not stat.S_ISDIR(st.st_mode):
        raise TreeError(f"refusing {root!r}: not a directory (a symlink root is refused)")
    found = list(_walk(root))
    for rel, _ in found:
        check_path(rel)
    _check_set([rel for rel, _ in found])  # refuse before storing anything
    entries = []
    for rel, abspath in found:
        h = store.put_file(abspath)
        entries.append({"path": rel, "sha256": h, "size": store.object_path(h).stat().st_size})
    data = encode_manifest(entries)
    if len(data) > MAX_MANIFEST_BYTES:
        raise TreeError(f"tree manifest is {len(data)} bytes, over the {MAX_MANIFEST_BYTES} byte limit")
    return store.put(data)


# -- verify ------------------------------------------------------------------------------------
def verify_tree(store, tree_id: str) -> bool | None:
    """Deep check. None if the object is not a tree manifest; else True/False for every member."""
    path = store.object_path(tree_id)
    try:
        if path.stat().st_size > MAX_MANIFEST_BYTES:
            return None
    except FileNotFoundError:
        raise ArtifactNotFound(tree_id) from None
    try:
        data = store.get(tree_id)
    except ArtifactCorrupt:
        return False
    if b"hera-tree/" not in data:  # not a tree by content: a plain small file
        return None
    try:
        entries = parse_manifest(data)
    except TreeError:
        return False
    for e in entries:
        try:
            if not store.verify(e["sha256"]):
                return False
            if store.object_path(e["sha256"]).stat().st_size != e["size"]:
                return False
        except (ArtifactNotFound, ArtifactCorrupt, FileNotFoundError):
            return False
    return True


# -- materialize -------------------------------------------------------------------------------
def materialize(store, tree_id: str, dest: str | os.PathLike) -> None:
    """Copy every member of tree ``tree_id`` to ``dest/<path>`` (mode 0644), hashing as it copies.

    ``dest`` must not exist or must be an empty directory. On any failure what was written is
    removed again.
    """
    check_id(tree_id)
    dest = os.fspath(dest)
    entries = load_tree(store, tree_id)  # parse and path-check before touching the disk
    made_dest = False
    try:
        st = os.lstat(dest)
    except FileNotFoundError:
        st = None
    if st is not None:
        if not stat.S_ISDIR(st.st_mode):
            raise TreeError(f"refusing {dest!r}: not an empty directory")
        if os.listdir(dest):
            raise TreeError(f"refusing {dest!r}: directory is not empty")
    else:
        os.makedirs(dest)
        made_dest = True
    files: list[str] = []
    dirs: list[str] = []
    try:
        for e in entries:
            parts = e["path"].split("/")
            cur = dest
            for part in parts[:-1]:
                cur = os.path.join(cur, part)
                try:
                    os.mkdir(cur)
                    dirs.append(cur)
                except FileExistsError:
                    if not stat.S_ISDIR(os.lstat(cur).st_mode):
                        raise TreeError(f"path conflict at {e['path']!r}") from None
            target = os.path.join(cur, parts[-1])
            _copy_member(store, e, target, files)
    except BaseException as exc:
        for f in files:
            try:
                os.unlink(f)
            except OSError:
                pass
        for d in reversed(dirs):
            try:
                os.rmdir(d)
            except OSError:
                pass
        if made_dest:
            try:
                os.rmdir(dest)
            except OSError:
                pass
        if isinstance(exc, OSError) and exc.errno in (errno.ENAMETOOLONG, errno.EEXIST, errno.ENOTDIR,
                                                      errno.EISDIR, errno.EILSEQ, errno.EINVAL):
            raise TreeError(f"tree cannot be written here: {os.strerror(exc.errno)}") from None
        raise


def _copy_member(store, entry: dict[str, Any], target: str, files: list[str]) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) \
        | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0)
    try:
        src = store._open_object(entry["sha256"])
    except ArtifactNotFound:
        raise ArtifactNotFound(f"tree member {entry['path']!r} ({entry['sha256']}) is missing") \
            from None
    try:
        out = os.open(target, flags, 0o644)
        files.append(target)
        try:
            digest = hashlib.sha256()
            total = 0
            while True:
                block = os.read(src, BLOCK_SIZE)
                if not block:
                    break
                digest.update(block)
                total += len(block)
                view = memoryview(block)
                while view:
                    view = view[os.write(out, view):]
            if digest.hexdigest() != entry["sha256"] or total != entry["size"]:
                raise ArtifactCorrupt(f"tree member {entry['path']!r} does not match its manifest")
            os.fsync(out)
            os.fchmod(out, 0o644) if hasattr(os, "fchmod") else os.chmod(target, 0o644)
        finally:
            os.close(out)
    finally:
        os.close(src)
