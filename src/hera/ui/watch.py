"""`hera watch`: a read-only screen that repaints every few seconds (UX-T03). Standard library only, no
curses, no keyboard: stop it with Ctrl-C. Each frame opens a fresh read-only connection and closes it."""
from __future__ import annotations

import os
import shutil
import sys
import time

from . import readonly, render, views

MIN_INTERVAL, MAX_INTERVAL = 1, 3600
CLEAR = "\x1b[H\x1b[2J"


def add_parser(sub) -> None:
    p = sub.add_parser("watch", help="a read-only screen of tasks, jobs, workers and experiments that refreshes "
                                     "every few seconds (Ctrl-C stops it)")
    p.add_argument("--interval", type=float, default=2, metavar="SECONDS",
                   help=f"seconds between frames, {MIN_INTERVAL} to {MAX_INTERVAL} (default 2)")
    p.add_argument("--once", action="store_true", help="print one frame and exit")
    p.add_argument("--dacp", metavar="JOB", help="show a DACP job first")
    p.add_argument("--plain", action="store_true",
                   help="never clear the screen: each frame is followed by a line of dashes")


def collect(conn, generated_at: float, *, dacp_job: str | None = None) -> dict:
    task_id, last_seq = views.latest_task(conn)
    task = views.task_events(conn, task_id, after_seq=max(last_seq - render.EVENTS_SHOWN, 0)) if task_id \
        else views.TaskView("", None, ())
    djobs = views.dacp_jobs(conn)
    return {"generated_at": generated_at, "overview": views.overview(conn), "task": task,
            "jobs": views.jobs(conn, limit=render.JOBS_SHOWN), "workers": views.workers(conn),
            "dacp_detail": views.dacp_detail(conn, dacp_job) if dacp_job is not None else None,
            "dacp_jobs": djobs,
            "dacp_rounds": views.dacp_rounds(conn, djobs[0].job_id, limit=render.ROUNDS_SHOWN) if djobs else (),
            "experiments": views.experiments(conn)}


def run(a, *, out=None, sleep=time.sleep, now=time.time, size=shutil.get_terminal_size) -> int:
    out = sys.stdout if out is None else out       # looked up per call so a redirected stdout is honoured
    if not (MIN_INTERVAL <= a.interval <= MAX_INTERVAL):
        print(f"error: --interval must be between {MIN_INTERVAL} and {MAX_INTERVAL} seconds", file=sys.stderr)
        return 2
    terminal = (not a.plain and out.isatty() and os.environ.get("TERM") != "dumb"
                and not os.environ.get("NO_COLOR"))
    try:
        while True:
            try:
                conn = readonly.open_readonly()
            except FileNotFoundError:
                print("error: no state store yet; run `hera init`", file=sys.stderr)
                return 3
            except readonly.SchemaMismatch as e:
                print(f"error: {e}", file=sys.stderr)
                return 3
            try:
                dacp_job = getattr(a, "dacp", None)
                data = collect(conn, now(), dacp_job=dacp_job)
            finally:
                conn.close()
            if dacp_job is not None and data["dacp_detail"] is None:
                print("error: unknown DACP job", file=sys.stderr)
                return 3
            cols, rows = size()
            lines = render.frame(data, width=cols, height=rows)
            if terminal:
                out.write(CLEAR + "\n".join(lines) + "\n")
            else:
                out.write("\n".join(lines) + "\n" + "-" * cols + "\n")
            if hasattr(out, "flush"):
                out.flush()
            if a.once:
                return 0
            sleep(a.interval)
    except KeyboardInterrupt:
        return 0
