from concurrent.futures import ThreadPoolExecutor
import importlib
from pathlib import Path

import pytest


@pytest.fixture
def heads(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    return importlib.import_module("examples.output_loop.receipt_head")


def test_raced_editors_and_lost_ack(heads, tmp_path):
    store = tmp_path / "authority.db"
    heads.initialize(store)
    a, b = "a" * 64, "b" * 64
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda pin: heads.advance(store, 0, None, pin), [a, b]))
    assert sorted(results) == ["advanced", "conflict"]
    winner = [a, b][results.index("advanced")]
    assert heads.advance(store, 0, None, winner) == "already"
    assert heads.current(store) == (1, winner)
    assert heads.advance(store, 1, winner, "c" * 64) == "advanced"
    assert heads.advance(store, 0, None, winner) == "conflict"
    assert heads.current(store) == (2, "c" * 64)
    with pytest.raises(FileExistsError):
        heads.initialize(store)


def test_missing_authority_is_never_recreated(heads, tmp_path):
    import sqlite3

    missing = tmp_path / "missing.db"
    with pytest.raises(sqlite3.Error):
        heads.advance(missing, 0, None, "a" * 64)
    assert not missing.exists()


@pytest.mark.parametrize("committed", [False, True])
def test_process_exit_at_commit_boundary(heads, tmp_path, committed):
    import subprocess
    import sys

    store = tmp_path / "editor.db"
    heads.initialize(store)
    # Exit at the real connection's context-manager commit boundary.
    script = """
import os, sqlite3, sys
from pathlib import Path
from examples.output_loop import receipt_head
class Interrupted(sqlite3.Connection):
    def __exit__(self, *args):
        if sys.argv[2] == 'True':
            super().__exit__(*args)
        os._exit(70)
receipt_head._connect = lambda path, mode: sqlite3.connect(path, factory=Interrupted)
receipt_head.advance(Path(sys.argv[1]), 0, None, 'd' * 64)
"""
    proc = subprocess.run([sys.executable, "-c", script, str(store), str(committed)],
                          cwd=Path(heads.__file__).resolve().parents[2], check=False)
    assert proc.returncode == 70
    assert heads.current(store) == ((1, "d" * 64) if committed else (0, None))
    assert heads.advance(store, 0, None, "d" * 64) == ("already" if committed else "advanced")
    assert heads.current(store) == (1, "d" * 64)


@pytest.mark.parametrize("published", [False, True])
def test_initialization_interrupted_in_another_process(heads, tmp_path, published):
    import subprocess
    import sys

    store = tmp_path / "catalog.db"
    script = """
from pathlib import Path
import os, sys
from examples.output_loop import receipt_head
if sys.argv[2] == 'True':
    link = os.link
    def publish(*args):
        link(*args)
        os._exit(71)
    receipt_head.os.link = publish
else:
    receipt_head._connect = lambda *args: os._exit(71)
receipt_head.initialize(Path(sys.argv[1]))
"""
    proc = subprocess.run([sys.executable, "-c", script, str(store), str(published)],
                          cwd=Path(heads.__file__).resolve().parents[2], check=False)
    assert proc.returncode == 71
    if published:
        assert heads.advance(store, 0, None, "a" * 64) == "advanced"
        with pytest.raises(FileExistsError):
            heads.initialize(store)
        assert heads.current(store) == (1, "a" * 64)
    else:
        assert not store.exists()
        heads.initialize(store)
        assert heads.current(store) == (0, None)
