"""Read subscription headroom from installed Claude Code and Codex clients on macOS."""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta
import fcntl
import json
import os
from pathlib import Path
import pty
import re
import select
import shutil
import struct
import subprocess
import tempfile
import termios
import time
from zoneinfo import ZoneInfo

TORONTO = ZoneInfo("America/Toronto")
ANSI = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-?]*[ -/]*[@-~]")
CLAUDE_ROWS = re.compile(
    r"Current\s+(?P<kind>session|week\s*\(all models\))"
    r"(?:(?!Current\s+(?:session|week)).){0,600}?(?P<used>\d{1,3})\s*%\s*used"
    r".{0,120}?Resets\s+(?P<reset>(?:[A-Za-z]{3}\s+\d{1,2}\s+at\s+)?"
    r"\d{1,2}:\d{2}\s*[ap]m)\s*\(America/Toronto\)", re.I,
)
CAP = 262_144
CLAUDE_USAGE_TIMEOUT = 20


class ClaudeUsageUnavailable(ValueError):
    """A fixed diagnostic safe to report without retaining terminal output."""


def terminal_text(data: bytes) -> str:
    return " ".join(ANSI.sub(" ", data.decode("utf8", errors="replace")).split())


def window(used, reset, now):
    if type(used) not in (int, float) or not 0 <= used <= 100 or reset <= now:
        raise ValueError("invalid or stale window")
    return {"used_percent": used, "remaining_percent": 100 - used, "resets_at": reset.isoformat()}


def claude_reset(label, now):
    label = " ".join(label.lower().split()).replace(" am", "am").replace(" pm", "pm")
    if " at " not in label:
        hour = datetime.strptime(label, "%I:%M%p").time()
        reset = datetime.combine(now.date(), hour, TORONTO)
        if reset <= now:
            reset += timedelta(days=1)
        if reset.timestamp() - now.timestamp() > 6 * 3600:
            raise ValueError("Claude session reset is stale")
        return reset
    info = datetime.strptime(f"{now.year} {label}", "%Y %b %d at %I:%M%p").replace(tzinfo=TORONTO)
    if info < now - timedelta(days=180):
        info = info.replace(year=info.year + 1)
    return info


def parse_claude(data, now):
    # Cursor motion in this view separates visible labels from values. No payload text is retained.
    clean = terminal_text(data)
    if not re.search(r"Sonnet\s+[\d.]+\s*·\s*Claude\s+Pro", clean, re.I):
        raise ValueError("Sonnet Pro session was not shown")
    windows = {}
    for match in CLAUDE_ROWS.finditer(clean):
        label = "session" if match["kind"].lower() == "session" else "week"
        windows[label] = window(int(match["used"]), claude_reset(match["reset"], now), now)
    if set(windows) != {"session", "week"}:
        raise ValueError("both Claude limits were not visible")
    return windows


def read_claude_usage(fd: int, now: datetime) -> dict:
    data = b""
    for data in read_chunks(fd, CLAUDE_USAGE_TIMEOUT):
        clean = terminal_text(data).casefold()
        if "failed to load usage data" in clean:
            raise ClaudeUsageUnavailable("usage_fetch_failed")
        try:
            return parse_claude(data, now)
        except ValueError:
            continue
    if "loading usage data" in terminal_text(data).casefold():
        raise ClaudeUsageUnavailable("usage_loading_timeout")
    raise ClaudeUsageUnavailable("usage_rows_unavailable")


def parse_codex(document, now):
    windows = {}
    for kind, field in (("session", "primary"), ("week", "secondary")):
        value = document.get(field)
        if not isinstance(value, dict):
            raise ValueError("missing Codex quota window")
        reset = datetime.fromtimestamp(value["resetsAt"], TORONTO)
        windows[kind] = window(value["usedPercent"], reset, now)
        if type(value.get("windowDurationMins")) is int:
            windows[kind]["duration_minutes"] = value["windowDurationMins"]
    return windows


def safe_env():
    env = {key: os.environ[key] for key in ("HOME", "USER", "LOGNAME", "TMPDIR", "LANG", "SHELL")
           if key in os.environ}
    env.update(PATH="/usr/bin:/bin", TERM="xterm-256color", DISABLE_AUTOUPDATER="1",
               CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1")
    return env


def read_chunks(fd, timeout):
    deadline = time.monotonic() + timeout
    data = b""
    while len(data) < CAP:
        left = deadline - time.monotonic()
        if left <= 0 or not select.select([fd], [], [], left)[0]:
            return
        try:
            chunk = os.read(fd, min(8192, CAP - len(data)))
        except OSError:
            return
        if not chunk:
            return
        data += chunk
        yield data


def stop(process):
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(1)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def claude_usage(directory, now):
    if not directory.is_dir() or any(directory.iterdir()) or (Path("/tmp").resolve() not in directory.parents):
        raise ValueError("Claude quota check requires the existing trusted empty scratch directory")
    executable = shutil.which("claude")
    if executable is None:
        raise ValueError("Claude Code unavailable")
    master, slave = pty.openpty()
    try:
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 120, 0, 0))
        command = [executable, "--model", "sonnet", "--safe-mode", "--tools", "",
                   "--strict-mcp-config", "--setting-sources", "", "--settings",
                   '{"disableClaudeAiConnectors":true}', "/usage"]
        proc = subprocess.Popen(command, cwd=directory, stdin=slave, stdout=slave, stderr=slave,
                                env=safe_env(), start_new_session=True)
        try:
            return read_claude_usage(master, now)
        finally:
            stop(proc)
    finally:
        os.close(master)
        os.close(slave)


def codex_usage(now):
    executable = shutil.which("codex")
    if executable is None:
        raise ValueError("Codex CLI unavailable")
    messages = [
        dict(id=1, method="initialize", params={"clientInfo": {"name": "hera-quota", "version": "1"}}),
        {"method": "initialized"},
        dict(id=2, method="account/rateLimits/read", params={}),
    ]
    with tempfile.TemporaryDirectory(prefix="hera-codex-quota-") as directory:
        profile = Path(directory) / "quota.sb"
        roots = [Path.home() / part for part in ("Documents", "Desktop", ".agents", ".codex/skills",
                                                ".codex/plugins", ".codex/memories")]
        rules = " ".join("(subpath " + json.dumps(str(path)) + ")" for path in roots)
        profile.write_text("(version 1)(allow default)(deny file-read* " + rules + ")")
        arguments = ["/usr/bin/sandbox-exec", "-f", str(profile), executable, "app-server", "--stdio"]
        with subprocess.Popen(arguments, cwd=directory, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, env=safe_env()) as proc:
            try:
                proc.stdin.write("".join(json.dumps(item) + "\n" for item in messages).encode())
                proc.stdin.flush()
                for data in read_chunks(proc.stdout.fileno(), 8):
                    for line in data.split(b"\n")[:-1]:
                        row = json.loads(line)
                        if row.get("id") == 2:
                            return parse_codex(row["result"]["rateLimits"], now)
                raise ValueError("Codex returned no quota snapshot")
            finally:
                stop(proc)


def recommendation(windows):
    if windows["week"]["remaining_percent"] == 0:
        return "wait_for_week", windows["week"]["resets_at"]
    if windows["session"]["remaining_percent"] == 0:
        return "wait_for_session", windows["session"]["resets_at"]
    return "headroom", None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--claude-cwd", type=Path, help="an existing trusted empty /tmp directory for /usage")
    parser.add_argument("--provider", choices=("claude", "codex", "both"), default="both")
    args = parser.parse_args()
    if args.provider in ("claude", "both") and args.claude_cwd is None:
        parser.error("--claude-cwd is required when checking Claude")
    now = datetime.now(TORONTO)
    checks = {"claude": lambda: claude_usage(args.claude_cwd.resolve(), now), "codex": lambda: codex_usage(now)}
    report = {"observed_at": now.isoformat()}
    for name, usage in checks.items():
        if args.provider not in (name, "both"):
            continue
        try:
            windows = usage()
            state, reset = recommendation(windows)
            week = windows["week"]
            hours_left = (datetime.fromisoformat(week["resets_at"]).timestamp() - now.timestamp()) / 3600
            report[name] = {"status": state, "resume_at": reset, "windows": windows,
                            "weekly_percentage_points_per_hour": round(week["remaining_percent"] / hours_left, 2)}
        except ClaudeUsageUnavailable as exc:
            report[name] = {"status": "unverified", "reason": str(exc)}
        except (OSError, ValueError, TypeError, KeyError, OverflowError):
            report[name] = {"status": "unverified"}
    print(json.dumps(report, indent=2))
    return 2 if any(isinstance(value, dict) and value["status"] == "unverified" for value in report.values()) else 0


if __name__ == "__main__":
    raise SystemExit(main())
