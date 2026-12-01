"""On-disk content-addressed store (docs/ARTIFACTS.md sections 2, 4 and 5; unit W1.1).

Objects live at ``<root>/sha256/<2 hex>/<62 hex>`` with mode 0444; temp files and DHCA partial
transfers live in ``<root>/tmp``. Every byte is moved in blocks of ``BLOCK_SIZE``, so memory use is
one block whatever the file size. No database index here (W1.3) and no tree artifacts (W1.2).
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import os
import re
import stat
import tempfile
from pathlib import Path
from typing import BinaryIO, Callable, Iterable, Iterator

from .. import paths

try:
    import fcntl
except ImportError:  # pragma: no cover - no flock on this platform
    fcntl = None

BLOCK_SIZE = 1 << 20  # 1 MiB
_ID = re.compile(r"[0-9a-f]{64}")
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_BINARY = getattr(os, "O_BINARY", 0)
_RDONLY = os.O_RDONLY | _NOFOLLOW | _CLOEXEC | _BINARY

# Every read of file content goes through this one name, so a test can measure block sizes.
_read = os.read


OBJECTS_LOCK = "objects.lock"


@contextlib.contextmanager
def objects_lock(root: str | os.PathLike):
    """Exclusive lock on a store's objects, taken by put's dedup-or-rename step and by gc around
    its re-check and unlink, so a put of an object gc is deleting either renews it before gc
    re-checks (gc keeps it) or runs after the unlink (put writes it again)."""
    if fcntl is None:  # pragma: no cover
        yield
        return
    fd = os.open(Path(root) / OBJECTS_LOCK, os.O_RDWR | os.O_CREAT | _CLOEXEC | _NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)  # closing the descriptor releases the lock


class ArtifactNotFound(KeyError):
    """No object (or no partial transfer) exists for this identifier."""


class ArtifactCorrupt(Exception):
    """Content does not hash to its identifier, or a size check failed."""


def check_id(content_hash: object) -> str:
    """Return ``content_hash`` if it is 64 lower-case hex characters, else raise ValueError."""
    if not isinstance(content_hash, str) or not _ID.fullmatch(content_hash):
        raise ValueError(f"not an artifact identifier: {content_hash!r}")
    return content_hash


def _write_all(fd: int, data) -> None:
    view = memoryview(data)
    while view:
        n = os.write(fd, view)
        view = view[n:]


def _blocks_from_fd(fd: int) -> Iterator[bytes]:
    while True:
        block = _read(fd, BLOCK_SIZE)
        if not block:
            return
        yield block


def _unlink_quietly(path) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY | _CLOEXEC)
    except OSError:  # platforms that cannot open a directory
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


class _VerifyingReader(io.RawIOBase):
    """Read-only stream that hashes as it is read and raises ArtifactCorrupt at a bad end."""

    def __init__(self, fd: int, expected: str) -> None:
        super().__init__()
        self._fd = fd
        self._expected = expected
        self._hash = hashlib.sha256()
        self._state = "reading"  # -> "ok" | "corrupt"

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return False

    def readinto(self, buffer) -> int:
        if self._state == "corrupt":
            raise ArtifactCorrupt(f"artifact {self._expected} does not match its content")
        if self._state == "ok":
            return 0
        view = memoryview(buffer).cast("B")
        data = _read(self._fd, min(len(view), BLOCK_SIZE))
        if not data:
            if self._hash.hexdigest() != self._expected:
                self._state = "corrupt"
                raise ArtifactCorrupt(f"artifact {self._expected} does not match its content")
            self._state = "ok"
            return 0
        self._hash.update(data)
        view[:len(data)] = data
        return len(data)

    def close(self) -> None:
        if not self.closed:
            try:
                os.close(self._fd)
            finally:
                super().close()


class LocalArtifactStore:
    """In-process ``StreamingArtifactStore`` rooted at ``root`` (default ``HERA_HOME/artifacts``)."""

    def __init__(self, root: str | os.PathLike | None = None) -> None:
        self.root = Path(root) if root is not None else paths.hera_home() / "artifacts"
        self.objects_dir = self.root / "sha256"
        self.tmp_dir = self.root / "tmp"
        self.objects_dir.mkdir(parents=True, exist_ok=True)
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        # Test hook: called after each block hashed by adopt_part (docs/ARTIFACTS.md 7c).
        self._adopt_hook: Callable[[], None] | None = None

    # -- paths ---------------------------------------------------------------------------------
    def object_path(self, content_hash: str) -> Path:
        h = check_id(content_hash)
        return self.objects_dir / h[:2] / h[2:]

    # -- write ---------------------------------------------------------------------------------
    def put(self, data: bytes) -> str:
        view = memoryview(data).cast("B")
        return self._write(view[i:i + BLOCK_SIZE] for i in range(0, len(view), BLOCK_SIZE))

    def put_file(self, path: str | os.PathLike, *, expected: str | None = None) -> str:
        if expected is not None:
            check_id(expected)
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"refusing to store {os.fspath(path)!r}: not a regular file")
        # O_NONBLOCK: a FIFO swapped in after the lstat cannot hang the open.
        fd = os.open(path, _RDONLY | getattr(os, "O_NONBLOCK", 0))
        try:
            fst = os.fstat(fd)
            if not stat.S_ISREG(fst.st_mode) or (fst.st_dev, fst.st_ino) != (st.st_dev, st.st_ino):
                raise ValueError(f"refusing to store {os.fspath(path)!r}: file was replaced")
            return self._write(_blocks_from_fd(fd), expected=expected)
        finally:
            os.close(fd)

    def _write(self, blocks: Iterable, expected: str | None = None) -> str:
        fd, tmp_name = tempfile.mkstemp(dir=self.tmp_dir, suffix=".tmp")
        try:
            try:
                digest = hashlib.sha256()
                for block in blocks:
                    _write_all(fd, block)
                    digest.update(block)  # the bytes actually written
                os.fsync(fd)
            finally:
                os.close(fd)
            content_hash = digest.hexdigest()
            if expected is not None and content_hash != expected:
                raise ArtifactCorrupt(f"content hashes to {content_hash}, expected {expected}")
            self._commit(tmp_name, content_hash)
            return content_hash
        except BaseException:
            _unlink_quietly(tmp_name)
            raise

    def _commit(self, tmp_name: str, content_hash: str) -> None:
        """put steps 6 to 8: dedup, chmod 0444, rename into the fan-out directory, fsync it."""
        target = self.object_path(content_hash)
        with objects_lock(self.root):  # excludes gc's re-check-and-unlink (see objects_lock)
            try:
                existing = os.lstat(target)
            except FileNotFoundError:
                existing = None
            if existing is not None and stat.S_ISREG(existing.st_mode):
                # renew the mtime: a fresh put must restart gc's grace window on a deduped object
                os.utime(target, follow_symlinks=False)
                _unlink_quietly(tmp_name)
                return
            os.chmod(tmp_name, 0o444)
            target.parent.mkdir(exist_ok=True)
            os.replace(tmp_name, target)
            _fsync_dir(target.parent)

    # -- read ----------------------------------------------------------------------------------
    def _open_object(self, content_hash: str) -> int:
        target = self.object_path(content_hash)
        try:
            fd = os.open(target, _RDONLY)
        except FileNotFoundError:
            raise ArtifactNotFound(content_hash) from None
        except OSError as exc:  # e.g. ELOOP: a symlink planted at the object path
            raise ArtifactCorrupt(f"artifact {content_hash} cannot be opened: {exc}") from None
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            raise ArtifactCorrupt(f"artifact {content_hash} is not a regular file")
        return fd

    def get(self, content_hash: str) -> bytes:
        fd = self._open_object(content_hash)
        try:
            digest = hashlib.sha256()
            parts = []
            for block in _blocks_from_fd(fd):
                digest.update(block)
                parts.append(block)
        finally:
            os.close(fd)
        if digest.hexdigest() != content_hash:
            raise ArtifactCorrupt(f"artifact {content_hash} does not match its content")
        return b"".join(parts)

    def open(self, content_hash: str) -> BinaryIO:
        return io.BufferedReader(_VerifyingReader(self._open_object(content_hash), content_hash))

    def has(self, content_hash: str) -> bool:
        try:
            return stat.S_ISREG(os.lstat(self.object_path(content_hash)).st_mode)
        except FileNotFoundError:
            return False

    def verify(self, content_hash: str, *, deep: bool = False) -> bool:
        check_id(content_hash)
        try:
            fd = self._open_object(content_hash)
        except ArtifactCorrupt:
            return False
        try:
            digest = hashlib.sha256()
            for block in _blocks_from_fd(fd):
                digest.update(block)
        finally:
            os.close(fd)
        if digest.hexdigest() != content_hash:
            return False
        if deep:
            from . import manifest
            result = manifest.verify_tree(self, content_hash)
            return True if result is None else result  # None: a plain file, not a tree
        return True

    def materialize(self, tree_id: str, dest: str | os.PathLike) -> None:
        from . import manifest
        manifest.materialize(self, tree_id, dest)

    def put_tree(self, root: str | os.PathLike) -> str:
        from . import manifest
        return manifest.put_tree(self, root)

    # -- DHCA adoption (section 5) -------------------------------------------------------------
    def adopt_part(self, expected: str, size: int) -> str:
        """Move ``tmp/<expected>.part`` into the store after checking its size and SHA-256."""
        check_id(expected)
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise ValueError(f"size must be a non-negative integer, got {size!r}")
        part = self.tmp_dir / f"{expected}.part"
        try:
            st = os.lstat(part)
        except FileNotFoundError:
            raise ArtifactNotFound(expected) from None
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"refusing to adopt {part.name}: not a regular file")
        fd, private = tempfile.mkstemp(dir=self.tmp_dir, suffix=".tmp")
        os.close(fd)
        try:
            os.replace(part, private)  # before hashing: a racing append now finds no .part
            rfd = os.open(private, _RDONLY)
            try:
                fst = os.fstat(rfd)
                if not stat.S_ISREG(fst.st_mode):
                    raise ArtifactCorrupt(f"{part.name} is not a regular file")
                if fst.st_size != size:
                    raise ArtifactCorrupt(f"{part.name} has {fst.st_size} bytes, expected {size}")
                digest = hashlib.sha256()
                remaining = size
                while remaining:
                    block = _read(rfd, min(BLOCK_SIZE, remaining))
                    if not block:
                        raise ArtifactCorrupt(f"{part.name} shrank while being hashed")
                    digest.update(block)
                    remaining -= len(block)
                    if self._adopt_hook is not None:
                        self._adopt_hook()
                if os.fstat(rfd).st_size != size:
                    raise ArtifactCorrupt(f"{part.name} changed size while being hashed")
                if digest.hexdigest() != expected:
                    raise ArtifactCorrupt(f"{part.name} does not hash to {expected}")
                os.fsync(rfd)
            finally:
                os.close(rfd)
            self._commit(private, expected)
            return expected
        except BaseException:
            _unlink_quietly(private)
            raise
