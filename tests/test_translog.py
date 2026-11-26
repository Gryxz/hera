import sqlite3
import pytest
from hera.privacy import translog


def _drop_guards(conn):
    for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger' "
                                "AND tbl_name='transmissions'").fetchall():
        conn.execute(f"DROP TRIGGER {name}")


def test_chain_and_tamper_detection(conn):
    h1 = translog.append(conn, destination="provider-a", purpose="implement", decision="sent",
                         payload=b"hello", task_id="t1", artefacts=[{"id": "a", "label": "public"}])
    h2 = translog.append(conn, destination="provider-a", purpose="tool-result", decision="blocked",
                         payload=b"secret-ish", reason="unlabelled segment")
    assert h1 != h2 and translog.verify(conn) == (True, None)
    row = conn.execute("SELECT * FROM transmissions WHERE seq=1").fetchone()
    assert row["bytes"] == 5 and b"hello" not in str(dict(row)).encode()     # no payload stored
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):     # the store refuses it (v13)
        conn.execute("UPDATE transmissions SET decision='blocked' WHERE seq=1")
    _drop_guards(conn)                         # someone editing the file directly
    conn.execute("UPDATE transmissions SET decision='blocked' WHERE seq=1")
    assert translog.verify(conn) == (False, 1)


def test_deleted_row_breaks_chain(conn):
    for i in range(3):
        translog.append(conn, destination="d", purpose="p", decision="sent", payload=bytes([i]))
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("DELETE FROM transmissions WHERE seq=2")
    _drop_guards(conn)
    conn.execute("DELETE FROM transmissions WHERE seq=2")
    assert translog.verify(conn) == (False, 2)             # the first missing seq


def test_bad_decision_rejected(conn):
    with pytest.raises(ValueError):
        translog.append(conn, destination="d", purpose="p", decision="maybe", payload=b"")
