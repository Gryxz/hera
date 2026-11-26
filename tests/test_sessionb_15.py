"""Ledger hardening: huge usage counts never crash the ledger (#40), and the month reserve
is documented as a human-only spend (#41)."""
import math
import pytest
from hera.config import Budget, TierPrice
from hera.ledger import BudgetExceeded, Ledger, cost_usd
from hera.types import Usage

PRICES = {"default": TierPrice(2.0, 10.0, 0.10, 2.50), "strong": TierPrice(8.0, 40.0, 0.20, 10.0)}

HUGE = [2**63, 10**19, int("9" * 30), int("9" * 400)]


@pytest.mark.parametrize("n", HUGE)
def test_huge_usage_is_recorded_not_raised(conn, n):
    led = Ledger(conn, Budget(per_task_usd=10, per_day_usd=10, per_month_usd=10), PRICES)
    usd = led.record(tier="default", usage=Usage(input_tokens=n, output_tokens=10), task_id="t1")
    assert math.isfinite(usd) and usd > 10
    rows = conn.execute("SELECT input_tokens, usd FROM model_calls").fetchall()
    assert len(rows) == 1
    assert rows[0][0] <= 2**63 - 1
    # the over-count fails closed: the next paid call is refused by the caps
    with pytest.raises(BudgetExceeded):
        led.check(task_id="t1", tier="default", estimate_usd=0.0)


@pytest.mark.parametrize("n", HUGE + [float("inf"), float("nan")])
def test_cost_usd_stays_finite(n):
    assert math.isfinite(cost_usd(PRICES["default"], Usage(input_tokens=n)))


def test_negative_count_never_lowers_spend(conn):
    led = Ledger(conn, Budget(), PRICES)
    led.record(tier="default", usage=Usage(input_tokens=-10**9, output_tokens=0))
    assert conn.execute("SELECT usd FROM model_calls").fetchone()[0] >= 0


def test_normal_usage_unchanged(conn):
    led = Ledger(conn, Budget(), PRICES)
    usd = led.record(tier="default", usage=Usage(100_000, 20_000))
    assert usd == pytest.approx(0.40)
    assert tuple(conn.execute("SELECT input_tokens, output_tokens FROM model_calls").fetchone()) == (100_000, 20_000)


def test_reserve_doc_says_human_only():
    assert "human" in Ledger.check.__doc__.lower()
