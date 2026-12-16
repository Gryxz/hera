from datetime import datetime
from pathlib import Path

import pytest


@pytest.fixture
def quota(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from examples.output_loop import quota_status
    return quota_status


def test_claude_separates_ansi_session_and_week(quota):
    now = datetime(2026, 12, 8, 1, 20, tzinfo=quota.TORONTO)
    terminal = (
        b"Sonnet\x1b[19G5.5\x1b[23G\xc2\xb7\x1b[25GClaude\x1b[32GPro\n"
        b"Current\x1b[11Gsession\n"
        b" 11%\x1b[58Gused\nResets\x1b[10G4:19am\x1b[17G(America/Toronto)\n"
        b"Current week (all models)\n"
        b"9% used\nResets Dec 8 at 10:59 pm (America/Toronto)"
    )
    usage = quota.parse_claude(terminal, now)
    assert usage["session"] == dict(used_percent=11, remaining_percent=89,
                                    resets_at="2026-12-08T04:19:00-05:00")
    assert usage["week"] == dict(used_percent=9, remaining_percent=91,
                                 resets_at="2026-12-08T22:59:00-05:00")
    with pytest.raises(ValueError):
        quota.parse_claude(terminal.split(b"Current week")[0], now)
    with pytest.raises(ValueError):
        quota.parse_claude(terminal.replace(b"Sonnet", b"Opus"), now)
    with pytest.raises(ValueError, match="stale"):
        quota.parse_claude(terminal, now.replace(hour=6))


def test_claude_rolls_near_midnight_and_end_of_year(quota):
    now = datetime(2026, 12, 31, 23, 30, tzinfo=quota.TORONTO)
    assert quota.claude_reset("12:45am", now).isoformat() == "2027-01-01T00:45:00-05:00"
    assert quota.claude_reset("Jan 2 at 8:10pm", now).isoformat() == "2027-01-02T20:10:00-05:00"


def test_limited_week_takes_priority_and_codex_timestamps_are_separate(quota):
    now = datetime(2026, 12, 8, 1, 20, tzinfo=quota.TORONTO)
    current = int(now.timestamp())
    primary = dict(usedPercent=100, resetsAt=current + 3600, windowDurationMins=300)
    secondary = dict(usedPercent=81, resetsAt=current + 7200, windowDurationMins=10080)
    windows = quota.parse_codex(dict(primary=primary, secondary=secondary), now)
    assert quota.recommendation(windows) == ("wait_for_session", "2026-12-08T02:20:00-05:00")
    assert windows["week"]["remaining_percent"] == 19
    finished = quota.parse_codex(dict(primary=primary, secondary=secondary | {"usedPercent": 100}), now)
    assert quota.recommendation(finished) == ("wait_for_week", "2026-12-08T03:20:00-05:00")
    with pytest.raises(ValueError):
        quota.parse_codex({"primary": primary}, now)


def test_claude_waits_for_both_rows_after_loading(quota, monkeypatch):
    now = datetime(2026, 12, 8, 2, tzinfo=quota.TORONTO)
    loading = b"Sonnet 5.5 \xc2\xb7 Claude Pro\nLoading usage data..."
    partial = loading + b"\nCurrent session 11% used Resets 4:19am (America/Toronto)"
    complete = partial + b"\nCurrent week (all models) 9% used Resets Dec 8 at 10:59pm (America/Toronto)"

    def chunks(fd, timeout):
        assert fd == 4
        assert timeout > 6
        yield loading
        yield partial
        yield complete
        pytest.fail("the probe kept waiting after receiving both limits")

    monkeypatch.setattr(quota, "read_chunks", chunks)
    assert quota.read_claude_usage(4, now) == quota.parse_claude(complete, now)


@pytest.mark.parametrize(
    ("display", "reason"),
    [
        (b"Loading usage data...", "usage_loading_timeout"),
        (b"Loading usage data... Failed to load usage data: private text", "usage_fetch_failed"),
        (b"Unrecognized terminal output", "usage_rows_unavailable"),
    ],
)
def test_claude_unavailable_uses_fixed_diagnostic(quota, monkeypatch, display, reason):
    monkeypatch.setattr(quota, "read_chunks", lambda fd, timeout: iter([display]))
    now = datetime(2026, 12, 8, 2, tzinfo=quota.TORONTO)
    with pytest.raises(quota.ClaudeUsageUnavailable, match=f"^{reason}$"):
        quota.read_claude_usage(4, now)
