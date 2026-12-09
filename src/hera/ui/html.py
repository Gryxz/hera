"""A static, self-contained HTML report of the views (UX-T04, DR-UX2 option B).

One file: no script, no link, no image, no external reference, a CSP meta tag as a second line of defence.
Every text value is cut to one line (control characters become `?`) and passed through html.escape; numbers
are formatted with str only. Nothing here starts a server or opens a connection."""
from __future__ import annotations

import html as _html
import os
from pathlib import Path
import tempfile
import time
from collections.abc import Mapping, Sequence

from . import render as _text
from . import views

ROW_LIMIT = 500
CSP = "default-src 'none'; style-src 'unsafe-inline'"
STYLE = ("body{font:14px/1.4 system-ui,sans-serif;margin:2em;color:#222;background:#fff}"
         "h1{font-size:1.4em}h2{font-size:1.1em;margin-top:1.6em}"
         "table{border-collapse:collapse}th,td{border:1px solid #bbb;padding:2px 8px;text-align:left;"
         "vertical-align:top}th{background:#eee}.note{color:#666;font-size:.9em}"
         "nav a{margin-right:1em}svg{border:1px solid #bbb;background:#fafafa}")


def publish(target: Path, data: bytes, *, force: bool) -> None:
    """Publish complete HTML bytes without overwriting a concurrently created file unless forced."""
    tmp_name = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=target.parent,
            prefix=".hera-report-",
            delete=False,
        ) as tmp:
            tmp_name = tmp.name
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
        if force:
            os.replace(tmp_name, target)
        else:
            os.link(tmp_name, target)
    finally:
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except FileNotFoundError:
                pass


def _t(v: object) -> str:
    """A text value: one line, control characters neutralised, escaped for text and attributes."""
    return _html.escape(_text.clean(v), quote=True)


def _n(v: object) -> str:
    """A number (or a value shown as one): str() of an int/float/bool only."""
    if isinstance(v, (int, float)):
        return str(v)
    return _t(v)


def _utc(v: float | None) -> str:
    return "-" if v is None else time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(v))


def svg_line(points: Sequence[tuple[int, int]], *, width: int = 600, height: int = 160) -> str:
    """An inline SVG polyline. Only integers go into it: the points are rescaled with integer arithmetic."""
    for p in points:
        if len(p) != 2 or any(type(c) is not int for c in p):
            raise TypeError("svg_line points must be pairs of int")
    if type(width) is not int or type(height) is not int:
        raise TypeError("width and height must be int")
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    pad = 4
    out = []
    if points:
        x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
        for x, y in points:
            px = width // 2 if x1 == x0 else pad + (x - x0) * (width - 2 * pad) // (x1 - x0)
            py = height // 2 if y1 == y0 else height - pad - (y - y0) * (height - 2 * pad) // (y1 - y0)
            out.append(f"{px},{py}")
    return (f'<svg viewBox="0 0 {width} {height}" width="{width}" '
            f'height="{height}" role="img"><polyline fill="none" stroke="#1f5fa8" stroke-width="2" '
            f'points="{" ".join(out)}"/></svg>')


def _table(head: Sequence[str], rows: Sequence[Sequence[str]], total: int | None = None) -> str:
    """`rows` are already-escaped cell strings."""
    total = len(rows) if total is None else total
    cut = total > ROW_LIMIT
    body = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows[:ROW_LIMIT])
    if not rows:
        body = f'<tr><td colspan="{len(head)}">none</td></tr>'
    note = f'<p class="note">cut at {ROW_LIMIT} rows</p>' if cut else ""
    return ("<table><thead><tr>" + "".join(f"<th>{_t(h)}</th>" for h in head) + "</tr></thead><tbody>"
            + body + "</tbody></table>" + note)


def _section(anchor: str, title: str, inner: str) -> str:
    return f'<section id="{anchor}"><h2>{_t(title)}</h2>{inner}</section>'


def _chart_points(rounds: Sequence[views.DacpRound]) -> list[tuple[int, int]]:
    """(round, probe_loss_e6) per round: the integer mean of the slots that reported one."""
    pts = []
    for r in sorted(rounds, key=lambda r: (r.round, r.lineage)):
        vals = [s.probe_loss_e6 for s in r.slots if s.probe_loss_e6 is not None]
        if vals:
            pts.append((r.round, sum(vals) // len(vals)))
    return pts


def _dacp_section(i: int, detail: views.DacpDetail) -> str:
    summary = _table(("status", "head round", "lineage", "steps", "wire bytes", "bytes per step"), [
        (_t(detail.status), *(_n(_text.value_or_dash(v)) for v in
                              (detail.head_round, detail.head_lineage, detail.steps_total,
                               detail.wire_bytes_total, detail.bytes_per_step)))])
    rounds = _table(("round", "lineage", "state", "reason", "accepted", "rejected"), [
        (_n(r.round), _n(r.lineage), _t(r.state), _t(r.reason or "-"), _n(r.accepted), _n(r.rejected))
        for r in detail.rounds])
    workers = _table(("worker", "delivered", "accepted", "rejected by reason", "dropped"), [
        (_t(w.worker_id), _n(w.delivered), _n(w.accepted),
         _t(", ".join(f"{reason}={count}" for reason, count in w.rejected_by_reason) or "-"), _n(w.dropped))
        for w in detail.workers])
    heldout = [(step, correct * 1_000_000 // count) for step, correct, count in detail.heldout if count]
    charts = "<h3>Probe loss per round (millionths)</h3>"
    charts += svg_line(detail.probe_loss) if detail.probe_loss else '<p class="note">no probe loss recorded</p>'
    charts += "<h3>Held-out accuracy per round</h3>"
    charts += svg_line(heldout) if heldout else '<p class="note">no held-out accuracy recorded</p>'
    if detail.heldout:
        charts += _table(("round", "correct", "total"),
                         [(_n(r), _n(correct), _n(count)) for r, correct, count in detail.heldout])
    return _section(f"dacp-{i}", f"DACP job {detail.job_id}", summary + rounds + workers + charts)


def render(v: Mapping[str, object], *, generated_at: float) -> str:
    ov = v.get("overview")
    parts = []
    if ov is not None:
        parts.append(_section("overview", "Overview", _table(("what", "value"), [
            (_t("model calls"), _n(ov.model_calls)), (_t("spend (USD)"), _n(round(ov.spend_usd, 4))),
            (_t("transmissions sent"), _n(ov.sent)), (_t("transmissions blocked"), _n(ov.blocked)),
            (_t("transmission log chain"), _t("intact" if ov.chain_ok else f"BROKEN at seq {ov.chain_bad_seq}"))])))
    task = v.get("task")
    if task is not None and task.task_id:
        evs = [(_n(e.seq), _t(_utc(e.at)), _t(e.kind)) for e in task.events]
        title = f"Newest task {task.task_id} ({task.status if task.status is not None else 'unknown'})"
    else:
        evs, title = [], "Newest task"
    parts.append(_section("task", title, _table(("seq", "time (UTC)", "event"), evs[-ROW_LIMIT:], total=len(evs))))
    jobs = v.get("jobs") or ()
    parts.append(_section("jobs", "Jobs", _table(
        ("job", "task", "worker", "state", "attempt", "epoch"),
        [(_t(j.job_id), _t(j.task_id), _t(j.worker_id or "-"), _t(j.state), _n(j.attempt), _n(j.epoch))
         for j in jobs])))
    parts.append(_section("workers", "Workers", _table(
        ("worker", "enabled", "address", "certificate", "labels", "running"),
        # the address is shown without its scheme, so the document holds no URL a viewer could follow
        [(_t(w.worker_id), _t("on" if w.enabled else "off"), _t(w.url.split("://", 1)[-1]),
          _t(w.fingerprint_prefix + "..."), _t(",".join(w.labels) or "-"), _n(w.jobs_running))
         for w in (v.get("workers") or ())])))
    djobs, drounds = v.get("dacp_jobs") or (), v.get("dacp_rounds") or ()
    details = v.get("dacp_details") or ()
    if details:
        parts.extend(_dacp_section(i, detail) for i, detail in enumerate(details, start=1))
    elif djobs:
        by_job = v.get("dacp_rounds_by_job") or {djobs[0].job_id: drounds}
        inner = _table(("job", "status", "head round", "rounds by state"),
                       [(_t(j.job_id), _t(j.status), _t("-" if j.head_round is None else j.head_round),
                         _t(" ".join(f"{s}={n}" for s, n in j.rounds_by_state))) for j in djobs])
        for j in djobs:
            rs = by_job.get(j.job_id) or ()
            inner += f"<h3>{_t('Job ' + j.job_id)}: probe loss per round (millionths)</h3>"
            inner += svg_line(_chart_points(rs)) if _chart_points(rs) else '<p class="note">no probe loss recorded</p>'
            inner += _table(("round", "lineage", "state", "reason", "slots"),
                            [(_n(r.round), _n(r.lineage), _t(r.state), _t(r.reason),
                              _t(" ".join(f"slot{s.slot}={s.worker_id or '-'}:{s.state}" for s in r.slots)))
                             for r in rs])
        parts.append(_section("dacp", "DACP", inner))
    if v.get("dacp_details_truncated"):
        parts.append(f'<p class="note">Showing up to {ROW_LIMIT} DACP jobs. Other older DACP jobs omitted.</p>')
    parts.append(_section("experiments", "Experiments", _table(
        ("experiment", "kind", "target", "created (UTC)", "status", "incumbent"),
        [(_t(x.id), _t(x.kind), _t(x.target or "-"), _t(_utc(x.created)), _t(x.status), _t("yes" if x.incumbent else "no"))
         for x in (v.get("experiments") or ())])))
    nav = "<nav>" + "".join(f'<a href="#{a}">{_t(a)}</a>' for a in
                            ("overview", "task", "jobs", "workers", "experiments"))
    if details:
        nav += '<a href="#dacp-1">DACP</a>'
    nav += "</nav>"
    return _document(nav + "".join(parts), generated_at=generated_at)


def _document(body: str, *, generated_at: float) -> str:
    stamp = _t("generated " + _utc(generated_at) + " UTC; read-only snapshot of the state store")
    return ("<!doctype html>\n<html lang=\"en\"><head><meta charset=\"utf-8\">"
            f"<meta http-equiv=\"Content-Security-Policy\" content=\"{CSP}\">"
            f"<title>HERA report</title><style>{STYLE}</style></head><body>"
            f"<h1>HERA report</h1><p class=\"note\">{stamp}</p>{body}</body></html>\n")


def render_attempts(conn, *, generated_at: float, task_id: str | None, since: float | None) -> str:
    """Render only the safe projection of matching finished attempts."""
    from ..report import attempt_listing

    rows = [(_t(r["task_id"]), _n(r["seq"]), _t(r["id"]), _t(_utc(r["started_at"])), _t(r["status"]))
            for r in attempt_listing(conn, since=since, task_id=task_id, limit=ROW_LIMIT + 1)]
    filters = []
    if task_id is not None:
        filters.append("task " + repr(task_id))
    if since is not None:
        filters.append("started on or after " + _utc(since) + " UTC")
    note = f'<p class="note">{_t(", ".join(filters))}</p>'
    table = _table(("task", "attempt", "id", "started (UTC)", "status"), rows)
    return _document(note + _section("attempts", "Finished attempts", table), generated_at=generated_at)


def collect_all(conn) -> dict:
    """The views for the report: like `watch.collect` but with the 500-row limits (one extra row is read so a
    cut can be noted)."""
    task_id, last_seq = views.latest_task(conn)
    lim = ROW_LIMIT + 1
    task = (views.task_events(conn, task_id, after_seq=max(last_seq - lim, 0), limit=lim) if task_id
            else views.TaskView("", None, ()))
    djobs = views.dacp_jobs(conn, limit=lim)
    details = tuple(detail for j in djobs[:ROW_LIMIT] if (detail := views.dacp_detail(conn, j.job_id)) is not None)
    return {"overview": views.overview(conn), "task": task, "jobs": views.jobs(conn, limit=lim),
            "workers": views.workers(conn), "dacp_details": details, "dacp_details_truncated": len(djobs) > ROW_LIMIT,
            "experiments": views.experiments(conn)}
