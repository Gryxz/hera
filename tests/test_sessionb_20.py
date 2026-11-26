"""Session B #56: an untouched transmission log must verify even when `at` is an int
or `task_id` is not a string (SQLite hands them back as REAL / TEXT)."""
from hera.privacy import translog


def test_int_at_still_verifies(conn):
    translog.append(conn, destination="d", purpose="p", decision="sent", payload=b"x",
                    at=1700000000)
    assert translog.verify(conn) == (True, None)


def test_int_task_id_still_verifies(conn):
    translog.append(conn, destination="d", purpose="p", decision="sent", payload=b"x",
                    task_id=7, at=1.0)
    assert translog.verify(conn) == (True, None)


def test_float_rows_hash_unchanged(conn):
    h = translog.append(conn, destination="d", purpose="p", decision="sent", payload=b"x",
                        task_id="t1", at=1000.5)
    rec = {f: conn.execute(f"SELECT {f} FROM transmissions WHERE seq=1").fetchone()[0]
           for f in translog._FIELDS}
    assert h == translog._digest(translog.GENESIS, rec)
    assert translog.verify(conn) == (True, None)
