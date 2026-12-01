"""Regressions from the follow-up review of commit 7ad4efc (sandbox escapee sweep, ledger holds)."""
from __future__ import annotations

import signal

import pytest

from hera import sandbox
from hera.config import Budget, TierPrice
from hera.ledger import Ledger
from hera.store.db import connect
from hera.types import Usage

PRICES = {"cheap": TierPrice(input=1, output=1, cache_read=1, cache_write=1)}


# ---- sandbox: _kill_escaped must never signal a process that is not this run's

def _fake_sweep(monkeypatch, scans, carries):
    """Drive _kill_escaped with scripted scans and profile checks; return the signals sent."""
    sent: list[tuple[int, int]] = []
    monkeypatch.setattr(sandbox, "_darwin_libsystem", lambda: object())
    it = iter(scans)

    def scan(lib, ok, no, skip):
        nxt = next(it, ([], []))
        if isinstance(nxt, BaseException):
            raise nxt
        return nxt
    monkeypatch.setattr(sandbox, "_scan_profile", scan)
    monkeypatch.setattr(sandbox, "_carries_profile", lambda lib, pid, ok, no: carries(pid))
    monkeypatch.setattr(sandbox.os, "kill", lambda pid, sig: sent.append((pid, sig)))
    return sent


def test_pid_reused_between_scan_and_stop_is_resumed_not_killed(monkeypatch):
    # the scan saw pid 4242 under this run's profile; by the time of the stop that pid belongs
    # to an unrelated process (the profile check now says no)
    sent = _fake_sweep(monkeypatch, [([4242], []), ([], [])], carries=lambda pid: False)
    assert sandbox._kill_escaped(("/x/ok", "/x/no")) == 0
    assert (4242, signal.SIGKILL) not in sent
    assert sent == [(4242, signal.SIGSTOP), (4242, signal.SIGCONT)]


def test_escapee_still_killed_after_recheck(monkeypatch):
    sent = _fake_sweep(monkeypatch, [([77], []), ([], []), ([], [])], carries=lambda pid: True)
    assert sandbox._kill_escaped(("/x/ok", "/x/no")) == 1
    assert sent == [(77, signal.SIGSTOP), (77, signal.SIGKILL)]


def test_stopped_escapee_is_killed_even_if_the_sweep_is_interrupted(monkeypatch):
    sent = _fake_sweep(monkeypatch, [([77], []), KeyboardInterrupt()], carries=lambda pid: True)
    with pytest.raises(KeyboardInterrupt):
        sandbox._kill_escaped(("/x/ok", "/x/no"))
    assert (77, signal.SIGKILL) in sent        # never left stopped forever


# ---- ledger: a reused reservation id must not inherit a stale "billed" mark

def test_new_reservation_reusing_a_billed_id_can_be_released(tmp_path):
    conn = connect(tmp_path / "s.db")
    led = Ledger(conn, Budget(), PRICES)
    held = led.reserve(task_id="t", tier="cheap", estimate_usd=0.5)
    conn.execute("BEGIN IMMEDIATE")             # a caller's own transaction around the record
    led.record(tier="cheap", usage=Usage(input_tokens=1, output_tokens=1), task_id="t",
               reservation_id=held)
    conn.execute("COMMIT")                      # the hold's row is gone now
    again = led.reserve(task_id="t", tier="cheap", estimate_usd=0.5)
    assert again == held                        # SQLite reused the rowid of the deleted max row
    led.release(again)                          # this request was never sent
    assert conn.execute("SELECT COUNT(*) FROM spend_reservations").fetchone()[0] == 0
