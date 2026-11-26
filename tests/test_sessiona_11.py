"""Transmission log: deleting rows (newest, all, or middle) must break verify."""
from hera.privacy import translog


def _fill(conn, n=3):
    for i in range(n):
        translog.append(conn, destination="prov", purpose="p", decision="sent",
                        payload=f"payload {i}".encode())


def _delete(conn, where):
    # Drop any append-only guard so we can simulate someone tampering with the file.
    for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger' "
                                "AND tbl_name='transmissions'").fetchall():
        conn.execute(f"DROP TRIGGER {name}")
    conn.execute(f"DELETE FROM transmissions {where}")
    conn.commit()


def test_intact_chain_verifies(conn):
    assert translog.verify(conn) == (True, None)
    _fill(conn)
    assert translog.verify(conn) == (True, None)


def test_deleting_newest_row_is_detected(conn):
    _fill(conn)
    _delete(conn, "WHERE seq=(SELECT MAX(seq) FROM transmissions)")
    assert translog.verify(conn) == (False, 3)


def test_deleting_every_row_is_detected(conn):
    _fill(conn)
    _delete(conn, "")
    assert translog.verify(conn) == (False, 1)


def test_deleting_middle_row_is_detected(conn):
    _fill(conn)
    _delete(conn, "WHERE seq=2")
    assert translog.verify(conn) == (False, 2)


def test_append_after_failed_insert_still_verifies(conn):
    _fill(conn, 2)
    try:
        translog.append(conn, destination="prov", purpose="p", decision="nope", payload=b"x")
    except ValueError:
        pass
    _fill(conn, 1)
    assert translog.verify(conn) == (True, None)
