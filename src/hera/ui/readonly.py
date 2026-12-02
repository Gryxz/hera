"""A read-only connection to the state store for the interfaces (UX-T01)."""
from __future__ import annotations

import pathlib
import sqlite3

from .. import paths
from ..store import db


class SchemaMismatch(RuntimeError):
    """The store was written by a different HERA version; an interface never migrates it."""

    def __init__(self, found: int, expected: int):
        super().__init__(f"the store has schema version {found}, this HERA expects {expected}; "
                         "run a `hera` command that opens the store to migrate it, or upgrade HERA")
        self.found, self.expected = found, expected


def open_readonly(path: str | pathlib.Path | None = None) -> sqlite3.Connection:
    """Open the store read-only. Never creates the file and never runs a migration."""
    p = pathlib.Path(path) if path is not None else paths.db_path()
    if not p.exists():
        raise FileNotFoundError(str(p))
    conn = sqlite3.connect(p.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version != db.SCHEMA_VERSION:
            raise SchemaMismatch(version, db.SCHEMA_VERSION)
    except BaseException:
        conn.close()
        raise
    return conn
