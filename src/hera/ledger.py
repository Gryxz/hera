"""Cost ledger and spending caps. The router asks `check` before every paid call;
hitting a cap ends a task as budget-censored, never as a failure."""
from __future__ import annotations
import contextlib
import math
import os
import sqlite3
import time
from .config import Budget, TierPrice
from .types import Usage


class BudgetExceeded(Exception):
    def __init__(self, cap: str, spent: float, limit: float):
        super().__init__(f"{cap} cap reached: spent ${spent:.4f} of ${limit:.2f}")
        self.cap, self.spent, self.limit = cap, spent, limit


# a token count above this is not believable; clamping (not rejecting) over-counts the call, so
# the caps fail closed, and keeps every sum of counts inside SQLite's 64-bit INTEGER
_MAX_COUNT = 2**53


def _count(n) -> int:
    try:
        n = int(n)
    except (OverflowError, ValueError):     # inf or nan: fail closed as the largest count
        return _MAX_COUNT
    return max(0, min(n, _MAX_COUNT))       # a negative count must never lower the spend


def _bounded(u: Usage) -> Usage:
    return Usage(input_tokens=_count(u.input_tokens), output_tokens=_count(u.output_tokens),
                 cache_read_tokens=_count(u.cache_read_tokens),
                 cache_write_tokens=_count(u.cache_write_tokens))


def cost_usd(price: TierPrice, u: Usage) -> float:
    u = _bounded(u)
    return (u.input_tokens * price.input + u.output_tokens * price.output +
            u.cache_read_tokens * price.cache_read + u.cache_write_tokens * price.cache_write) / 1e6


# A paid call in flight: `reserve` writes one before the request leaves, `record` (or `release`)
# removes it. The caps count these, so concurrent tasks under one HERA_HOME cannot all pass the
# same pre-call total. Created on first use by a Ledger (IF NOT EXISTS, so any process may).
RESERVATIONS_DDL = ("CREATE TABLE IF NOT EXISTS spend_reservations (id INTEGER PRIMARY KEY, "
                    "at REAL NOT NULL, task_id TEXT, tier TEXT NOT NULL, usd REAL NOT NULL, "
                    "pid INTEGER NOT NULL)")


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return True                         # unknown owner: keep counting it (fail closed)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:                         # e.g. EPERM: the process exists
        return True
    return True


class Ledger:
    def __init__(self, conn: sqlite3.Connection, budget: Budget, prices: dict[str, TierPrice]):
        self.conn, self.budget, self.prices = conn, budget, prices
        self._reservations = False          # no store, or a read-only one: reserve() fails closed
        # reservations a record() was attempted for: that request left, so release() must never
        # drop them (a failed record keeps the hold counted; the dead-pid sweep charges it later)
        self._billed: set[int] = set()
        self._ensure_reservations()

    def _ensure_reservations(self) -> bool:
        """Create the reservations table if needed. A failure (a read-only store, or a write lock
        held past the busy timeout) leaves reservations off for now; reserve() tries again, so a
        momentary lock at construction does not disable paid calls for this Ledger's life."""
        if self.conn is not None and not self._reservations:
            try:
                self.conn.execute(RESERVATIONS_DDL)
                self._reservations = True
            except sqlite3.OperationalError:
                pass
        return self._reservations

    @contextlib.contextmanager
    def _write_txn(self):
        """BEGIN IMMEDIATE takes the database write lock before the totals are read, so two
        processes cannot both read the same total and both pass. Nested in a caller's open
        transaction it becomes a savepoint (the caller already holds or will take the lock)."""
        if self.conn.in_transaction:
            self.conn.execute("SAVEPOINT ledger")
            try:
                yield
            except BaseException:
                self.conn.execute("ROLLBACK TO ledger")
                self.conn.execute("RELEASE ledger")
                raise
            self.conn.execute("RELEASE ledger")
            return
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        self.conn.execute("COMMIT")

    # ---- recording
    def record(self, *, tier: str, usage: Usage, task_id: str | None = None, purpose: str = "",
               destination: str = "", model_id: str = "", at: float | None = None,
               reservation_id: int | None = None) -> float:
        """Record a call. With `reservation_id`, the call's reservation is removed in the same
        transaction, so the caps never see the call twice or not at all. If that transaction
        fails, the reservation stays and keeps counting: a later release() of it is a no-op."""
        if reservation_id is not None:
            self._billed.add(reservation_id)    # the request left: never release this hold
        if tier not in self.prices:
            raise KeyError(f"no price for tier {tier!r}; refusing to record an unpriced call")
        usage = _bounded(usage)
        usd = cost_usd(self.prices[tier], usage)
        row = (time.time() if at is None else at, task_id, purpose, destination, tier, model_id,
               usage.input_tokens, usage.output_tokens, usage.cache_read_tokens,
               usage.cache_write_tokens, usd)
        insert = ("INSERT INTO model_calls(at,task_id,purpose,destination,tier,model_id,input_tokens,"
                  "output_tokens,cache_read_tokens,cache_write_tokens,usd) VALUES(?,?,?,?,?,?,?,?,?,?,?)")
        if reservation_id is None:
            self.conn.execute(insert, row)
            return usd
        with self._write_txn():
            self.conn.execute(insert, row)
            self.conn.execute("DELETE FROM spend_reservations WHERE id=?", (reservation_id,))
        if not self.conn.in_transaction:
            # committed: the row is gone and its id may be reused by a later reservation
            self._billed.discard(reservation_id)
        return usd

    def reserve(self, *, task_id: str | None, tier: str, estimate_usd: float = 0.0,
                now: float | None = None, use_reserve: bool = False) -> int | None:
        """`check` and hold `estimate_usd` against every cap, atomically across processes.

        Returns a reservation id to pass to `record` (or `release` if nothing was billed), or
        None for a local call. Raises BudgetExceeded, reserving nothing, if a cap would be crossed."""
        if tier == "local":
            return None
        if not self._ensure_reservations():
            raise BudgetExceeded("reservation", 0.0, 0.0)     # cannot hold the spend: fail closed
        now = time.time() if now is None else now
        with self._write_txn():
            self._sweep_orphans()
            self.check(task_id=task_id, tier=tier, estimate_usd=estimate_usd, now=now,
                       use_reserve=use_reserve)
            cur = self.conn.execute(
                "INSERT INTO spend_reservations(at,task_id,tier,usd,pid) VALUES(?,?,?,?,?)",
                (now, task_id, tier, float(estimate_usd), os.getpid()))
        # a fresh row: an id left in _billed by an earlier record() whose delete committed later
        # (inside a caller's transaction) names a gone row, so this new hold may be released
        self._billed.discard(cur.lastrowid)
        return cur.lastrowid

    def release(self, reservation_id: int | None) -> None:
        """Drop a reservation for a request that was never sent or certainly not billed. A
        reservation that record() was called for is kept: that call left and may be billed."""
        if reservation_id is None or not self._reservations or reservation_id in self._billed:
            return
        self.conn.execute("DELETE FROM spend_reservations WHERE id=?", (reservation_id,))

    def _sweep_orphans(self) -> None:
        """A reservation whose process is gone may still have been billed: charge its estimate
        as an estimated call rather than forgetting it. Live owners' reservations stay counted."""
        rows = self.conn.execute("SELECT id, at, task_id, tier, usd, pid FROM spend_reservations "
                                 "WHERE pid<>?", (os.getpid(),)).fetchall()
        for rid, at, task_id, tier, usd, pid in rows:
            if _pid_alive(pid):
                continue
            self.conn.execute(
                "INSERT INTO model_calls(at,task_id,purpose,destination,tier,model_id,input_tokens,"
                "output_tokens,cache_read_tokens,cache_write_tokens,usd) VALUES(?,?,?,?,?,?,0,0,0,0,?)",
                (at, task_id, "reservation:orphaned:estimated", "", tier, "", usd))
            self.conn.execute("DELETE FROM spend_reservations WHERE id=?", (rid,))

    # ---- totals
    def _sum(self, where: str, args: tuple, *, reserved: bool = False) -> float:
        """Recorded spend; with `reserved`, plus the calls still in flight (for the caps)."""
        if reserved and self._reservations:
            return self.conn.execute(
                f"SELECT (SELECT COALESCE(SUM(usd),0) FROM model_calls WHERE {where}) + "
                f"(SELECT COALESCE(SUM(usd),0) FROM spend_reservations WHERE {where})",
                args + args).fetchone()[0]
        return self.conn.execute(f"SELECT COALESCE(SUM(usd),0) FROM model_calls WHERE {where}",
                                 args).fetchone()[0]

    def _held_task(self, task_id: str) -> float:
        return self._sum("task_id=?", (task_id,), reserved=True)

    def _held_since(self, since: float, tier: str | None = None) -> float:
        """Recorded spend since `since`, plus EVERY call still in flight whenever it was reserved: its
        record() will land in the current window."""
        spent = self.spent_since(since, tier)
        if not self._reservations:
            return spent
        if tier:
            held = self.conn.execute("SELECT COALESCE(SUM(usd),0) FROM spend_reservations WHERE tier=?",
                                     (tier,)).fetchone()[0]
        else:
            held = self.conn.execute("SELECT COALESCE(SUM(usd),0) FROM spend_reservations").fetchone()[0]
        return spent + held

    def spent_task(self, task_id: str) -> float:
        return self._sum("task_id=?", (task_id,))

    def spent_since(self, since: float, tier: str | None = None) -> float:
        if tier:
            return self._sum("at>=? AND tier=?", (since, tier))
        return self._sum("at>=?", (since,))

    # ---- caps
    def check(self, *, task_id: str | None, tier: str, estimate_usd: float = 0.0,
              now: float | None = None, use_reserve: bool = False) -> None:
        """Raise BudgetExceeded if a call of roughly `estimate_usd` would cross a cap.

        Automatic sends stop at (1 - month_reserve_fraction) * per_month_usd. `use_reserve=True`
        is only for an explicit, human-approved spend; no automatic caller passes it.
        Calls in flight (see `reserve`) count as spent. Read-only: use `reserve` before a send."""
        if tier == "local":
            return
        if not math.isfinite(estimate_usd) or estimate_usd < 0:
            # fail closed: a NaN estimate would compare false against every cap
            raise BudgetExceeded("estimate", 0.0, 0.0)
        now = time.time() if now is None else now
        lt = time.localtime(now)
        day_start = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
        month_start = time.mktime((lt.tm_year, lt.tm_mon, 1, 0, 0, 0, 0, 0, -1))
        b = self.budget
        if task_id is not None:
            s = self._held_task(task_id)
            if s + estimate_usd > b.per_task_usd:
                raise BudgetExceeded("per-task", s, b.per_task_usd)
        s = self._held_since(day_start)
        if s + estimate_usd > b.per_day_usd:
            raise BudgetExceeded("per-day", s, b.per_day_usd)
        month_limit = b.per_month_usd * (1.0 if use_reserve else 1.0 - b.month_reserve_fraction)
        s = self._held_since(month_start)
        if s + estimate_usd > month_limit:
            raise BudgetExceeded("per-month", s, month_limit)
        if tier == "strong":
            strong = self._held_since(month_start, "strong")
            limit = b.per_month_usd * b.strong_tier_max_share
            if strong + estimate_usd > limit:
                raise BudgetExceeded("strong-tier share", strong, limit)
