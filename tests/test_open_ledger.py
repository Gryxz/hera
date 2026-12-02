"""Open bugs found in hera.ledger / hera.store (bug hunt). Each test fails on the current code."""
import time

import pytest

from hera.config import Budget, TierPrice
from hera.ledger import BudgetExceeded, Ledger
from hera.store import db
from hera.types import Usage

PRICES = {"default": TierPrice(2.0, 10.0, 0.10, 2.50), "strong": TierPrice(8.0, 40.0, 0.20, 10.0),
          "local": TierPrice(0.0, 0.0)}


def _midnight(now):
    lt = time.localtime(now)
    return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))


@pytest.mark.xfail(strict=True, reason="OPEN BUG LEDGER-1: a reservation made before midnight/month start is not counted in the new window's caps, so concurrent calls overshoot per-day/per-month")
def test_call_in_flight_across_midnight_counts_against_the_new_day(tmp_path):
    conn = db.connect(tmp_path / "s.db")
    led = Ledger(conn, Budget(per_task_usd=100, per_day_usd=1.0, per_month_usd=1000), PRICES)
    midnight = _midnight(time.time())
    # a call reserved one second before midnight is still in flight after it
    first = led.reserve(task_id="t1", tier="default", estimate_usd=0.9, now=midnight - 1)
    assert first is not None
    # a second task after midnight must see that in-flight hold: 0.9 + 0.9 > 1.0 per day
    try:
        second = led.reserve(task_id="t2", tier="default", estimate_usd=0.9, now=midnight + 1)
    except BudgetExceeded:
        return
    # both calls complete after midnight: today's recorded spend overshoots the per-day cap
    led.record(tier="default", usage=Usage(input_tokens=450_000), task_id="t1",
               reservation_id=first, at=midnight + 2)
    led.record(tier="default", usage=Usage(input_tokens=450_000), task_id="t2",
               reservation_id=second, at=midnight + 3)
    assert led.spent_since(midnight) <= 1.0
