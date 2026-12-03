"""Pure text rendering of the views for a terminal (UX-T03). No I/O, no clock, no escape sequences."""
from __future__ import annotations

import time
from collections.abc import Mapping

EVENTS_SHOWN, JOBS_SHOWN, ROUNDS_SHOWN, EXPERIMENTS_SHOWN = 10, 5, 5, 5


def clean(value: object) -> str:
    """str(value) with every control character (C0, DEL, C1, line and paragraph separators) replaced by `?`,
    so a stored string can never emit an escape sequence or start a new line."""
    return "".join("?" if (ord(c) < 32 or 0x7F <= ord(c) <= 0x9F or c in "  ") else c
                   for c in str(value))


def _dacp_lines(detail) -> list[str]:
    lines = [f"== DACP {detail.job_id} ==",
             f"{detail.status}  head round: {value_or_dash(detail.head_round)}  "
             f"lineage: {value_or_dash(detail.head_lineage)}",
             f"steps: {value_or_dash(detail.steps_total)}  wire bytes: {detail.wire_bytes_total}  "
             f"bytes per step: {value_or_dash(detail.bytes_per_step)}"]
    for worker in detail.workers:
        rejects = ", ".join(f"{reason}={count}" for reason, count in worker.rejected_by_reason) or "-"
        lines.append(f"  {worker.worker_id} delivered={worker.delivered} accepted={worker.accepted} "
                     f"dropped={worker.dropped} rejected: {rejects}")
    for rnd in detail.rounds:
        reason = f" ({rnd.reason})" if rnd.reason else ""
        lines.append(f"  round {rnd.round} lineage {rnd.lineage} {rnd.state}{reason}  "
                     f"accepted={rnd.accepted} rejected={rnd.rejected}")
    return lines


def value_or_dash(value: object) -> str:
    return "-" if value is None else str(value)


def sections(v: Mapping[str, object]) -> list[str]:
    """Every line of the screen, uncut."""
    detail = v.get("dacp_detail")
    out = _dacp_lines(detail) if detail else []
    ov = v.get("overview")
    out.append("== overview ==" + ("" if v.get("generated_at") is None else
                                   "  " + time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(v["generated_at"]))))
    if ov is not None:
        out.append(f"model calls: {ov.model_calls}  spend: ${ov.spend_usd:.4f}  transmissions: {ov.sent} sent, "
                   f"{ov.blocked} blocked  chain: " + ("intact" if ov.chain_ok else f"BROKEN at seq {ov.chain_bad_seq}"))
    task = v.get("task")
    if task is None or not task.task_id:
        out.append("== task ==")
        out.append("  (no tasks)")
    else:
        out.append(f"== task {task.task_id} ({task.status if task.status is not None else 'unknown'}) ==")
        for e in task.events[-EVENTS_SHOWN:]:
            out.append(f"[{e.seq}] {e.kind}")
    out.append("== jobs ==")
    jobs = v.get("jobs") or ()
    out += [f"  {j.job_id}  {j.task_id}  {j.worker_id or '-'}  {j.state}  attempt={j.attempt}"
            for j in jobs[:JOBS_SHOWN]] or ["  (none)"]
    out.append("== workers ==")
    out += [f"  {w.worker_id}  {'on' if w.enabled else 'off'}  {w.url}  {w.fingerprint_prefix}...  "
            f"{','.join(w.labels) or '-'}  running={w.jobs_running}" for w in (v.get("workers") or ())] or ["  (none)"]
    djobs, drounds = v.get("dacp_jobs") or (), v.get("dacp_rounds") or ()
    if detail is None and (djobs or drounds):
        out.append("== dacp ==")
        for j in djobs:
            out.append(f"  job {j.job_id}  {j.status}  head={'-' if j.head_round is None else j.head_round}  "
                       + " ".join(f"{s}={n}" for s, n in j.rounds_by_state))
        for r in drounds[:ROUNDS_SHOWN]:
            out.append(f"  round {r.round} lineage {r.lineage} {r.state}"
                       + (f" ({r.reason})" if r.reason else "") + ": "
                       + " ".join(f"slot{s.slot}={s.worker_id or '-'}:{s.state}" for s in r.slots))
    out.append("== experiments ==")
    out += [f"  {'*' if x.incumbent else ' '}{x.id} {x.kind} {x.target or '-'} {x.status}"
            for x in (v.get("experiments") or ())[:EXPERIMENTS_SHOWN]] or ["  (none)"]
    return out


def frame(views: Mapping[str, object], *, width: int, height: int) -> list[str]:
    """The screen as lines, each at most `width` characters, at most `height` lines (the last says how many
    were cut)."""
    lines = [clean(x)[:max(width, 0)] for x in sections(views)]
    if height >= 0 and len(lines) > height:
        keep = max(height - 1, 0)
        lines = lines[:keep] + ([f"... {len(lines) - keep} more lines"[:max(width, 0)]] if height >= 1 else [])
    return lines
