"""UX-T01: the read-only connection helper and the import boundary of src/hera/ui (invented data only)."""
import ast
import sqlite3
import sys
from pathlib import Path

import pytest

from hera.store import db
from hera.ui import readonly

SRC = Path(__file__).resolve().parents[1] / "src" / "hera"
UI = SRC / "ui"
FORBIDDEN = ("hera.privacy.gateway", "hera.providers", "hera.agent", "hera.oracle.verify", "hera.worker",
             "hera.sandbox", "urllib.request", "urllib3", "http.client", "http.server", "socket", "ssl",
             "requests", "httpx", "aiohttp", "websockets", "ftplib", "smtplib", "curses")
# UX-T06: the optional extra may be imported only inside a function of this one file.
OPTIONAL = {"tui_textual.py": ("textual",)}


def _under(name, prefix):
    return name == prefix or name.startswith(prefix + ".")


def _imports(path):
    """(absolute module name, inside_function) for every import in the file."""
    package = ["hera", *path.relative_to(SRC).parent.parts]
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found = []

    def walk(node, in_fn):
        for ch in ast.iter_child_nodes(node):
            fn = in_fn or isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef))
            if isinstance(ch, ast.Import):
                for a in ch.names:
                    found.append((a.name, in_fn))
            elif isinstance(ch, ast.ImportFrom):
                base = package[:len(package) - ch.level + 1] if ch.level else []
                mod = ".".join(base + ([ch.module] if ch.module else []))
                found.append((mod, in_fn))
                found.extend((f"{mod}.{a.name}", in_fn) for a in ch.names)
            walk(ch, fn)
    walk(tree, False)
    return found


def test_ui_imports_are_narrow():
    files = sorted(UI.rglob("*.py"))
    assert files
    for p in files:
        for name, in_fn in _imports(p):
            top = name.split(".")[0]
            if top in OPTIONAL.get(p.name, ()) and in_fn:
                continue
            assert not any(_under(name, f) for f in FORBIDDEN), (p.name, name)
            assert top == "hera" or top in sys.stdlib_module_names, (p.name, name)


def _make(path, version_delta=0):
    c = db.connect(path)
    c.close()
    if version_delta:
        raw = sqlite3.connect(str(path))
        raw.execute(f"PRAGMA user_version={db.SCHEMA_VERSION + version_delta}")
        raw.close()


def test_readonly_refuses_writes(tmp_path):
    p = tmp_path / "state.sqlite"
    _make(p)
    conn = readonly.open_readonly(p)
    try:
        assert conn.row_factory is sqlite3.Row
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("INSERT INTO task_events(task_id, seq, at, kind, detail_json) VALUES ('t', 1, 1.0, 'k', '{}')")
    finally:
        conn.close()


def test_readonly_does_not_create_a_database(tmp_path):
    p = tmp_path / "nope.sqlite"
    with pytest.raises(FileNotFoundError):
        readonly.open_readonly(p)
    assert not p.exists()


def test_default_path_is_the_hera_home_store(hera_home):
    with pytest.raises(FileNotFoundError):
        readonly.open_readonly()
    _make(hera_home / "state.sqlite")
    readonly.open_readonly().close()


def test_schema_mismatch_is_reported(tmp_path):
    p = tmp_path / "state.sqlite"
    _make(p, version_delta=-1)
    with pytest.raises(readonly.SchemaMismatch) as ei:
        readonly.open_readonly(p)
    assert str(db.SCHEMA_VERSION - 1) in str(ei.value) and str(db.SCHEMA_VERSION) in str(ei.value)


def test_a_path_with_spaces_and_a_hash_sign_opens(tmp_path):
    d = tmp_path / "my dir #1"
    d.mkdir()
    p = d / "state #2.sqlite"
    _make(p)
    conn = readonly.open_readonly(p)
    assert conn.execute("SELECT COUNT(*) FROM task_events").fetchone()[0] == 0
    conn.close()


def test_a_database_in_wal_mode_with_unflushed_rows_is_readable(tmp_path):
    p = tmp_path / "state.sqlite"
    w = db.connect(p)               # stays open: the -wal file holds the newest rows
    w.execute("INSERT INTO tasks(id, status, created_at, updated_at) VALUES ('t1', 'running', 1.0, 1.0)")
    r = readonly.open_readonly(p)
    assert r.execute("PRAGMA query_only").fetchone()[0] == 1
    assert r.execute("SELECT status FROM tasks WHERE id='t1'").fetchone()[0] == "running"
    r.close()
    w.close()
