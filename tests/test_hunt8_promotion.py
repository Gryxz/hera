"""Bug hunt: src/hera/experiments/promotion.py. Pure functions, invented data."""
import pytest
from hera.experiments.promotion import rollback_due, rollback_result


def test_open_disputes_alone_do_not_trigger_rollback():
    # ORACLE_DISPUTED means "unknown until resolved" (docs/ORACLE.md; decide() holds on it).
    # Every settled live verdict of the incumbent is PASS, and 5 verdicts are unresolved.
    new = ["PASS"] * 15 + ["ORACLE_DISPUTED"] * 5
    previous = ["PASS"] * 20
    assert not rollback_due(new, previous)


@pytest.mark.parametrize("disputed_side", ["new", "previous"])
def test_dispute_in_either_rollback_window_blocks_a_drop(disputed_side):
    new = ["FAIL"] * 20
    previous = ["PASS"] * 20
    window = new if disputed_side == "new" else previous
    window[0] = "ORACLE_DISPUTED"

    result = rollback_result(new, previous)
    assert not result["rollback_due"]
    assert result["open_disputes"] == 1
    assert "new_rate" not in result and "previous_rate" not in result


def test_disputes_outside_rollback_windows_do_not_affect_the_comparison():
    new = ["FAIL"] * 20 + ["ORACLE_DISPUTED"]
    previous = ["ORACLE_DISPUTED"] + ["PASS"] * 20

    result = rollback_result(new, previous)
    assert result["rollback_due"]
    assert result["open_disputes"] == 0
    assert result["new_rate"] == 0.0 and result["previous_rate"] == 1.0
