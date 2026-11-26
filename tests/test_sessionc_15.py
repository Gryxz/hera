"""#42: day/month caps hold across concurrent tasks. `Ledger.reserve` checks and holds the estimate
in one write transaction, and the caps count calls still in flight."""
import subprocess
import sys
import threading
import pytest
from hera.config import Budget, TierPrice
from hera.ledger import BudgetExceeded, Ledger
from hera.store import db
from hera.types import Usage

PRICES = {"default": TierPrice(2.0, 10.0, 0.10, 2.50), "strong": TierPrice(8.0, 40.0, 0.20, 10.0)}
BUDGET = Budget(per_task_usd=5, per_day_usd=1.0, per_month_usd=100)


def _two(tmp_path):
    path = tmp_path / "state.db"
    a, b = db.connect(path), db.connect(path)
    return Ledger(a, BUDGET, PRICES), Ledger(b, BUDGET, PRICES), a, b


def _spend(led, usd, task="t0"):
    # 0.05 usd per 25_000 input tokens at $2/M
    led.record(tier="default", usage=Usage(input_tokens=int(usd / 2.0 * 1e6)), task_id=task)


def test_reported_race_is_refused(tmp_path):
    l1, l2, a, b = _two(tmp_path)
    _spend(l1, 0.60)
    r1 = l1.reserve(task_id="t1", tier="default", estimate_usd=0.35)
    assert r1 is not None
    with pytest.raises(BudgetExceeded) as ei:
        l2.reserve(task_id="t2", tier="default", estimate_usd=0.35)
    assert ei.value.cap == "per-day"
    # the read-only check sees the in-flight call too
    with pytest.raises(BudgetExceeded):
        l2.check(task_id="t2", tier="default", estimate_usd=0.35)
    l1.record(tier="default", usage=Usage(input_tokens=175_000), task_id="t1", reservation_id=r1)
    assert a.execute("SELECT COUNT(*) FROM spend_reservations").fetchone()[0] == 0
    assert l2.spent_since(0) == pytest.approx(0.95)
    a.close(), b.close()


def test_release_frees_the_hold(tmp_path):
    l1, l2, a, b = _two(tmp_path)
    _spend(l1, 0.60)
    r1 = l1.reserve(task_id="t1", tier="default", estimate_usd=0.35)
    l1.release(r1)
    assert l2.reserve(task_id="t2", tier="default", estimate_usd=0.35) is not None
    a.close(), b.close()


def test_reports_exclude_reservations(conn):
    led = Ledger(conn, BUDGET, PRICES)
    led.reserve(task_id="t1", tier="default", estimate_usd=0.30)
    assert led.spent_task("t1") == 0 and led.spent_since(0) == 0
    with pytest.raises(BudgetExceeded):      # but the caps count it
        led.check(task_id="t9", tier="default", estimate_usd=0.75)


def test_per_task_and_strong_share_count_reservations(conn):
    led = Ledger(conn, Budget(per_task_usd=0.5, per_day_usd=100, per_month_usd=10,
                              strong_tier_max_share=0.05), PRICES)
    led.reserve(task_id="t1", tier="default", estimate_usd=0.4)
    with pytest.raises(BudgetExceeded) as ei:
        led.reserve(task_id="t1", tier="default", estimate_usd=0.2)
    assert ei.value.cap == "per-task"
    led.reserve(task_id="t2", tier="strong", estimate_usd=0.4)
    with pytest.raises(BudgetExceeded) as ei:
        led.reserve(task_id="t3", tier="strong", estimate_usd=0.2)
    assert ei.value.cap == "strong-tier share"


def test_blocked_reserve_writes_nothing(conn):
    led = Ledger(conn, BUDGET, PRICES)
    with pytest.raises(BudgetExceeded):
        led.reserve(task_id="t1", tier="default", estimate_usd=2.0)
    with pytest.raises(BudgetExceeded):
        led.reserve(task_id="t1", tier="default", estimate_usd=float("nan"))
    assert conn.execute("SELECT COUNT(*) FROM spend_reservations").fetchone()[0] == 0
    assert not conn.in_transaction


def test_local_needs_no_reservation(conn):
    led = Ledger(conn, BUDGET, PRICES)
    assert led.reserve(task_id="t1", tier="local", estimate_usd=99) is None
    led.release(None)


def test_orphan_of_dead_process_is_charged_not_forgotten(tmp_path):
    l1, _, a, b = _two(tmp_path)
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    a.execute("INSERT INTO spend_reservations(at,task_id,tier,usd,pid) VALUES(?,?,?,?,?)",
              (__import__("time").time(), "gone", "default", 0.7, p.pid))
    with pytest.raises(BudgetExceeded):
        l1.reserve(task_id="t1", tier="default", estimate_usd=0.35)
    # the refused reserve rolled back; a later successful one sweeps the orphan into model_calls
    l1.reserve(task_id="t1", tier="default", estimate_usd=0.1)
    row = a.execute("SELECT purpose, usd FROM model_calls WHERE task_id='gone'").fetchone()
    assert row is not None and row[0] == "reservation:orphaned:estimated" and row[1] == pytest.approx(0.7)
    assert a.execute("SELECT COUNT(*) FROM spend_reservations WHERE task_id='gone'").fetchone()[0] == 0
    a.close(), b.close()


def test_live_foreign_reservation_kept(tmp_path):
    l1, _, a, b = _two(tmp_path)
    a.execute("INSERT INTO spend_reservations(at,task_id,tier,usd,pid) VALUES(?,?,?,?,?)",
              (__import__("time").time(), "other", "default", 0.7, 1))   # pid 1 is always alive
    with pytest.raises(BudgetExceeded):
        l1.reserve(task_id="t1", tier="default", estimate_usd=0.35)
    assert a.execute("SELECT COUNT(*) FROM spend_reservations").fetchone()[0] == 1
    a.close(), b.close()


def test_threads_never_overshoot(tmp_path):
    path = tmp_path / "state.db"
    db.connect(path).close()
    ok, errs = [], []

    def worker(i):
        c = db.connect(path)
        try:
            led = Ledger(c, BUDGET, PRICES)
            try:
                led.reserve(task_id=f"t{i}", tier="default", estimate_usd=0.3)
                ok.append(i)
            except BudgetExceeded:
                pass
        except Exception as e:      # pragma: no cover - surfaced below
            errs.append(e)
        finally:
            c.close()

    ts = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert not errs
    assert len(ok) == 3       # 3 * 0.3 <= 1.0 < 4 * 0.3


def test_record_inside_caller_transaction(conn):
    led = Ledger(conn, BUDGET, PRICES)
    r = led.reserve(task_id="t1", tier="default", estimate_usd=0.1)
    conn.execute("BEGIN")
    led.record(tier="default", usage=Usage(input_tokens=10), task_id="t1", reservation_id=r)
    conn.execute("COMMIT")
    assert conn.execute("SELECT COUNT(*) FROM spend_reservations").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM model_calls").fetchone()[0] == 1
