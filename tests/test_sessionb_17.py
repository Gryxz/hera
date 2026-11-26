"""Session B bug 45: a decision with a large held-out (or live) evidence list must still be recorded.

The decisions row carries every evaluation id used as evidence, and its event payload is the row as
stored. Free events stay capped at 4 KiB. Invented data."""
import json

import pytest

from hera.experiments import records
from hera.experiments import store as ledger
from hera.experiments.store import LedgerError
from test_experiments_promotion import COMMIT, World, c, objects, w  # noqa: F401

BIG = [f"h{i:04d}" for i in range(1000)]


def _big_world(c, objects):
    w = World.__new__(World)
    w.c, w.objects, w.n = c, objects, 0
    w.config = w.art("config", "lr=0.3")
    w.base = w.art("weights", "toy base")
    w.data = w.art("dataset", "train rows")
    w.heldout = w.art("dataset", json.dumps({"format": "hera-heldout/1", "tasks": BIG}, sort_keys=True,
                                            separators=(",", ":")).encode())
    return w


def test_promote_with_1000_heldout_tasks_is_recorded(c, objects):
    w = _big_world(c, objects)
    e, a = w.exp("base", kind="baseline")
    w.grade(e, a, "P" * len(BIG), tasks=BIG)
    row = w.promote(e, override=True)
    assert len(json.loads(row["evidence_json"])) == len(BIG)
    assert records.incumbent(c, "adapter:toy") == e
    assert ledger.verify(c) == (True, None)


def test_rollback_with_many_live_evaluations_is_recorded(w, c):
    a, aa = w.baseline()
    b, ba = w.exp("b")
    w.grade(b, ba, "P" * 10 + "F" * 4 + "P" * 6)
    w.promote(b, actor="rule:promote-v1")
    w.live(a, aa, 400, total=500)
    w.live(b, ba, 400, total=500)
    row = records.add_decision(c, "rollback", target="adapter:toy", actor="human:alex")
    assert len(json.loads(row["evidence_json"])) == 1000
    assert records.incumbent(c, "adapter:toy") == a
    assert ledger.verify(c) == (True, None)


def test_a_free_event_over_4_kib_is_still_refused(w):
    e, _ = w.exp("x", status=None)
    with pytest.raises(LedgerError, match="over 4096 bytes"):
        ledger.append(w.c, e, "note", {f"k{i:04d}": "v" * 200 for i in range(30)})
