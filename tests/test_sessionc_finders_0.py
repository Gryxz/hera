"""Concurrent first open of a fresh state store must not rewind user_version or brick the store."""
import subprocess
import sys
import textwrap

from hera.store import db

_RACER = textwrap.dedent("""
    import sys, time
    from hera.store import db
    start = float(sys.argv[2])
    while time.time() < start:
        pass
    c = db.connect(sys.argv[1])
    print(c.execute("PRAGMA user_version").fetchone()[0])
    c.close()
""")


def test_concurrent_first_open_reaches_current_version(tmp_path):
    import time
    for trial in range(3):
        p = tmp_path / f"s{trial}.db"
        start = time.time() + 2.0
        procs = [subprocess.Popen([sys.executable, "-c", _RACER, str(p), repr(start)],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                 for _ in range(6)]
        outs = [pr.communicate(timeout=60) for pr in procs]
        for pr, (out, err) in zip(procs, outs):
            assert pr.returncode == 0, err
            assert out.strip() == str(db.SCHEMA_VERSION)
        c = db.connect(p)                     # a later connect still works
        assert c.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
        c.close()


def test_store_stuck_at_v1_with_full_schema_recovers(tmp_path):
    p = tmp_path / "stuck.db"
    c = db.connect(p)
    c.execute("PRAGMA user_version=1")       # what the race left behind: v-latest schema labelled 1
    c.close()
    c = db.connect(p)
    assert c.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    assert any(r[1] == "declassified" for r in c.execute("PRAGMA table_info(grants)"))
    c.close()


def test_migrate_never_lowers_version_after_stale_read(tmp_path):
    """A connection that read a stale version must re-read it under the lock and not step back."""
    import sqlite3
    p = tmp_path / "s.db"
    stale = sqlite3.connect(str(p), isolation_level=None)
    db.connect(p).close()                     # someone else migrated to the latest version
    real_execute = sqlite3.Connection.execute
    calls = {"n": 0}

    class Stale(sqlite3.Connection):
        def execute(self, sql, *a):
            if sql.strip().upper() == "PRAGMA USER_VERSION" and calls["n"] == 0:
                calls["n"] += 1
                return real_execute(self, "SELECT 0")
            return real_execute(self, sql, *a)

    stale.close()
    c = sqlite3.connect(str(p), isolation_level=None, factory=Stale)
    db.migrate(c)
    assert real_execute(c, "PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    c.close()
    db.connect(p).close()
