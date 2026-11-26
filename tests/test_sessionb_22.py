"""Requirement ids listed out of order on a check must freeze cleanly. Invented data only."""
import dataclasses

from hera.oracle.checkstore import freeze, verify_integrity
from toyrepo import CHECK_FILES, CHECKS, REQUIREMENTS


def _reorder(checks):
    return tuple(dataclasses.replace(c, requirement_ids=tuple(reversed(c.requirement_ids))) for c in checks)


def test_unsorted_requirement_ids_freeze_to_the_same_hash_and_are_recorded(conn, hera_home):
    multi = [c for c in CHECKS if len(c.requirement_ids) > 1]
    checks = CHECKS
    if not multi:            # make sure at least one check lists two requirements, unsorted
        c0 = CHECKS[0]
        other = next(r.id for r in REQUIREMENTS if r.id not in c0.requirement_ids)
        checks = (dataclasses.replace(c0, requirement_ids=tuple(sorted(c0.requirement_ids + (other,)))),) + CHECKS[1:]
    unsorted = _reorder(checks)
    assert any(tuple(c.requirement_ids) != tuple(sorted(c.requirement_ids)) for c in unsorted)

    b = freeze(conn, task_id="toy2", requirements=REQUIREMENTS, checks=unsorted, files=dict(CHECK_FILES))
    verify_integrity(b)
    a = freeze(conn, task_id="toy2", requirements=REQUIREMENTS, checks=checks, files=dict(CHECK_FILES))
    assert a.hash == b.hash
    assert conn.execute("SELECT count(*) FROM checksets WHERE hash = ?", (b.hash,)).fetchone()[0] == 1
    again = freeze(conn, task_id="toy2", requirements=REQUIREMENTS, checks=unsorted, files=dict(CHECK_FILES))
    assert again.hash == b.hash
