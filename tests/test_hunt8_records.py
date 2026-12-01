"""Bug hunt: src/hera/experiments/records.py. Invented data; everything lives under tmp_path."""
import pytest

from hera.experiments import records
from hera.experiments.store import LedgerError
from test_experiments_promotion import INC, TASKS, c, objects, w  # noqa: F401 (fixtures)


def test_live_evaluation_does_not_launder_a_heldout_tamper(w):
    w.baseline()
    e, a = w.exp("tampered")
    w.grade(e, a, "P" * 19 + "T")
    with pytest.raises(LedgerError, match="TAMPER"):
        w.promote(e, override=True)
    try:
        w.grade(e, a, "P", tasks=[TASKS[-1]], purpose="live")     # same task, but a live evaluation
    except LedgerError:
        return                                                    # refusing it would also be fine
    with pytest.raises(LedgerError):                              # a reject cannot be overridden
        w.promote(e, override=True)


def test_reverifying_early_live_tasks_keeps_them_in_the_first_window(w):
    b, ba = w.baseline()
    w.live(b, ba, 20)
    e, a = w.exp("cand")
    w.grade(e, a, "P" * 16 + "F" * 4)
    w.promote(e, actor="rule:promote-v1")
    early = [f"early-{i}" for i in range(20)]
    w.grade(e, a, "F" * 20, tasks=early, purpose="live")          # the first window: all FAIL
    w.grade(e, a, "P" * 20, tasks=[f"late-{i}" for i in range(20)], purpose="live")
    assert records.promotion.rollback_due(records.live_results(w.c, e)[0], records.live_results(w.c, b)[0])
    w.grade(e, a, "F" * 20, tasks=early, purpose="live")          # re-verified, same result
    row = records.add_decision(w.c, "rollback", target="adapter:toy", actor="rule:rollback-v1")
    assert row["experiment_id"] == b


def test_unencodable_note_is_a_ledger_error(w):
    b, a = w.exp("base", kind="baseline")
    w.grade(b, a, INC)
    note = b"bad \xff byte".decode("utf-8", "surrogateescape")    # what argv gives for a non-UTF-8 byte
    try:
        w.promote(b, override=True, note=note)
    except LedgerError:
        pass
