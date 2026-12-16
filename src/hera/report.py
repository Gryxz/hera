"""The learning ledger and the report built from it (step S9).

``attempt_records`` joins what HERA already stores about every FINISHED attempt (``attempts``,
``turns``, ``task_events``, ``receipts``, ``verdicts``, ``attributions``, ``model_calls``) into one
record per attempt. Nothing here reads model text: a record holds identifiers, statuses, counts,
verdicts and dollars that HERA's own code produced. There is no table of its own; the records are
recomputed from the stored data every time, so they cannot drift from it.

``summary`` turns records into numbers and ``render_summary`` into text. Every rate carries its
counts ("3/7") and anything with fewer than ``SMALL_N`` observations is marked "(n<5)": a rate over a
handful of attempts says almost nothing. See docs/AGENT.md, "Reading the report".

Dollars: an attempt's own dollars are the sum of its turns (``turns.usd``, priced when the reply was
stored); a diagnosis call is attributed to the attempt it followed. A task's total comes from the
cost ledger (``model_calls``), so it also holds any call that no attempt row accounts for.
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict, dataclass, replace

SMALL_N = 5
PASS = "PASS"
_RETRY_EVENTS = ("retry", "fresh_candidate", "escalate")
HUMAN_JUDGEMENT = "human_judgement"      # the task event `hera task judge` appends; read here, never by a decision


@dataclass(frozen=True)
class AttemptRecord:
    task_id: str
    attempt_seq: int
    attempt_id: str
    candidate: str
    tier: str
    provider: str
    model_id: str
    status: str                       # the attempt's end status (submitted, disputed, budget_censored, ...)
    turns: int
    usd: float                        # this attempt's turns
    diagnosis_usd: float              # a diagnosis call that followed this attempt
    diagnosis_calls: int
    task_usd: float                   # the whole task, from the cost ledger (the same on every record of a task)
    plan: str                         # "fresh" | "retry" | "escalate" | "" (no orchestrator log)
    rung: int | None
    feedback_kind: str
    diagnosis_seq: int | None         # a fresh candidate that was told a diagnosis: that event's seq
    receipt_id: str | None            # the verification that followed (full checks), if any
    verdict: str | None
    attribution: str | None           # the verdict's attribution; a PASS has none
    in_process_only: tuple            # requirement ids that passed on in-process checks alone
    unsandboxed: bool | None          # the verdict was reached with no sandbox (None: not verified)
    declared_scope: tuple
    out_of_scope: int | None          # changed paths outside the declared scope, from the stored audit
    started_at: float
    ended_at: float
    later_attempt_passed: bool = False
    arm: str = "hera"                 # the pilot arm of the task (from its routing event; older logs: hera)
    judgement: str | None = None      # a person's latest opinion of the task's final change: "correct" | "wrong" | None

    @property
    def passed(self) -> bool:
        return self.verdict == PASS

    def to_dict(self) -> dict:
        d = asdict(self)
        d["in_process_only"] = list(self.in_process_only)
        d["declared_scope"] = list(self.declared_scope)
        return d


# ---- reading the store -----------------------------------------------------------------------
def _task_events(conn: sqlite3.Connection, task_id: str) -> list[dict]:
    return [{"seq": r["seq"], "at": r["at"], "kind": r["kind"], "detail": json.loads(r["detail_json"] or "{}")}
            for r in conn.execute("SELECT seq, at, kind, detail_json FROM task_events WHERE task_id=? ORDER BY seq",
                                  (task_id,))]


def _receipt_facts(conn: sqlite3.Connection, receipt_id: str | None) -> dict | None:
    if not receipt_id:
        return None
    row = conn.execute("SELECT receipt_json FROM receipts WHERE id=?", (receipt_id,)).fetchone()
    if row is None:
        return None
    doc = json.loads(row["receipt_json"])
    ev = doc.get("evidence", {})
    flags = ev.get("audit", {}).get("flags", [])
    verdict = conn.execute("SELECT verdict FROM verdicts WHERE receipt_id=?", (receipt_id,)).fetchone()
    attr = conn.execute("SELECT label FROM attributions WHERE receipt_id=? AND superseded_by IS NULL "
                        "AND rule != 'weak_check_counted' ORDER BY id LIMIT 1", (receipt_id,)).fetchone()
    return {"verdict": verdict["verdict"] if verdict else None,
            "attribution": attr["label"] if attr else None,
            "in_process_only": tuple(ev.get("in_process_only", [])),
            "unsandboxed": _unsandboxed(ev),
            "out_of_scope": sum(1 for f in flags if f and f[0] == "out_of_declared_scope"),
            "include_hidden": bool(ev.get("include_hidden", True))}


def _unsandboxed(ev: dict) -> bool | None:
    """True if any part of the verification ran with no sandbox; None if the receipt does not say
    (an unknown mechanism never counts as verified)."""
    mech = ev.get("mechanism")
    if not mech:
        return None
    contract = ev.get("contract") or {}
    return mech == "none" or (bool(contract.get("ran")) and contract.get("mechanism") == "none")


def _fallback_receipt(conn: sqlite3.Connection, task_id: str, commit: str | None) -> str | None:
    """An attempt with no orchestrator log: the latest full verification of its final commit."""
    if not commit:
        return None
    for r in conn.execute("SELECT id FROM receipts WHERE task_id=? AND candidate_commit=? ORDER BY created_at DESC",
                          (task_id, commit)):
        facts = _receipt_facts(conn, r["id"])
        if facts and facts["include_hidden"]:
            return r["id"]
    return None


def _attempt_scope(since: float | None, task_id: str | None) -> tuple[str, list]:
    where, args = ["status != 'running'"], []
    if since is not None:
        where.append("started_at >= ?")
        args.append(since)
    if task_id is not None:
        where.append("task_id = ?")
        args.append(task_id)
    return " AND ".join(where), args


def attempt_listing(conn: sqlite3.Connection, *, since: float | None, task_id: str | None,
                    limit: int) -> list[sqlite3.Row]:
    """Read only the columns exposed in a scoped HTML report."""
    where, args = _attempt_scope(since, task_id)
    return conn.execute(
        f"SELECT task_id, seq, id, started_at, status FROM attempts WHERE {where} ORDER BY task_id, seq LIMIT ?",
        (*args, limit),
    ).fetchall()


def attempt_records(conn: sqlite3.Connection, *, since: float | None = None,
                    task_id: str | None = None) -> list[AttemptRecord]:
    """One record per finished attempt, ordered by task then attempt number. ``since`` is a Unix time:
    only attempts started at or after it. A running attempt has no record yet."""
    where, args = _attempt_scope(since, task_id)
    rows = conn.execute(f"SELECT * FROM attempts WHERE {where} ORDER BY task_id, seq", args).fetchall()
    out: list[AttemptRecord] = []
    by_task: dict[str, list] = {}
    for r in rows:
        by_task.setdefault(r["task_id"], []).append(r)
    for tid, attempts in by_task.items():
        events = _task_events(conn, tid)
        plans: dict[int, tuple[str, dict]] = {}
        verified: dict[int, dict] = {}
        diagnoses: list[dict] = []
        arm = next((e["detail"].get("arm", "hera") for e in events if e["kind"] == "routing"), "hera")
        judgement = next((e["detail"].get("verdict") for e in reversed(events) if e["kind"] == HUMAN_JUDGEMENT), None)
        cur_attempt = None                                     # the attempt a skipped diagnosis followed
        for e in events:
            d = e["detail"]
            if e["kind"] in _RETRY_EVENTS and "attempt" in d:
                plans[d["attempt"]] = (e["kind"], d)
            elif e["kind"] == "verified":
                verified[d["attempt"]] = d                     # the latest one wins (a re-verification)
            elif e["kind"] == "diagnosis":
                diagnoses.append({"at": e["at"], "attempt": d.get("attempt", cur_attempt),
                                  "skipped": bool(d.get("skipped"))})
            if isinstance(d.get("attempt"), int):
                cur_attempt = d["attempt"]
        diag_rows = [(r["at"], r["usd"]) for r in conn.execute(
            "SELECT at, usd FROM model_calls WHERE task_id=? AND purpose LIKE 'diagnose%' "
            "AND purpose NOT LIKE '%:transport_error:estimated' ORDER BY id", (tid,))]
        diag_for: dict[int, tuple[float, int]] = {}
        if all(d["at"] is not None for d in diagnoses) and all(at is not None for at, _ in diag_rows):
            # each call is billed just before its diagnosis event is written: give it to the first diagnosis
            # event at or after it, so a billed call that ended in a skip (a refusal, a cut-off reply) is
            # charged to its own step and not to the next good diagnosis
            i = 0
            for d in diagnoses:
                usd, n = 0.0, 0
                while i < len(diag_rows) and diag_rows[i][0] <= d["at"]:
                    usd, n, i = usd + diag_rows[i][1], n + 1, i + 1
                if not d["skipped"]:
                    n = max(n, 1)
                if n:
                    t_usd, t_n = diag_for.get(d["attempt"], (0.0, 0))
                    diag_for[d["attempt"]] = (t_usd + usd, t_n + n)
            if i < len(diag_rows):                             # billed, but the run stopped before the event
                t_usd, t_n = diag_for.get(cur_attempt, (0.0, 0))
                diag_for[cur_attempt] = (t_usd + sum(u for _, u in diag_rows[i:]), t_n + len(diag_rows) - i)
        else:                                                 # an old log with no times: pair by position
            for i, d in enumerate(x for x in diagnoses if not x["skipped"]):
                usd, n = diag_for.get(d["attempt"], (0.0, 0))
                diag_for[d["attempt"]] = (usd + (diag_rows[i][1] if i < len(diag_rows) else 0.0), n + 1)
        task_usd = conn.execute("SELECT COALESCE(SUM(usd),0) FROM model_calls WHERE task_id=?", (tid,)).fetchone()[0]
        recs: list[AttemptRecord] = []
        for a in attempts:
            n, usd = conn.execute("SELECT COUNT(*), COALESCE(SUM(usd),0) FROM turns WHERE attempt_id=?",
                                  (a["id"],)).fetchone()
            ev_kind, plan = plans.get(a["seq"], ("", {}))
            receipt_id = (verified.get(a["seq"]) or {}).get("receipt_id")
            if receipt_id is None and not events:
                receipt_id = _fallback_receipt(conn, tid, a["final_commit"])
            facts = _receipt_facts(conn, receipt_id)
            if receipt_id and facts is None:                   # the receipt row is gone: keep what the event says
                v = verified[a["seq"]]
                facts = {"verdict": v.get("verdict"), "attribution": v.get("attribution"),
                         "in_process_only": tuple(v.get("in_process_only", [])), "unsandboxed": None,
                         "out_of_scope": None}
            d_usd, d_n = diag_for.get(a["seq"], (0.0, 0))
            recs.append(AttemptRecord(
                task_id=tid, attempt_seq=a["seq"], attempt_id=a["id"], candidate=a["candidate"] or "",
                tier=a["tier"] or "", provider=a["provider"] or "", model_id=a["model_id"] or "",
                status=a["status"], turns=n, usd=usd, diagnosis_usd=d_usd, diagnosis_calls=d_n,
                task_usd=task_usd,
                plan="escalate" if ev_kind == "escalate" else plan.get("kind", ""),
                rung=plan.get("rung"), feedback_kind=plan.get("feedback_kind", ""),
                diagnosis_seq=plan.get("diagnosis_seq"),
                receipt_id=receipt_id if facts else None,
                verdict=facts["verdict"] if facts else None,
                attribution=facts["attribution"] if facts else None,
                in_process_only=facts["in_process_only"] if facts else (),
                unsandboxed=facts["unsandboxed"] if facts else None,
                declared_scope=tuple(json.loads(a["declared_scope_json"] or "[]")),
                # no declared scope: oracle.audit skipped the scope check, so nothing is known
                out_of_scope=facts["out_of_scope"] if facts and json.loads(a["declared_scope_json"] or "[]") else None,
                started_at=a["started_at"] or 0.0, ended_at=a["ended_at"] or 0.0, arm=arm,
                judgement=judgement))
        for i, r in enumerate(recs):
            later = any(o.passed for o in recs[i + 1:])
            out.append(replace(r, later_attempt_passed=later))
    return out


# ---- the numbers -------------------------------------------------------------------------------
def rate(num: int, den: int) -> dict:
    """A rate with its counts. ``small`` is true below SMALL_N observations."""
    return {"num": num, "den": den, "rate": (num / den) if den else None, "small": den < SMALL_N}


def _fmt_false_pass(label: str, fp: dict) -> str:
    return (f"{label}: {fmt_rate(fp['rate'])}; PASS tasks not yet judged: {fp['not_judged']} "
            f"(of {fp['pass_tasks']} PASS task(s))")


def fmt_rate(r: dict) -> str:
    if r["den"] == 0:
        text = "0/0"
    else:
        text = f"{r['num']}/{r['den']} ({100 * r['num'] / r['den']:.0f}%)"
    return text + (" (n<5)" if r["small"] else "")


def _count(items) -> dict:
    out: dict[str, int] = {}
    for x in items:
        out[x] = out.get(x, 0) + 1
    return dict(sorted(out.items()))


def _pass_rates(records, key) -> dict:
    groups: dict[str, list] = {}
    for r in records:
        groups.setdefault(key(r), []).append(r)
    return {k: rate(sum(1 for r in v if r.passed), len(v)) for k, v in sorted(groups.items())}


def _candidate_outcomes(records, select) -> tuple[int, int]:
    """(evaluated, passed) over the candidates of the records ``select`` picks: a candidate is
    evaluated once any of its attempts was verified, and passed if any of them passed."""
    selected: set[tuple[str, str]] = set()
    evaluated: set[tuple[str, str]] = set()
    passed: set[tuple[str, str]] = set()
    for r in records:
        key = (r.task_id, r.candidate)
        if select(r):
            selected.add(key)
        if r.verdict is not None:
            evaluated.add(key)
            if r.passed:
                passed.add(key)
    return len(selected & evaluated), len(selected & passed)


def check_health(conn: sqlite3.Connection, task_ids) -> dict:
    """Weak checks in the current check set of each task (``checks.health``): numbers for the report.
    ``summary`` itself stays a pure function of the attempt records."""
    from .agent.orchestrator import task_checkset_hash
    from .oracle.checkstore import health_counts
    total = weak = 0
    with_weak: list[str] = []
    for tid in task_ids:
        h = task_checkset_hash(conn, tid)
        counts = health_counts(conn, h) if h else {}
        total += sum(counts.values())
        weak += counts.get("weak", 0)
        if counts.get("weak", 0):
            with_weak.append(tid)
    return {"checks": total, "weak": weak, "tasks_with_weak": with_weak}


def _false_pass(records: list) -> dict:
    """The false-pass rate: of the tasks with a PASS that a person has judged, those judged wrong. A
    person's opinion, recorded by `hera task judge`; it changes nothing HERA decided. PASS tasks nobody
    has judged yet are counted apart and are not in the rate."""
    judged = {r.task_id: r.judgement for r in records if r.passed}
    wrong = sum(1 for j in judged.values() if j == "wrong")
    right = sum(1 for j in judged.values() if j == "correct")
    return {"pass_tasks": len(judged), "judged": wrong + right, "wrong": wrong, "not_judged": len(judged) - wrong - right,
            "rate": rate(wrong, wrong + right)}


def _arm_headline(records: list) -> dict:
    """The headline numbers of one pilot arm."""
    tasks = sorted({r.task_id for r in records})
    verified = [r for r in records if r.verdict is not None]
    attributed = [r for r in verified if r.attribution is not None]
    firsts = [r for r in records if r.attempt_seq == 1]
    total = sum({r.task_id: r.task_usd for r in records}.values())
    verified_tasks = {r.task_id for r in verified if r.passed and r.unsandboxed is False}
    return {
        "attempts": len(records), "tasks": len(tasks), "verified_attempts": len(verified),
        "tasks_passed": rate(len({r.task_id for r in records if r.passed}), len(tasks)),
        "false_pass": _false_pass(records),
        "first_attempt_pass_rate": rate(sum(1 for r in firsts if r.passed), len(firsts)),
        "unknown_attribution_rate": rate(sum(1 for r in attributed if r.attribution == "UNKNOWN"), len(attributed)),
        "dollars": {"total": total, "per_task": (total / len(tasks)) if tasks else None,
                    "verified_tasks": len(verified_tasks),
                    "per_verified_task": (total / len(verified_tasks)) if verified_tasks else None}}


def summary(records) -> dict:
    """Numbers over ``records``. Plain dicts, lists, numbers and strings only (JSON-ready)."""
    records = list(records)
    tasks = sorted({r.task_id for r in records})
    verified = [r for r in records if r.verdict is not None]
    passes = [r for r in verified if r.passed]
    firsts = [r for r in records if r.attempt_seq == 1]
    attributed = [r for r in verified if r.attribution is not None]

    task_usd = {r.task_id: r.task_usd for r in records}
    total = sum(task_usd.values())
    verified_tasks = sorted({r.task_id for r in passes if r.unsandboxed is False})

    retries = [r for r in records if r.plan == "retry" and r.feedback_kind != "continued"]
    r_ok = sum(1 for r in retries if r.passed)
    r_bad = sum(1 for r in retries if r.verdict is not None and not r.passed)
    diag_calls = sum(r.diagnosis_calls for r in records)
    d_eval, d_pass = _candidate_outcomes(records, lambda r: r.diagnosis_seq is not None
                                         and r.plan == "fresh")
    e_eval, e_pass = _candidate_outcomes(records, lambda r: r.plan == "escalate")
    not_passed = [r for r in verified if not r.passed]
    return {
        "attempts": len(records),
        "tasks": len(tasks),
        "verified_attempts": len(verified),
        "pass_rate_by_tier": _pass_rates(records, lambda r: r.tier),
        "pass_rate_by_model": _pass_rates(records, lambda r: r.model_id),
        "first_attempt_pass_rate": {
            "overall": rate(sum(1 for r in firsts if r.passed), len(firsts)),
            "by_tier": _pass_rates(firsts, lambda r: r.tier),
            "by_model": _pass_rates(firsts, lambda r: r.model_id)},
        "verdicts": {"counts": _count(r.verdict for r in verified),
                     "not_verified": _count(r.status for r in records if r.verdict is None)},
        "attribution": {
            "counts": _count(r.attribution for r in attributed),
            "attributed": len(attributed),
            "unknown": rate(sum(1 for r in attributed if r.attribution == "UNKNOWN"), len(attributed)),
            "not_attributed": {"PASS": len(passes),
                               "not verified": len(records) - len(verified)}},
        "dollars": {
            "total": total, "tasks": len(tasks),
            "per_task": (total / len(tasks)) if tasks else None,
            "verified_tasks": len(verified_tasks),
            "per_verified_task": (total / len(verified_tasks)) if verified_tasks else None},
        "passes_on_in_process_checks_only": rate(sum(1 for r in passes if r.in_process_only), len(passes)),
        "verdicts_without_sandbox": rate(sum(1 for r in verified if r.unsandboxed), len(verified)),
        "attempts_with_out_of_scope_changes": rate(
            sum(1 for r in verified if r.out_of_scope), sum(1 for r in verified if r.out_of_scope is not None)),
        "retries": {"succeeded": r_ok, "failed": r_bad, "not_verified": len(retries) - r_ok - r_bad,
                    "success_rate": rate(r_ok, r_ok + r_bad)},
        "diagnosis": {"calls": diag_calls, "usd": sum(r.diagnosis_usd for r in records),
                      "next_candidate_evaluated": d_eval, "next_candidate_passed": rate(d_pass, d_eval)},
        "escalations": {"attempts": sum(1 for r in records if r.plan == "escalate"),
                        "passed": rate(e_pass, e_eval)},
        "later_attempt_passed": rate(sum(1 for r in not_passed if r.later_attempt_passed), len(not_passed)),
        "false_pass": _false_pass(records),
        "by_arm": {arm: _arm_headline([r for r in records if r.arm == arm])
                   for arm in sorted({r.arm for r in records})},
    }


def _usd(x) -> str:
    return "n/a" if x is None else f"${x:.4f}"


def _rates_block(title: str, rates: dict) -> list[str]:
    return [f"{title}:"] + ([f"  {k or '(none)'}: {fmt_rate(r)}" for k, r in rates.items()] or ["  (no attempts)"])


def render_summary(s: dict) -> str:
    L: list[str] = []
    L.append(f"attempts: {s['attempts']} over {s['tasks']} task(s); {s['verified_attempts']} reached a verdict")
    L.append("rates are shown as passed/total (percent); (n<5) marks fewer than 5 observations")
    L.append("")
    L += _rates_block("pass rate per tier (all finished attempts)", s["pass_rate_by_tier"])
    L += _rates_block("pass rate per model", s["pass_rate_by_model"])
    fa = s["first_attempt_pass_rate"]
    L.append(f"first-attempt pass rate: {fmt_rate(fa['overall'])}")
    L += [f"  tier {k or '(none)'}: {fmt_rate(r)}" for k, r in fa["by_tier"].items()]
    L += [f"  model {k or '(none)'}: {fmt_rate(r)}" for k, r in fa["by_model"].items()]
    L.append("")
    v = s["verdicts"]
    L.append("verdicts: " + (", ".join(f"{k} {n}" for k, n in v["counts"].items()) or "none"))
    if v["not_verified"]:
        L.append("attempts that ended without a verification: "
                 + ", ".join(f"{k} {n}" for k, n in v["not_verified"].items()))
    a = s["attribution"]
    L.append("attribution (verdicts other than PASS): "
             + (", ".join(f"{k} {n}" for k, n in a["counts"].items()) or "none"))
    L.append(f"UNKNOWN attribution rate: {fmt_rate(a['unknown'])}")
    na = a["not_attributed"]
    L.append(f"not attributed: {na['PASS']} PASS, {na['not verified']} not verified")
    L.append("")
    d = s["dollars"]
    L.append(f"dollars, all tasks: {_usd(d['total'])} over {d['tasks']} task(s)" + (" (n<5)" if d["tasks"] < SMALL_N else ""))
    L.append(f"dollars per task: {_usd(d['per_task'])}" + (" (n<5)" if d["tasks"] < SMALL_N else ""))
    L.append(f"dollars per verified task: {_usd(d['per_verified_task'])} over {d['verified_tasks']} verified task(s)"
             + (" (n<5)" if d["verified_tasks"] < SMALL_N else "")
             + "  [verified = PASS reached with a sandbox; the dollars of every task are counted]")
    L.append("")
    L.append(f"passes resting only on in-process checks: {fmt_rate(s['passes_on_in_process_checks_only'])}")
    L.append(f"verdicts reached without a sandbox: {fmt_rate(s['verdicts_without_sandbox'])}")
    L.append(f"verified attempts with changes outside the declared scope: "
             f"{fmt_rate(s['attempts_with_out_of_scope_changes'])}")
    L.append("")
    rt = s["retries"]
    L.append(f"retries that succeeded: {fmt_rate(rt['success_rate'])}; failed {rt['failed']}; "
             f"not verified {rt['not_verified']}")
    dg = s["diagnosis"]
    L.append(f"diagnosis calls: {dg['calls']} ({_usd(dg['usd'])}); next candidate passed: "
             f"{fmt_rate(dg['next_candidate_passed'])}")
    es = s["escalations"]
    L.append(f"escalations: {es['attempts']}; escalated candidate passed: {fmt_rate(es['passed'])}")
    L.append(f"attempts that did not pass but a later attempt of the task did: {fmt_rate(s['later_attempt_passed'])}")
    fp = s["false_pass"]
    L.append(_fmt_false_pass("false-pass rate (PASS tasks a person judged wrong)", fp))
    L.append("")
    L.append("by pilot arm (bare = one attempt, no retry, diagnosis or escalation; hera = the whole ladder):")
    for arm, h in s["by_arm"].items():
        d = h["dollars"]
        L.append(f"  arm {arm}: {h['attempts']} attempt(s) over {h['tasks']} task(s)")
        L.append(f"    tasks passed: {fmt_rate(h['tasks_passed'])}")
        L.append("    " + _fmt_false_pass("false-pass rate", h["false_pass"]))
        L.append(f"    first-attempt pass rate: {fmt_rate(h['first_attempt_pass_rate'])}")
        L.append(f"    UNKNOWN attribution rate: {fmt_rate(h['unknown_attribution_rate'])}")
        L.append(f"    dollars per verified task: {_usd(d['per_verified_task'])} over {d['verified_tasks']} "
                 f"verified task(s)" + (" (n<5)" if d["verified_tasks"] < SMALL_N else ""))
    if not s["by_arm"]:
        L.append("  (no attempts)")
    return "\n".join(L)


def json_bytes(conn: sqlite3.Connection, *, since: float | None = None,
               task_id: str | None = None) -> bytes:
    """Exactly the bytes ``hera report --json`` prints (the document plus the newline of ``print``)."""
    recs = attempt_records(conn, since=since, task_id=task_id)
    health = check_health(conn, sorted({r.task_id for r in recs}))
    doc = {"summary": summary(recs), "check_health": health, "attempts": [r.to_dict() for r in recs]}
    return (json.dumps(doc, indent=2, sort_keys=True) + "\n").encode("utf-8")


def snapshot(conn: sqlite3.Connection, store, *, since: float | None = None,
             task_id: str | None = None) -> str:
    """Store the ``hera report --json`` output as an artifact of kind ``evaluation`` and return its
    identifier (the SHA-256 of the printed bytes). Label ``sensitive``: it carries task ids and
    model names and the spec gives no class for it. Pinned as ``report`` by ``rule:report``."""
    from .artifacts import index
    h = store.put(json_bytes(conn, since=since, task_id=task_id))
    index.record(conn, store, h, kind="evaluation", label="sensitive", origin="local:report")
    if not any(p[0] == "report" for p in index.pins(conn, h)):
        index.pin(conn, h, "report", actor="rule:report")
    return h
