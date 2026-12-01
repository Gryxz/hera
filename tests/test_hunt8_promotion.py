"""Bug hunt: src/hera/experiments/promotion.py. Pure functions, invented data."""
import pytest
from hera.experiments.promotion import rollback_due


@pytest.mark.xfail(strict=True, reason="open disputes count as failures in the rollback rate; needs a design decision")
def test_open_disputes_alone_do_not_trigger_rollback():
    # ORACLE_DISPUTED means "unknown until resolved" (docs/ORACLE.md; decide() holds on it).
    # Every settled live verdict of the incumbent is PASS, yet 5 open disputes count as failures.
    new = ["PASS"] * 15 + ["ORACLE_DISPUTED"] * 5
    previous = ["PASS"] * 20
    assert not rollback_due(new, previous)
