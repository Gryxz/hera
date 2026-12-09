"""The task orchestrator: runs attempts, verifies each submitted candidate with the oracle and decides
what to do next with the recovery ladder (``policy.py``), until the task passes or a stopping
condition is reached.

Resume. Every step is a row in ``task_events``. ``run_task`` rebuilds everything from that log: the
ladder state by replaying the logged outcomes through ``policy.decide`` (a pure function), the open
attempt through ``loop.run_attempt`` (which resumes without repeating a paid call), the stored
receipt of a candidate that was already verified. A decision is never stored on its own: it is
recomputed from the outcomes, and only what it caused (a plan, a diagnosis, a stop) is logged. So a
crash at any point is followed by the same decision. The one window in which a paid call can be
repeated is the one in docs/AGENT.md (between a provider's answer and the row that stores it), for
the diagnosis call as for a turn.

Privacy first. Before any call, the destinations permitted for the repository are computed from its
label and the current grants (``privacy.gate.permitted_destinations``); a rung whose provider is not
permitted is not used. Nothing here imports a network library: every request goes through a provider
and the gateway.

Measured routing (W5.A2, W5.A2b). The routing table of a task is fixed by its first run and recorded
in its routing event; on continue the recorded table is re-validated (``decide.rules.
valid_recorded_table``) and an invalid one runs today's rules. A rollback (or a new promotion) of
``routing:stage-a`` therefore does not reach a task that already started: its ladder state is rebuilt
by replaying the logged outcomes under the rules it ran under, and replaying them under other rules
would recompute decisions other than the ones that caused its logged plans. It applies to tasks
started after it.
"""
from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import json
import math
import os
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Callable, Mapping

from .. import __version__ as HERA_VERSION
from .. import compat, decisions, sandbox
from ..artifacts import LocalArtifactStore
from ..config import RecoveryLimits
from ..decide import core as DC
from ..decide.rules import DECISION_TYPES, load_routing_table, recorded_table_problem, valid_recorded_table
from ..interfaces import Question
from ..ledger import BudgetExceeded, Ledger
from ..modelhost import sandbox_hook
from ..oracle import checkstore
from ..oracle.adapters import get_adapter
from ..oracle.disputes import has_open_dispute, open_dispute
from ..oracle.model import CheckSet
from ..oracle.summary import MAX_DECIDER_CHARS, MAX_NOTE_CHARS, _line
from ..oracle.verify import render_feedback, run_baseline, verify
from ..privacy.gate import permitted_destinations
from ..privacy.labels import content_hash, derive, label_builtin, label_bytes
from ..privacy.policy import Policy, record_repo_class
from ..store import db as _db
from ..providers.base import BaseProvider, Message, ProviderBlocked, ProviderError, estimate_usd
from ..report import HUMAN_JUDGEMENT
from ..trajectory import record_review
from ..types import COUNTED_HEALTH, CheckStatus, Label, RepoClass
from ..workspace import TaskRepo
from . import policy as P
from .loop import attempt_id_for, replay_messages, run_attempt
from .policy import (ALT, DEFAULT, LOCAL, STRONG, Action, Caps, LadderState, Outcome, Rules)
from .prompts import initial_messages
from .tools import OfferedPack, PackWiring, ToolBox
from ..toolpacks import runtime as TR           # after .tools: the runtime imports agent.tools
from ..toolpacks import store as TS

DIAGNOSIS_HEADING = "Diagnosis from a reviewer (advice, may be wrong)"
FEEDBACK_HEADING = "Verification feedback (derived from the repository; it may quote code)"
DISPUTE_REJECTED_MESSAGE = ("## Dispute rejected\nYour dispute was rejected: it must name a visible check of this "
                            "task and a requirement that check covers. Do not work around the check; keep "
                            "working on the task and call submit when you are done.")
DIAGNOSIS_SYSTEM = """You are a reviewer in a verified coding workflow. An implementer model worked on a repository and its result did not pass the checks. You get the requirements, the visible check files, the implementer's diff against the base commit and the verifier's feedback. You have no tools and cannot see the repository beyond that.

Say in plain words, in at most 300 words, why the attempt most likely failed and what a fresh attempt should do differently. Be concrete about the approach, not about edits. Do not write the full solution. Hidden checks exist that you cannot see: aim at the requirements, not at the visible examples only."""
DIAGNOSIS_SYSTEM_ID = "hera:system:diagnosis:v1"
DISPUTE_UPHELD_MESSAGE = ("## Dispute reviewed\nYour dispute was reviewed and the check stands. Do not work "
                          "around the check; keep working on the task and call submit when you are done.")
CONTINUED_MESSAGE = ("## Continued\nYour attempt was paused because a spending cap was reached and has since "
                     "been lifted. Carry on from where you stopped and call submit when you are done.")
REQUIREMENT_CHANGED_REASON = "requirement changed: start a new task"
CONTINUABLE = (P.BUDGET_CENSORED, P.AWAITING_DISPUTE, P.PROVIDER_ERROR)
_DIFF_MAX = 32 * 1024
SUMMARY_OVERRIDE = "not approved (override)"      # TaskSpec.summary when `--without-approved-summary` was used
ARM_HERA, ARM_BARE = "hera", "bare"
ARMS = (ARM_HERA, ARM_BARE)
JUDGEMENTS = ("correct", "wrong")
MAX_TOOLS = 8                                    # tool packs per task (docs/TOOLS.md section 5)
PRIVATE_PATHS_FINDING = "toolpack:readable_paths"


class TaskConfigError(ValueError):
    """The providers or the task cannot be used at all (a configuration problem, not a verdict)."""


class TaskBusy(TaskConfigError):
    """Another process is already running or continuing this task; nothing was logged or sent."""


class ContinueRefused(Exception):
    """``continue_task`` will not continue the task now. Nothing was logged and nothing was sent."""


@dataclass(frozen=True)
class TaskSpec:
    task_id: str
    repo: TaskRepo
    base_commit: str
    checkset: CheckSet
    objective: str
    repo_id: str
    allowed_protected: tuple = ()
    limits: RecoveryLimits = RecoveryLimits()
    rules: Rules = Rules()
    allow_unsandboxed: bool = False
    summary: str | None = None      # recorded in the routing event: the approved summary's hash, or a note (set by the CLI)
    arm: str | None = None          # pilot arm: "hera" (the whole ladder) or "bare" (one attempt); None = the arm recorded
                                    # on the task's first run, else "hera"
    tools: tuple | None = None      # tool pack hashes offered to the implementer (`hera run --tools`, resolved by the
                                    # CLI); None = the set recorded on the task's first run (`hera task continue`)


@dataclass(frozen=True)
class TaskOutcome:
    status: str
    attempts: int
    final_commit: str | None
    receipt_id: str | None
    verdict: str | None
    usd: float
    events: tuple = ()


# ---- one runner per task ------------------------------------------------------------------------------
@contextlib.contextmanager
def _task_lock(conn: sqlite3.Connection, task_id: str):
    """Refuse a second concurrent run of the same task (TaskBusy) instead of letting two processes
    interleave events and spend twice.

    An advisory lock (``flock``; ``msvcrt.locking`` on native Windows; see ``compat.py``) on a file next to
    the state database: the operating system drops it when the process dies, so a crashed run leaves
    nothing to clean up and resuming works at once. Nothing is
    locked for an in-memory database (one connection, one process) or where no lock module exists; the
    event append is atomic either way, so this is a guard against waste and confusion, not what keeps
    the log consistent. The file name is a hash of the task id (no path characters, and case-insensitive
    file systems cannot merge two task ids)."""
    db_file = next((r[2] for r in conn.execute("PRAGMA database_list") if r[1] == "main"), "")
    if not db_file or compat.lock_backend() is None:
        yield
        return
    lock_dir = Path(db_file).parent / "locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    try:
        lock = compat.try_lock_exclusive(lock_dir / (hashlib.sha256(task_id.encode("utf-8")).hexdigest()[:32] + ".lock"))
    except compat.LockBusy:
        raise TaskBusy("this task is already being run by another process") from None
    try:
        yield
    finally:
        lock.close()                                    # releases the lock


# ---- the event log ---------------------------------------------------------------------------------
def _append(conn: sqlite3.Connection, task_id: str, kind: str, detail: dict) -> dict:
    """Append one event with the next sequence number and return it, atomically.

    The next number is computed and the row inserted by one ``INSERT ... SELECT`` inside a write
    transaction (``BEGIN IMMEDIATE`` takes the write lock first, so a second writer waits for the
    busy timeout instead of reading the same MAX), and the number is read back from the row just
    inserted (``last_insert_rowid``), not from "the highest seq", which another writer could have
    moved. ``PRIMARY KEY(task_id, seq)`` is the backstop: a collision raises instead of interleaving.
    Inside a caller's open transaction (``file_dispute``) the caller's lock is used."""
    now = time.time()
    own = not conn.in_transaction
    if own:
        conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("INSERT INTO task_events(task_id, seq, at, kind, detail_json) "
                     "SELECT ?, COALESCE(MAX(seq), 0) + 1, ?, ?, ? FROM task_events WHERE task_id=?",
                     (task_id, now, kind, json.dumps(detail, sort_keys=True, ensure_ascii=False), task_id))
        seq = conn.execute("SELECT seq FROM task_events WHERE rowid = last_insert_rowid()").fetchone()["seq"]
        if own:
            conn.execute("COMMIT")
    except BaseException:
        if own and conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return {"seq": seq, "at": now, "kind": kind, "detail": detail}


class JudgementRefused(ValueError):
    """A person's judgement cannot be recorded (the message says why); nothing was logged."""


def judge_task(conn: sqlite3.Connection, task_id: str, verdict: str, by: str, note: str | None = None) -> dict:
    """Append a person's opinion on a task that finished as PASSED: was the change right? It is a record
    and nothing else. No code reads it to decide a verdict, an attribution, a ledger entry, a ladder
    step or a privacy matter; only ``hera report`` counts it (false-pass rate). It is for the command
    line (``hera task judge``): no model or automated path may call it. A later judgement of the same
    task supersedes the earlier one in the report; both stay in the log."""
    if verdict not in JUDGEMENTS:
        raise JudgementRefused(f"verdict: must be one of {', '.join(JUDGEMENTS)}")
    if not isinstance(by, str) or not by.startswith("human:") or not by[len("human:"):].strip():
        raise JudgementRefused("by: must be a person, written human:<name>")
    try:
        _line(by, "by", MAX_DECIDER_CHARS)
        if note is not None:
            _line(note, "note", MAX_NOTE_CHARS)
    except ValueError as e:
        raise JudgementRefused(str(e)) from None
    events = load_events(conn, task_id)
    if not events:
        raise JudgementRefused(f"no such task: {task_id}")
    state = [e for e in events if e["kind"] in ("stopped", "continued")]
    verified = [e for e in events if e["kind"] == "verified"]
    if not (state and state[-1]["kind"] == "stopped" and state[-1]["detail"].get("status") == P.PASSED
            and verified and verified[-1]["detail"].get("verdict") == "PASS"):
        raise JudgementRefused("the task has no final PASS: only a task that finished as PASSED can be judged")
    return _append(conn, task_id, HUMAN_JUDGEMENT, {
        "verdict": verdict, "by": by, "note": note, "receipt_id": verified[-1]["detail"].get("receipt_id"),
        "commit": verified[-1]["detail"].get("commit")})


def load_events(conn: sqlite3.Connection, task_id: str) -> list[dict]:
    return [{"seq": r["seq"], "at": r["at"], "kind": r["kind"],
             "detail": json.loads(r["detail_json"] or "{}")}
            for r in conn.execute("SELECT * FROM task_events WHERE task_id=? ORDER BY seq", (task_id,))]


@dataclass
class View:
    """The state of a task as the log describes it."""
    caps: Caps = field(default_factory=Caps)
    state: LadderState = field(default_factory=LadderState)
    pending: Action | None = None          # decided, not yet carried out
    plan: dict | None = None               # planned attempt that has not started
    open_attempt: dict | None = None       # started, not ended
    unverified: dict | None = None         # ended "submitted", not verified
    dispute: dict | None = None            # ended "disputed", not filed or rejected
    stopped: dict | None = None
    attempts: int = 0
    last_ended: dict | None = None
    last_verified: dict | None = None
    diagnosis_seq: int | None = None
    plans: dict = field(default_factory=dict)      # attempt number -> plan detail
    routing: dict | None = None
    stalled: dict | None = None            # the diagnosis step that ended in a stop: {"action", "skipped"}
    checkset_hash: str | None = None       # the check set a `continued` event switched the task to
    filed_dispute: dict | None = None      # the latest `dispute_filed` event
    continued: dict | None = None          # the latest `continued` event


# W5.A2c: a recorded routing table that is not one ``load_routing_table`` could have returned runs today's
# rules; a resume or continue that does so says why in this event. It is a notice: ``fold`` reads nothing from it.
ROUTING_TABLE_INVALID = "routing_table_invalid"
# The kinds ``fold`` reads as steps of the task, besides ``stopped`` and ``continued``. Only a step ends a stalled
# diagnosis. A notice (routing_table_invalid, summary_override, ...) does not, and neither does an event that
# another component files under the task, such as the lease events of ``hera verify --worker`` (docs/DHCA-v2.md
# section 4; TASKLOG-1).
_STEPS = frozenset({"routing", "attempt_started", "attempt_ended", "verified", "dispute_filed", "dispute_rejected",
                    "diagnosis", "retry", "fresh_candidate", "escalate"})


def fold(events, limits: RecoveryLimits, rules: Rules) -> View:
    v = View()
    for ev in events:
        k, d = ev["kind"], ev["detail"]
        if k in _STEPS:
            v.stalled = None
        if k == "routing":
            v.routing = d
            v.caps = Caps(**d["caps"])
            if d.get("blocked"):
                v.pending = Action("stop", status=P.BLOCKED_PRIVACY, why="no permitted destination")
            else:
                v.pending, v.state = P.start(v.caps, limits, rules)
        elif k == "attempt_started":
            v.open_attempt, v.plan = d, None
            v.attempts = max(v.attempts, d["attempt"])
        elif k == "attempt_ended":
            v.open_attempt, v.last_ended = None, d
            if d["status"] == "submitted":
                v.unverified = d
            elif d["status"] == "disputed":
                v.dispute = d
            else:
                v.pending, v.state = P.decide(v.state, Outcome(d["status"]), v.caps, limits, rules)
        elif k == "verified":
            v.unverified, v.last_verified = None, d
            v.pending, v.state = P.decide(v.state, Outcome(d["verdict"], tuple(d["failing"])), v.caps,
                                          limits, rules)
        elif k in ("dispute_filed", "dispute_rejected"):
            v.dispute = None
            if k == "dispute_filed":
                v.filed_dispute = d
            v.pending, v.state = P.decide(v.state, Outcome(k), v.caps, limits, rules)
        elif k == "diagnosis":
            if v.pending is not None and v.pending.kind == "diagnose":
                if d.get("skipped"):
                    act = v.pending
                    v.pending, v.state = P.after_diagnosis(v.state, act, d["skipped"])
                    if v.pending.kind == "stop":
                        v.stalled = {"action": act, "skipped": d["skipped"]}
                else:
                    v.pending, v.state = P.after_diagnosis(v.state, v.pending, "ok")
                    v.diagnosis_seq = ev["seq"]
        elif k in ("retry", "fresh_candidate", "escalate"):
            v.pending, v.plan = None, d
            v.plans[d["attempt"]] = d
        elif k == "stopped":
            v.stopped = d
        elif k == "continued":
            _fold_continued(v, d, limits, rules)
    return v


def _fold_continued(v: View, d: dict, limits: RecoveryLimits, rules: Rules) -> None:
    """A `continued` event ends the stop and says what the task does next. The log still holds the
    `stopped` event: events are never rewritten."""
    v.stopped, v.continued = None, d
    if d.get("checkset_hash"):
        v.checkset_hash = d["checkset_hash"]
    reason, stalled = d["reason"], v.stalled
    v.stalled = None
    if reason == "budget":
        if stalled and stalled["skipped"] == "budget_censored":        # the diagnosis call was refused
            v.pending = stalled["action"]
        else:                                                           # an attempt was cut off
            v.pending = Action("retry", rung=0, feedback=P.FEEDBACK_CONTINUED, why="continued after a cap stop")
    elif reason == "provider_error":
        if stalled and stalled["skipped"] == "provider_error":          # the diagnosis call failed twice
            v.pending = dataclasses.replace(stalled["action"].then, with_diagnosis=False)
        else:
            v.pending, v.state = P.next_after_provider_error(v.state, v.caps, limits, rules)
    elif reason == "dispute_upheld" and d.get("filed_by_attempt") is not None:
        v.pending = Action("retry", rung=2, feedback=P.FEEDBACK_DISPUTE_UPHELD, why="dispute upheld")
    elif reason in ("dispute_upheld", "dispute_check_amended"):
        # the candidate did not file this dispute (or the checks changed): verify it again, now that
        # no dispute is open and, for an amendment, against the new check set
        v.unverified, v.pending = v.last_ended, None
    elif reason == "dispute_requirement_amended":
        v.pending = Action("stop", status=P.NEEDS_HUMAN, why=REQUIREMENT_CHANGED_REASON)
    else:
        raise ValueError(f"unknown continuation reason {reason!r}")


# ---- provider roles and privacy routing -----------------------------------------------------------------
def task_checkset_hash(conn: sqlite3.Connection, task_id: str) -> str | None:
    """The check set a task currently runs against, from its log (a continuation after an amended
    check changes it), else from its receipts, else the task's only frozen check set."""
    events = load_events(conn, task_id)
    for kinds, key in ((("continued",), "checkset_hash"), (("routing",), "checkset_hash")):
        for ev in reversed(events):
            if ev["kind"] in kinds and ev["detail"].get(key):
                return ev["detail"][key]
    row = conn.execute("SELECT checkset_hash FROM receipts WHERE task_id=? ORDER BY created_at DESC LIMIT 1",
                       (task_id,)).fetchone()
    if row:
        return row["checkset_hash"]
    rows = conn.execute("SELECT hash FROM checksets WHERE task_id=?", (task_id,)).fetchall()
    return rows[0]["hash"] if len(rows) == 1 else None


def select_roles(providers: Mapping[str, BaseProvider]) -> dict[str, BaseProvider]:
    """Role -> provider. ``default`` is the provider named so, else the first (by name) of tier
    ``default``; ``default_alt`` only by that name; ``strong`` and ``local`` by name, else the first
    provider of that tier. A provider named ``strong`` takes the strong role only when its tier is
    ``strong``: the strong-tier share cap and prices go by tier, so a strong role at another tier
    would skip that cap."""
    names = sorted(providers)

    def pick(role: str, tier: str, exclude=()):
        if role in providers and (role != STRONG or providers[role].tier == tier):
            return providers[role]
        return next((providers[n] for n in names if providers[n].tier == tier and n not in exclude), None)
    roles = {DEFAULT: pick(DEFAULT, "default", exclude=(ALT,)), ALT: providers.get(ALT),
             STRONG: pick(STRONG, "strong"), LOCAL: pick(LOCAL, "local")}
    return {k: p for k, p in roles.items() if p is not None}


def _permitted(gw, policy: Policy, repo_id: str, now: float | None = None) -> set:
    label = Label(f"hera:repo:{repo_id}", policy.repo_class(repo_id), "", ())
    return set(permitted_destinations([label], gw.grants.all(), set(gw.destinations),
                                      time.time() if now is None else now))


def compute_routing(roles: Mapping[str, BaseProvider], policy: Policy, repo_id: str, *,
                    now: float | None = None) -> dict:
    """The routing decision (destination names only) for a repository, before any call."""
    if DEFAULT not in roles and LOCAL not in roles:
        raise TaskConfigError("no provider for the default tier")
    gw = next(iter(roles.values())).gateway
    repo_class = policy.repo_class(repo_id)
    permitted = _permitted(gw, policy, repo_id, now)

    def ok(p: BaseProvider) -> bool:
        return bool(gw.destinations[p.destination_name].local) or p.destination_name in permitted

    default = roles.get(DEFAULT)
    if default is not None and ok(default):
        impl = DEFAULT
    elif LOCAL in roles:
        impl = LOCAL
    else:
        impl = None
    alt = ALT in roles and impl == DEFAULT and ok(roles[ALT])
    strong = STRONG in roles and ok(roles[STRONG])
    skipped = [] if strong else ["diagnosis", "escalation"]
    caps = Caps(impl_key=impl or DEFAULT, alt=alt, strong=strong, local=LOCAL in roles)
    return {"repo_class": repo_class.value, "permitted": sorted(permitted),
            "providers": {k: p.destination_name for k, p in sorted(roles.items())},
            "impl": impl, "caps": dataclasses.asdict(caps), "skipped_rungs": skipped,
            "blocked": impl is None}


# ---- decision points (docs/DECISIONS.md sections 4 to 7; logged data, nothing reads it back) -------------------
# Every decision point passes the rules' filtered set (rule default first) through ``decide.resolve`` with the
# policy the ledger holds for its decision type, and logs the resolution. The rules always act here: the
# orchestrator reads no draw key, so ``load_policy`` turns a canary or promoted policy into ``rules`` with
# ``policy_unreadable`` (an acted-on choice needs a later unit that makes it replay-safe). A ``shadow`` policy's
# backend is called and its advice logged, never acted on. No decision point sits on privacy, a verdict, a
# promotion or a rollback (tests/test_decide_wiring.py lists the call sites).
_Q_VERSION = 1
_QUESTIONS = {t: Question(id=t, kind="choice", decision_type=t, version=_Q_VERSION) for t in DECISION_TYPES}
UNLOGGABLE_ADVICE = MappingProxyType({"unloggable": True})


def _row(decision_type: str, subject: str, task_id: str, context: dict, label, candidates: list, filtered_out: list,
         chosen: str) -> dict:
    """The arguments of ``decisions.record`` for a decision the rules took (propensity 1)."""
    context = {"hera_version": HERA_VERSION, "schema_version": _db.SCHEMA_VERSION,
               "question_version": _Q_VERSION, **context}
    return dict(decision_type=decision_type, subject=subject, task_id=task_id, question=_QUESTIONS[decision_type],
                policy_id=DC.rules_policy(_QUESTIONS[decision_type]).policy_id, mode="rules", served_by="rules",
                context=context, label=label, candidates=candidates, filtered_out=filtered_out, chosen=chosen,
                propensities={chosen: 1})


def _advice_entry(advice, cache_hit: bool = False):
    """A backend's ``Advice`` as the log holds it (``decide.advice_record``). Advice the log cannot hold (a
    float, NaN or infinity, a non-``Advice``) becomes ``{"unloggable": true}``, so the row is still written."""
    if advice is None:
        return None
    try:
        return DC.advice_record(advice, cache_hit=cache_hit)
    except Exception:
        return dict(UNLOGGABLE_ADVICE)


def _logged(res: DC.Resolution) -> dict:
    """The ``decisions.record`` fields a resolution sets (pure): policy id, mode, who served, the acted-on
    option, every propensity, the acting advice and each shadow consult (its advice and the option it would
    have chosen)."""
    shadow = [{"backend": c.backend, "choice": c.choice, "fallback_reason": c.fallback_reason,
               "cache_hit": bool(c.cache_hit), "advice": _advice_entry(c.advice, c.cache_hit)} for c in res.shadow]
    return dict(policy_id=res.policy_id, mode=res.mode, served_by=res.served_by, chosen=res.chosen,
                propensities=dict(res.propensities), advice=_advice_entry(res.advice, res.cache_hit),
                shadow=shadow, fallback_reason=res.fallback_reason)


# ---- the orchestrator -------------------------------------------------------------------------------------
def _check_tools(conn: sqlite3.Connection, tools) -> None:
    """A requested tool pack set: at most ``MAX_TOOLS`` hashes, none repeated, each an imported pack,
    no two with the same name. Approval is checked per attempt (``toolpacks.runtime.offer``)."""
    tools = tuple(tools)
    if len(tools) > MAX_TOOLS:
        raise TaskConfigError(f"at most {MAX_TOOLS} tool packs per task")
    if len(set(tools)) != len(tools):
        raise TaskConfigError("a tool pack is named twice")
    names = []
    for h in tools:
        try:
            names.append(TS.stored(conn, h).name)
        except ValueError:                              # PackNotFound, or not a hash at all
            raise TaskConfigError("unknown tool pack: import it with `hera tool import FILE`") from None
    if len(set(names)) != len(names):
        raise TaskConfigError("two tool packs of the task have the same name")


def _tools_sandbox_mechanism() -> str:
    """The sandbox mechanism as the tool-pack check sees it (used only by that check; tests patch it)."""
    return sandbox.detect_mechanism()


class _Run:
    decision_log = True                  # tests switch it off to compare a run with and without logging
    # Non-rules decision backends by name (``DecisionBackend``) and their token budget. None is registered and
    # the budget is 0, so a shadow policy's backend is not called (fallback ``error`` or ``budget``, logged in
    # its shadow entry); tests plant both.
    decide_backends: Mapping = MappingProxyType({})
    decide_budget = 0

    def __init__(self, conn, spec: TaskSpec, providers, policy: Policy, on_event, *, tool_store=None,
                 tool_env: Mapping[str, str] | None = None, provider_key_envs=(), tool_home=None) -> None:
        if spec.tools is not None:
            _check_tools(conn, spec.tools)
        if spec.tools and _tools_sandbox_mechanism() == "none":
            # with no sandbox the model's run_command could run `hera tool approve` against HERA_HOME
            raise TaskConfigError("tool packs need a sandbox (bwrap or sandbox-exec); none is available here, "
                                  "and --allow-unsandboxed does not lift this")
        if spec.base_commit != spec.repo.base_commit:
            raise TaskConfigError("base_commit is not the base commit of the task repository")
        if spec.checkset.task_id != spec.task_id or spec.repo.task_id != spec.task_id:
            raise TaskConfigError("the check set or repository belongs to a different task")
        if spec.arm is not None and spec.arm not in ARMS:
            raise TaskConfigError(f"unknown arm {spec.arm!r}: use one of {', '.join(ARMS)}")
        self.conn, self.spec, self.policy, self.on_event = conn, spec, policy, on_event
        self.arm = spec.arm or ARM_HERA
        self.providers = providers
        self.roles = select_roles(providers)
        if not self.roles:
            raise TaskConfigError("no provider for the default tier")
        first = next(iter(self.roles.values()))
        if any(p.ledger is not first.ledger or p.gateway is not first.gateway for p in self.roles.values()):
            # caps (including a continuation's per-task cap) and privacy decisions must be one set
            raise TaskConfigError("every provider of a task must share one ledger and one gateway")
        self.labels = first.gateway.labels
        self.ledger: Ledger = first.ledger
        self.adapter = get_adapter(spec.checkset.adapter)
        self._baseline = None
        self._visible: dict[str, bytes] | None = None
        self.gateway = first.gateway
        self.tool_store, self.tool_home = tool_store, tool_home
        self.tool_env = os.environ if tool_env is None else tool_env
        self.provider_key_envs = tuple(provider_key_envs)
        self.tools: list[dict] = []          # [{"name", "hash", "kind"}], fixed by the task's first run
        self.reads_private = False           # a pack of the task has readable_paths: local only (section 8)
        self._decide_cache = DC.AdviceCache()
        self._decide_store = None
        self.routing_table: dict | None = None     # the measured routing table in force (W5.A2), fixed by the first run
        self._invalid_table: str | None = None     # why the recorded table runs today's rules (W5.A2c)

    # -- small helpers
    def _emit(self, kind: str, detail: dict, *, rows=None) -> dict:
        """Append an event. ``rows(seq)`` (decision logging) returns the ``decisions.record`` arguments for the
        decisions this event carries; they are written in the event's transaction. A failure to build or write
        them never alters the task: the rows are dropped and a ``decision_not_recorded`` event (error class
        only) is appended just before this event, as ``review_not_recorded`` is for a teacher review."""
        if rows is None or not self.decision_log:
            ev = _append(self.conn, self.spec.task_id, kind, detail)
            self._notify(ev)
            return ev
        conn, tid = self.conn, self.spec.task_id
        own = not conn.in_transaction
        if own:
            conn.execute("BEGIN IMMEDIATE")
        events = []
        try:
            seq = conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM task_events WHERE task_id=?",
                               (tid,)).fetchone()[0]
            failure = None
            try:
                conn.execute("SAVEPOINT decision_rows")
                now = time.time()
                for row in rows(seq, now):
                    decisions.record(conn, now=now, **row)
                conn.execute("RELEASE decision_rows")
            except Exception as e:
                failure = e
                if conn.in_transaction:
                    conn.execute("ROLLBACK TO decision_rows")
                    conn.execute("RELEASE decision_rows")
                else:                                           # the database itself ended the transaction
                    conn.execute("BEGIN IMMEDIATE")
            if failure is not None:
                events.append(_append(conn, tid, "decision_not_recorded",
                                      {"kind": kind, "error": type(failure).__name__}))
            events.append(_append(conn, tid, kind, detail))
            if own:
                conn.execute("COMMIT")
        except BaseException:
            if own and conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        for ev in events:
            self._notify(ev)
        return events[-1]

    def _objects(self):
        if self._decide_store is None:
            self._decide_store = self.tool_store if self.tool_store is not None else LocalArtifactStore()
        return self._decide_store

    def _advised(self, row: dict, now: float, *, role: str | None = None) -> dict:
        """One decision point: ``row`` (from ``_row``, the rules' choice first in its candidates) through
        ``decide.resolve`` under the ledger's policy for its decision type. The returned row carries the
        resolution's policy id and mode. ``resolve`` raises for a context that is not JSON in every mode;
        that happens inside ``_emit``'s guard, so the row is dropped and the task goes on unchanged."""
        question = row["question"]
        if self._decide_store is None:
            self._decide_store = self.tool_store if self.tool_store is not None else LocalArtifactStore()
        policy = DC.load_policy(self.conn, self._decide_store, question, role=role)      # no draw key: never acts
        res = DC.resolve(question, row["context"], row["candidates"], row["chosen"], policy=policy, role=role,
                         backends=self.decide_backends, now=now, budget=self.decide_budget,
                         decision_id=decisions.decision_id(row["decision_type"], row["subject"]),
                         cache=self._decide_cache)
        if res.served_by != "rules" or res.chosen != row["chosen"]:
            raise RuntimeError("a decision point resolved to a choice the rules did not take")
        return {**row, **_logged(res)}

    def _route_rows(self, routing: dict):
        """``route.impl`` (one row) and ``pick.role`` (one per resolved role), logged with the routing event."""
        def build(seq: int, now: float) -> list[dict]:
            tid = self.spec.task_id
            repo_class = self.policy.repo_class(self.spec.repo_id)
            out = []
            impl = routing["impl"]
            if impl is not None:                                # blocked: nothing was chosen
                dest = routing["providers"]
                permitted = set(routing["permitted"])
                ok, gone = [], []
                for key in (DEFAULT, LOCAL):
                    if key not in dest:
                        gone.append({"option": key, "reason": "no_provider"})
                    elif self.reads_private and key != LOCAL:
                        gone.append({"option": key, "reason": "reads_private"})
                    elif not (self.gateway.destinations[dest[key]].local or dest[key] in permitted):
                        gone.append({"option": key, "reason": "not_permitted"})
                    else:
                        ok.append(key)
                cands = [impl] + [k for k in ok if k != impl]
                gone = [g for g in gone if g["option"] not in cands]
                ctx = {"repo_class": repo_class.value, "arm": routing["arm"], "reads_private": self.reads_private,
                       "providers": {k: dest[k] for k in sorted(dest)}, "permitted_count": len(permitted)}
                out.append(self._advised(_row("route.impl", f"task:{tid}", tid, ctx, repo_class, cands, gone, impl),
                                         now))
            for role in sorted(self.roles):
                chosen = self.roles[role].name
                tier = self.roles[role].tier
                names = {chosen: tier}
                gone = []
                if role != ALT:
                    for key in sorted(self.providers):
                        p = self.providers[key]
                        if p.tier != tier:
                            continue
                        if role == DEFAULT and key == ALT:
                            gone.append({"option": p.name, "reason": "default_alt_excluded"})
                        else:
                            names.setdefault(p.name, p.tier)
                gone = [g for g in gone if g["option"] not in names]
                cands = [chosen] + sorted(n for n in names if n != chosen)
                out.append(self._advised(_row("pick.role", f"task:{tid}:role:{role}", tid,
                                              {"role": role, "tier": tier, "repo_class": repo_class.value,
                                               "providers": {n: names[n] for n in sorted(names)}}, repo_class,
                                              cands, gone, chosen), now, role=role))
            return out
        return build

    def _step_rows(self, v: View):
        """``ladder.step``: the step the rules derived (``fold``), logged with the event that carries it out."""
        def build(seq: int, now: float) -> list[dict]:
            tid, act = self.spec.task_id, v.pending
            chosen = "escalate" if act.kind == "fresh" and act.role == "strong" else \
                "stop" if act.kind == "stop" else act.kind
            options = ("retry", "fresh", "escalate", "diagnose", "stop")
            gone = [{"option": o, "reason": "stop_is_the_only_option" if chosen == "stop" else "not_derived"}
                    for o in options if o != chosen]
            lv = v.last_verified or {}
            ctx = {"step": chosen, "rung": act.rung, "role": act.role, "provider_key": act.provider_key,
                   "feedback_kind": act.feedback, "with_diagnosis": act.with_diagnosis,
                   "attempts": v.attempts, "candidate": v.state.candidate, "retries_used": v.state.retries_used,
                   "retries_cap": v.state.retries_cap, "diagnosed": v.state.diagnosed,
                   "provider_errors": v.state.provider_errors, "last_verdict": lv.get("verdict"),
                   "failing_count": len(lv.get("failing") or ()), "caps": dataclasses.asdict(v.caps),
                   "skipped_rungs": list((v.routing or {}).get("skipped_rungs", ())), "arm": self.arm,
                   "limits": dataclasses.asdict(self.spec.limits)}
            if chosen == "stop":
                ctx["status"] = act.status
            return [self._advised(_row("ladder.step", f"task:{tid}:event:{seq}", tid, ctx,
                                       self.policy.repo_class(self.spec.repo_id), [chosen], gone, chosen), now)]
        return build

    def _notify(self, ev: dict) -> None:
        if self.on_event is not None:
            self.on_event(ev)

    def _set_status(self, status: str) -> None:
        self.conn.execute("UPDATE tasks SET status=?, updated_at=? WHERE id=?",
                          (status, time.time(), self.spec.task_id))

    def _baseline_run(self):
        if self._baseline is None:
            self._baseline = run_baseline(self.spec.repo, self.adapter,
                                          allow_unsandboxed=self.spec.allow_unsandboxed)
        return self._baseline

    def _visible_files(self) -> dict[str, bytes]:
        if self._visible is None:
            cs = self.spec.checkset
            root = checkstore.visible_dir(cs)
            self._visible = {rel: (root / rel).read_bytes()
                             for rel in sorted({c.relpath for c in cs.checks if c.visibility == "visible"})}
        return self._visible

    def _verify_visible(self, commit: str) -> str:
        s = self.spec
        out = verify(self.conn, s.repo, s.checkset, commit, adapter=self.adapter, include_hidden=False,
                     allow_unsandboxed=s.allow_unsandboxed, allowed_protected=s.allowed_protected,
                     baseline=self._baseline_run())
        return render_feedback(out)

    def _toolbox(self, cand: int, attempt: int | None = None) -> ToolBox:
        """The candidate's toolbox; for ``attempt``, with the packs recorded as offered to it."""
        s = self.spec
        wt = s.repo.candidate(f"{s.task_id}-c{cand}")
        offered = self._offered(attempt) if attempt is not None else ()
        wiring = (PackWiring(self.conn, offered, gateway=self.gateway, store=self.tool_store, home=self.tool_home)
                  if offered else None)
        return ToolBox(wt, repo_id=s.repo_id, label_store=self.labels, policy=self.policy,
                       allow_unsandboxed=s.allow_unsandboxed,
                       visible_checks_dir=checkstore.visible_dir(s.checkset),
                       verify_visible=self._verify_visible,
                       check_adapter=s.checkset.adapter, packs=wiring, reads_private=self.reads_private)

    # -- tool packs (docs/TOOLS.md sections 5, 8 and 10)
    def _settle_tools(self, events: list) -> None:
        """The task's tool packs are fixed by its first run, like its check set: reuse the recorded set
        (``spec.tools`` None) and refuse a different one asked for now."""
        first = next((e["detail"] for e in events if e["kind"] == "routing"), None)
        if first is not None:
            recorded = list(first.get("tools", []))
            if self.spec.tools is not None and set(self.spec.tools) != {t["hash"] for t in recorded}:
                raise TaskConfigError("this task ran with a different set of tool packs (--tools); run it with "
                                      "the same set, or start a new task id")
            self.tools, self.reads_private = recorded, bool(first.get("local_only"))
            return
        self.tools = []
        for h in tuple(self.spec.tools or ()):
            row = TS.stored(self.conn, h)
            self.tools.append({"name": row.name, "hash": row.hash, "kind": row.kind})
        self.reads_private = TR.task_reads_private_paths([self._load(t) for t in self.tools]) or any(
            t["kind"] == "command" and self._load(t) is None for t in self.tools)   # unreadable: assume it reads

    def _load(self, t: dict):
        try:
            return TS.get_pack(self.conn, t["hash"], store=self.tool_store)
        except (TS.PackCorrupt, ValueError):
            return None

    def _offers(self, provider: BaseProvider) -> list[tuple[dict, TR.Offer]]:
        """What an attempt on ``provider`` is offered: one answer per pack of the task (section 10).
        An http pack's destination is registered only once everything else allows it."""
        local = bool(self.gateway.destinations[provider.destination_name].local)
        repo_class = self.policy.repo_class(self.spec.repo_id)
        out = []
        for t in self.tools:
            pack = self._load(t)
            facts = dict(pack=pack, decision=TS.latest_decision(self.conn, t["hash"]), local=local,
                         repo_class=repo_class, check_adapter=self.spec.checkset.adapter,
                         task_reads_private_paths=self.reads_private,
                         paths_ok=pack is None or TR.readable_paths_ok(pack, home=self.tool_home))
            o = TR.offer(**facts)
            if o.offered and pack.http is not None:
                problem = TR.register(self.gateway, pack, self.tool_env, self.provider_key_envs)
                if problem is not None:
                    o = TR.offer(**facts, key_problem=problem)
            out.append((t, o))
        return out

    def _record_offers(self, attempt: int, offers) -> None:
        """One ``attempt_tools`` row per pack; an equal row already there is kept, a different one raises."""
        aid = attempt_id_for(self.spec.task_id, attempt)
        for t, o in offers:
            want = (t["name"], int(o.offered), o.reason, o.decision_id)
            row = self.conn.execute("SELECT tool_name, offered, reason, decision_id FROM attempt_tools "
                                    "WHERE attempt_id=? AND pack_hash=?", (aid, t["hash"])).fetchone()
            if row is not None:
                if tuple(row) != want:
                    raise TaskConfigError(f"tool pack {t['name']} was recorded with a different offer for this attempt")
                continue
            self.conn.execute("INSERT INTO attempt_tools(attempt_id, pack_hash, tool_name, offered, reason, "
                              "decision_id, recorded_at) VALUES (?,?,?,?,?,?,?)",
                              (aid, t["hash"], *want, time.time()))

    def _offered(self, attempt: int) -> tuple[OfferedPack, ...]:
        """The packs recorded as offered to ``attempt``, in the task's order; an http pack's destination
        is registered again (a resume in a new process), and a key problem now makes its calls fail."""
        if not self.tools:
            return ()
        aid = attempt_id_for(self.spec.task_id, attempt)
        offered = {r["pack_hash"] for r in self.conn.execute(
            "SELECT pack_hash FROM attempt_tools WHERE attempt_id=? AND offered=1", (aid,))}
        out = []
        for t in self.tools:
            if t["hash"] not in offered:
                continue
            pack = self._load(t)
            if pack is None:
                raise TaskConfigError(f"tool pack {t['name']} offered to attempt {attempt} no longer loads")
            if pack.http is not None and TR.destination_name(pack) not in self.gateway.destinations:
                TR.register(self.gateway, pack, self.tool_env, self.provider_key_envs)
            out.append(OfferedPack(t["hash"], pack))
        return tuple(out)

    def _label_candidate(self, aid: str, data: bytes) -> None:
        """Text derived from a candidate (its diff, the verifier's feedback). On a task with a
        ``readable_paths`` pack it is ``sensitive``: the candidate may hold what the pack read."""
        if self.reads_private:
            self.labels.put(Label(aid, RepoClass.SENSITIVE, content_hash(data), (), (PRIVATE_PATHS_FINDING,)))
        else:
            label_bytes(self.labels, self.policy, artefact_id=aid, repo_id=self.spec.repo_id, data=data)

    # -- conversations
    def _initial(self, diagnosis: str | None, tool_packs: bool = False) -> list[Message]:
        s = self.spec
        extra = [(DIAGNOSIS_HEADING, diagnosis)] if diagnosis else []
        return initial_messages(task_objective=s.objective, requirements=s.checkset.requirements,
                                visible_check_files=self._visible_files(),
                                repo_file_list=s.repo.list_files(s.base_commit),
                                label_store=self.labels, policy=self.policy, repo_id=s.repo_id,
                                check_adapter=s.checkset.adapter,
                                extra_sections=extra, tool_packs=tool_packs)

    def _feedback_message(self, plan: dict) -> Message | None:
        kind = plan["feedback_kind"]
        if kind in (P.FEEDBACK_DISPUTE_REJECTED, P.FEEDBACK_DISPUTE_UPHELD, P.FEEDBACK_CONTINUED):
            if kind == P.FEEDBACK_CONTINUED and not self.conn.execute(
                    "SELECT 1 FROM turns WHERE attempt_id=? LIMIT 1",
                    (attempt_id_for(self.spec.task_id, plan["parent"]),)).fetchone():
                return None             # the cut-off attempt never got an answer: its request is simply asked
            data, aid = {P.FEEDBACK_DISPUTE_REJECTED: (DISPUTE_REJECTED_MESSAGE, "hera:feedback:dispute-rejected:v1"),
                         P.FEEDBACK_DISPUTE_UPHELD: (DISPUTE_UPHELD_MESSAGE, "hera:feedback:dispute-upheld:v1"),
                         P.FEEDBACK_CONTINUED: (CONTINUED_MESSAGE, "hera:feedback:continued:v1")}[kind]
            data = data.encode("utf-8")
            label_builtin(self.labels, artefact_id=aid, data=data)
        else:
            text = f"## {FEEDBACK_HEADING}\n{plan['feedback']}\n\nFix the problems and call submit again."
            data = text.encode("utf-8")
            aid = "hera:feedback:" + hashlib.sha256(data).hexdigest()[:16]
            self._label_candidate(aid, data)
        return Message("user", aid, data)

    def _start_messages(self, plans: dict, events: list, n: int) -> list[Message]:
        plan = plans[n]
        if plan["kind"] == "retry":
            msg = self._feedback_message(plan)
            return self._history(plans, events, plan["parent"]) + ([msg] if msg is not None else [])
        diagnosis = None
        if plan.get("diagnosis_seq") is not None:
            diagnosis = next(e["detail"]["text"] for e in events if e["seq"] == plan["diagnosis_seq"])
        return self._initial(diagnosis, tool_packs=bool(self._offered(n)))

    def _history(self, plans: dict, events: list, n: int) -> list[Message]:
        cand = plans[n]["candidate"]
        return replay_messages(self.conn, attempt_id_for(self.spec.task_id, n), self._toolbox(cand, n),
                               self._start_messages(plans, events, n))

    def _settle_arm(self, events: list) -> None:
        """The arm is fixed by the task's first run: reuse the recorded one (a routing event without
        the field is a ``hera`` task) and refuse a different one asked for now. The ``bare`` arm is the
        same loop with the recovery limits at one attempt: no retry (``max_retries`` 0), one candidate
        (``max_candidates_per_tier`` 1) and, in ``route``, no diagnosis, second-opinion, escalation or
        local-fallback rung in the caps."""
        first = next((e["detail"] for e in events if e["kind"] == "routing"), None)
        recorded = None if first is None else first.get("arm", ARM_HERA)
        if recorded is not None and self.spec.arm not in (None, recorded):
            raise TaskConfigError(f"this task ran in the `{recorded}` arm; it cannot continue in "
                                  f"`{self.spec.arm}`: start a new task id")
        self.arm = recorded or self.spec.arm or ARM_HERA
        if self.arm == ARM_BARE:
            self.spec = dataclasses.replace(self.spec, limits=dataclasses.replace(
                self.spec.limits, max_retries=0, max_candidates_per_tier=1))

    def _settle_rules(self, events: list) -> None:
        """The measured routing table (W5.A2) is fixed by the task's first run, like its arm, so a replay
        always folds under the rules it ran under: reuse the one the routing event recorded (none
        recorded: today's ``spec.rules``); on a first run of the ``hera`` arm, the table of the incumbent
        of ``routing:stage-a`` (``decide.rules.load_routing_table``; no incumbent: today's rules)."""
        first = next((e["detail"] for e in events if e["kind"] == "routing"), None)
        if first is not None:
            table = first.get("routing_table")
        elif self.arm == ARM_HERA:
            table = load_routing_table(self.conn, self._objects)
        else:
            table = None
        self.routing_table = table
        # W5.A2b: the table is re-parsed and re-validated every time, the recorded one on continue too;
        # a record this code could not have produced runs today's rules (``spec.rules``). W5.A2c: and
        # says so (``_note_invalid_table``) instead of running silently on today's rules.
        self._invalid_table = (recorded_table_problem(table)
                               if first is not None and "routing_table" in first else None)
        measured = valid_recorded_table(table) if table is not None else None
        if measured:
            self.spec = dataclasses.replace(self.spec, rules=P.rules_from_table(measured, self.spec.rules))

    def _note_invalid_table(self, via: str) -> None:
        """Append ``routing_table_invalid`` (a fixed reason text, never the record) when the recorded table
        was refused by ``_settle_rules``. Only where the task goes on: a refused continue logs nothing."""
        if self._invalid_table is not None:
            self._emit(ROUTING_TABLE_INVALID, {"reason": self._invalid_table, "via": via})

    # -- steps
    def route(self) -> dict:
        routing = compute_routing(self.roles, self.policy, self.spec.repo_id)
        if self.arm == ARM_BARE:
            routing["caps"].update(alt=False, strong=False, local=False)
            routing["skipped_rungs"] = ["retry", "diagnosis", "escalation"]
        routing["arm"] = self.arm
        routing["recovery"] = dataclasses.asdict(self.spec.limits)
        if self.routing_table is not None:
            routing["routing_table"] = self.routing_table
        routing["checkset_hash"] = self.spec.checkset.hash
        if self.spec.summary is not None:
            routing["summary"] = self.spec.summary
        if self.tools:
            routing["tools"] = [dict(t) for t in self.tools]
        if self.reads_private:          # docs/TOOLS.md section 8: every attempt local, no diagnosis or escalation
            routing["local_only"] = True
            routing["impl"] = LOCAL if LOCAL in self.roles else None
            routing["blocked"] = routing["impl"] is None
            routing["caps"].update(impl_key=LOCAL, alt=False, strong=False)
            routing["skipped_rungs"] = sorted({*routing["skipped_rungs"], "diagnosis", "escalation"})
        self._emit("routing", routing, rows=self._route_rows(routing))
        return routing

    def enact(self, v: View, events: list) -> None:
        act = v.pending
        if act.kind == "stop":
            self._emit("stopped", {"status": act.status, "reason": act.why}, rows=self._step_rows(v))
            self._set_status(act.status)
        elif act.kind == "diagnose":
            self._diagnose(v, events)
        else:
            n = v.attempts + 1
            if act.kind == "retry":
                kind, parent = "retry", v.attempts
                fb = (v.last_verified or {}).get("feedback", "") \
                    if act.feedback not in (P.FEEDBACK_DISPUTE_REJECTED, P.FEEDBACK_DISPUTE_UPHELD,
                                            P.FEEDBACK_CONTINUED) else ""
                plan = {"attempt": n, "candidate": v.state.candidate, "kind": "retry", "parent": parent,
                        "rung": act.rung or v.plans[parent]["rung"], "provider_key": v.state.provider_key,
                        "why": act.why,
                        "feedback_kind": act.feedback, "feedback": fb, "diagnosis_seq": None}
            else:
                kind = "escalate" if act.role == "strong" else "fresh_candidate"
                plan = {"attempt": n, "candidate": v.state.candidate, "kind": "fresh", "parent": None,
                        "rung": act.rung, "provider_key": act.provider_key, "why": act.why,
                        "feedback_kind": "", "feedback": "",
                        "diagnosis_seq": v.diagnosis_seq if act.with_diagnosis else None}
            self._emit(kind, plan, rows=self._step_rows(v))

    def start_attempt(self, v: View) -> None:
        plan = v.plan
        wt_box = self._toolbox(plan["candidate"])          # creates or re-opens the worktree
        provider = self.roles[plan["provider_key"]]
        detail = {"attempt": plan["attempt"], "candidate": plan["candidate"],
                  "worktree": wt_box.worktree.name, "provider_key": plan["provider_key"],
                  "destination": provider.destination_name, "tier": provider.tier, "kind": plan["kind"],
                  "repo_class": self.policy.repo_class(self.spec.repo_id).value}
        if not self.tools:
            self._emit("attempt_started", detail)
            return
        offers = self._offers(provider)
        detail["tools_offered"] = [t["name"] for t, o in offers if o.offered]
        self.conn.execute("BEGIN IMMEDIATE")                # the offer rows and the event, or neither
        try:
            self._record_offers(plan["attempt"], offers)
            ev = _append(self.conn, self.spec.task_id, "attempt_started", detail)
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        self._notify(ev)

    def run_one_attempt(self, v: View, events: list) -> None:
        d = v.open_attempt
        n = d["attempt"]
        plan = v.plans[n]
        provider = self.roles[plan["provider_key"]]
        toolbox = self._toolbox(plan["candidate"], n)
        lim = self.spec.limits
        purpose = ("implement:retry" if plan["kind"] == "retry"
                   else "implement:escalate" if plan["rung"] == 4 else "implement")
        res = run_attempt(self.conn, task_id=self.spec.task_id, attempt_seq=n, provider=provider,
                          toolbox=toolbox, messages=self._start_messages(v.plans, events, n),
                          max_turns=lim.max_turns, max_tokens=lim.max_tokens, purpose=purpose)
        self._emit("attempt_ended", {"attempt": n, "status": res.status, "final_commit": res.final_commit,
                                     "turns": res.turns, "usd": res.usd, "reason": res.reason,
                                     "summary": res.summary, "declared_scope": list(res.declared_scope),
                                     "twin_pattern": res.twin_pattern, "dispute": res.dispute})

    def verify_attempt(self, v: View) -> None:
        d = v.unverified
        s = self.spec
        scope = tuple(d["declared_scope"]) or None
        out = verify(self.conn, s.repo, s.checkset, d["final_commit"], adapter=self.adapter,
                     include_hidden=True, allow_unsandboxed=s.allow_unsandboxed, declared_scope=scope,
                     allowed_protected=s.allowed_protected, twin_pattern=d["twin_pattern"] or None,
                     baseline=self._baseline_run())
        verdict = out.verdict.value
        if verdict == "OVERFIT":            # requirement-level feedback only
            out_fb = dataclasses.replace(out, feedback=tuple(f for f in out.feedback if "check_id" not in f))
            feedback = render_feedback(out_fb)
        else:
            feedback = render_feedback(out)
        failing = sorted(r.check_id for r in out.receipt.results
                         if r.status is not CheckStatus.PASS and r.health in COUNTED_HEALTH)
        failing += sorted("regression:" + t for t in out.receipt.regressions)
        self._emit("verified", {
            "attempt": d["attempt"], "commit": d["final_commit"], "receipt_id": out.receipt_id,
            "verdict": verdict, "failing": failing, "reasons": list(out.reasons), "feedback": feedback,
            "attribution": out.attribution.label.value if out.attribution else None,
            "in_process_only": list(out.in_process_only), "notes": list(out.notes),
            "mechanism": out.mechanism})

    def file_dispute(self, v: View) -> None:
        d = v.dispute
        att = d["dispute"] or {}
        s = self.spec
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            try:
                dispute_id = open_dispute(self.conn, task_id=s.task_id, checkset_hash=s.checkset.hash,
                                          check_id=att.get("check_id", ""),
                                          requirement_id=att.get("requirement_id", ""),
                                          argument=att.get("argument", ""))
                ev = _append(self.conn, s.task_id, "dispute_filed",
                             {"attempt": d["attempt"], "dispute_id": dispute_id,
                              "check_id": att.get("check_id"), "requirement_id": att.get("requirement_id")})
            except ValueError:               # unknown or hidden check id: one fixed answer for both
                ev = _append(self.conn, s.task_id, "dispute_rejected", {"attempt": d["attempt"]})
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        self._notify(ev)

    def _diagnose(self, v: View, events: list) -> None:
        s = self.spec
        strong = self.roles[STRONG]
        last = v.last_ended
        parts = ["## Requirements"]
        parts += [f"{r.id}: {r.text}" for r in s.checkset.requirements]
        parts += ["", "## Visible check files"]
        for name, data in self._visible_files().items():
            parts += [f"### {name}", data.decode("utf-8", "replace").rstrip("\n"), ""]
        parts += ["## The implementer's diff against the base commit",
                  s.repo.diff_text(s.base_commit, last["final_commit"], _DIFF_MAX), "",
                  "## The verifier's feedback", (v.last_verified or {}).get("feedback", "(none)")]
        user = "\n".join(parts).encode("utf-8")
        system = DIAGNOSIS_SYSTEM.encode("utf-8")
        label_builtin(self.labels, artefact_id=DIAGNOSIS_SYSTEM_ID, data=system)
        uid = "hera:diagnosis-input:" + hashlib.sha256(user).hexdigest()[:16]
        self._label_candidate(uid, user)                    # it carries the candidate's diff
        try:
            reply = strong.complete([Message("system", DIAGNOSIS_SYSTEM_ID, system), Message("user", uid, user)],
                                    max_tokens=s.rules.diagnosis_max_tokens, task_id=s.task_id, purpose="diagnose")
        except ProviderBlocked as e:
            ev = self._emit("diagnosis", {"skipped": "blocked", "reason": e.reason}, rows=self._step_rows(v))
            self._record_review(last, ev, "blocked")
            return
        except BudgetExceeded as e:
            ev = self._emit("diagnosis", {"skipped": "budget_censored", "reason": f"{e.cap} cap reached"},
                            rows=self._step_rows(v))
            self._record_review(last, ev, "budget_censored")
            return
        except ProviderError as e:
            ev = self._emit("diagnosis", {"skipped": "provider_error",
                                          "reason": f"HTTP {e.status}" if e.status else "provider error"},
                            rows=self._step_rows(v))
            self._record_review(last, ev, "provider_error")
            return
        text = reply.text.strip()
        did = "hera:diagnosis:" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
        derive(self.labels, artefact_id=did, inputs=[uid], data=text.encode("utf-8"))
        ev = self._emit("diagnosis", {"text": text, "attempt": last["attempt"],
                                      "usd": self.ledger.spent_task(s.task_id)},
                        rows=self._step_rows(v))
        self._record_review(last, ev, "ok", text=text, label_artefact_id=did)

    def _record_review(self, last: dict, ev: dict, outcome: str, *, text: str | None = None,
                       label_artefact_id: str | None = None) -> None:
        """Store what the diagnose call gave as a teacher review. Data only: nothing reads it back to
        decide anything, it makes no provider call, and a failure here is logged and otherwise ignored."""
        s = self.spec
        try:
            call_id = model_id = None
            if outcome == "ok":
                row = self.conn.execute("SELECT id, model_id FROM model_calls WHERE task_id=? AND "
                                        "purpose='diagnose' ORDER BY id DESC LIMIT 1", (s.task_id,)).fetchone()
                if row is not None:
                    call_id, model_id = row["id"], row["model_id"]
            strong = self.roles[STRONG]
            record_review(self.conn, task_id=s.task_id, attempt_id=attempt_id_for(s.task_id, last["attempt"]),
                          outcome=outcome, text=text, event_seq=ev["seq"], model_call_id=call_id,
                          provider=getattr(strong, "name", None), model_id=model_id or getattr(strong, "model_id", None),
                          label_artefact_id=label_artefact_id)
        except Exception as e:                      # a review that cannot be stored must not touch the task
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            self._emit("review_not_recorded", {"attempt": last["attempt"], "error": type(e).__name__})

    # -- the loop
    def run(self) -> TaskOutcome:
        s = self.spec
        checkstore.verify_integrity(s.checkset)
        self.conn.execute("INSERT OR IGNORE INTO tasks(id, repo_id, objective, status, created_at, updated_at) "
                          "VALUES(?,?,?,?,?,?)", (s.task_id, s.repo_id, s.objective, "new", time.time(), time.time()))
        row = self.conn.execute("SELECT objective, repo_id FROM tasks WHERE id=?", (s.task_id,)).fetchone()
        if row["objective"] and row["objective"] != s.objective:
            raise TaskConfigError("this task already exists with a different objective")
        if row["repo_id"] and row["repo_id"] != s.repo_id:
            raise TaskConfigError("this task already exists for a different repository")
        if not row["objective"] or not row["repo_id"]:
            self.conn.execute("UPDATE tasks SET objective=?, repo_id=? WHERE id=?",
                              (s.objective, row["repo_id"] or s.repo_id, s.task_id))
        events = load_events(self.conn, s.task_id)
        self._settle_arm(events)
        self._settle_tools(events)
        self._settle_rules(events)
        s = self.spec
        if not any(e["kind"] == "routing" for e in events):
            self.route()
        steps = [e for e in events if e["kind"] not in (HUMAN_JUDGEMENT, ROUTING_TABLE_INVALID)]   # not steps
        if not steps or steps[-1]["kind"] != "stopped":
            self._set_status("running")
            if events and s.summary == SUMMARY_OVERRIDE:        # a resume under the override says so too
                self._emit("summary_override", {"summary": SUMMARY_OVERRIDE, "via": "resume"})
            if events:
                self._note_invalid_table("resume")
        v = fold(events, s.limits, s.rules)
        # a continuation that was cut short resumes under the cap it was given (and only then)
        return self._loop_with_cap(v.continued.get("max_usd") if v.stopped is None and v.continued else None)

    def _use_checkset(self, checkset_hash: str) -> None:
        """A continuation replaced the task's check set (a dispute amended a check): from now on every
        verification, visible-check run and first message uses the new one."""
        cs = checkstore.load(self.conn, checkset_hash)
        if cs.task_id != self.spec.task_id:
            raise TaskConfigError("the check set belongs to a different task")
        checkstore.verify_integrity(cs)
        self.spec = dataclasses.replace(self.spec, checkset=cs)
        self._visible = None

    def _loop(self) -> TaskOutcome:
        s = self.spec
        while True:
            s = self.spec
            events = load_events(self.conn, s.task_id)
            v = fold(events, s.limits, s.rules)
            if v.checkset_hash and v.checkset_hash != s.checkset.hash:
                self._use_checkset(v.checkset_hash)
                continue
            if v.stopped:
                return self._outcome(events, v)
            if v.open_attempt:
                self.run_one_attempt(v, events)
            elif v.unverified:
                self.verify_attempt(v)
            elif v.dispute:
                self.file_dispute(v)
            elif v.pending:
                self.enact(v, events)
            elif v.plan:
                self.start_attempt(v)
            else:
                raise RuntimeError("the task log is in a state the orchestrator does not recognise")

    # -- continuing a stopped task
    def _available(self, key: str) -> BaseProvider:
        prov = self.roles.get(key)
        if prov is None:
            raise ContinueRefused(f"no provider is configured for the next step (`{key}`)")
        gw = prov.gateway
        if not (gw.destinations[prov.destination_name].local
                or prov.destination_name in _permitted(gw, self.policy, self.spec.repo_id)):
            raise ContinueRefused(f"the privacy rules do not permit `{key}` for this repository now")
        return prov

    def _pick_dispute(self, events: list, v: View):
        consumed = {e["detail"].get("dispute_id") for e in events if e["kind"] == "continued"}
        rows = [r for r in self.conn.execute("SELECT * FROM disputes WHERE task_id=? ORDER BY opened_at, id",
                                             (self.spec.task_id,)) if r["id"] not in consumed]
        if any(r["status"] == "open" for r in rows) or has_open_dispute(self.conn, self.spec.task_id):
            raise ContinueRefused("a dispute is still open: resolve it first (`hera dispute list --open`)")
        filed = v.filed_dispute
        row = next((r for r in rows if filed and r["id"] == filed["dispute_id"]), rows[-1] if rows else None)
        if row is None:
            raise ContinueRefused("no unused resolved dispute is recorded for this task")
        return row, (filed["attempt"] if filed and filed["dispute_id"] == row["id"] else None)

    def _override_in_force(self, events: list) -> bool:
        """Does a continuation proceed under ``--without-approved-summary``? The spec's note if the
        caller gave one, else the latest note the log holds (``hera task continue`` has no flag: the
        task goes on under what it was started under)."""
        if self.spec.summary is not None:
            return self.spec.summary == SUMMARY_OVERRIDE
        notes = [e["detail"].get("summary") for e in events if e["kind"] in ("routing", "summary_override")]
        return bool(notes) and notes[-1] == SUMMARY_OVERRIDE

    def continue_(self, max_usd: float | None) -> TaskOutcome:
        if max_usd is not None and (isinstance(max_usd, bool) or not isinstance(max_usd, (int, float))
                                    or not math.isfinite(max_usd) or max_usd <= 0):
            raise ContinueRefused("max_usd must be a finite amount above 0")
        s = self.spec
        events = load_events(self.conn, s.task_id)
        if not events:
            raise ContinueRefused("the task has no log: nothing to continue")
        try:
            self._settle_arm(events)
            self._settle_tools(events)
            self._settle_rules(events)
        except TaskConfigError as e:
            raise ContinueRefused(str(e)) from None
        s = self.spec
        v = fold(events, s.limits, s.rules)
        if v.stopped is None:
            if v.continued is None:
                raise ContinueRefused("the task has not stopped: `hera run` resumes it")
            # a continuation that was interrupted: go on with it (the cap it was given still applies)
            if self._override_in_force(events):
                self._emit("summary_override", {"summary": SUMMARY_OVERRIDE, "via": "continue"})
            self._note_invalid_table("continue")
            return self._loop_with_cap(max_usd if max_usd is not None else v.continued.get("max_usd"))
        status = v.stopped["status"]
        if status not in CONTINUABLE:
            raise ContinueRefused(f"a task that stopped as {status} cannot be continued: start a new task")
        if v.last_ended is None:
            raise ContinueRefused("the task has no finished attempt to continue from")
        detail: dict = {"from_status": status, "stopped_reason": v.stopped.get("reason", "")}
        if max_usd is not None:
            if not math.isfinite(max_usd) or max_usd <= 0:
                raise ContinueRefused("max_usd must be a finite amount above 0")
            detail["max_usd"] = max_usd     # logged for every reason: a resumed continuation keeps it
        if status == P.BUDGET_CENSORED:
            detail["reason"] = "budget"
        elif status == P.PROVIDER_ERROR:
            detail["reason"] = "provider_error"
        else:
            row, filed_by = self._pick_dispute(events, v)
            outcome = row["outcome"]
            detail.update({"dispute_id": row["id"], "outcome": outcome, "resolver": row["resolver"],
                           "filed_by_attempt": filed_by, "reason": f"dispute_{outcome}"})
            if outcome == "check_amended":
                new = row["new_checkset_hash"]
                try:
                    cs = checkstore.load(self.conn, new or "")
                except (KeyError, ValueError):
                    raise ContinueRefused("the amended check set recorded on the dispute is not in the store") from None
                if cs.task_id != s.task_id:
                    raise ContinueRefused("the amended check set belongs to a different task")
                detail.update({"checkset_hash": new, "previous_checkset_hash": v.checkset_hash or s.checkset.hash})
            elif outcome not in ("upheld", "requirement_amended"):
                raise ContinueRefused("the dispute has no recognised outcome")
        # what would the task do next? (nothing is logged until every check below has passed)
        fake = {"seq": events[-1]["seq"] + 1, "at": 0.0, "kind": "continued", "detail": detail}
        nxt = fold([*events, fake], s.limits, s.rules)
        act = nxt.pending
        if act is not None and act.kind == "stop":
            if detail["reason"] != "dispute_requirement_amended":
                raise ContinueRefused(f"no rung is left to continue to ({act.why})")
        elif act is not None:
            key = P.STRONG if act.kind == "diagnose" else (act.provider_key or nxt.state.provider_key)
            prov = self._available(key)
            max_tokens = s.rules.diagnosis_max_tokens if act.kind == "diagnose" else s.limits.max_tokens
            saved = self.ledger.budget
            if max_usd is not None:
                self.ledger.budget = dataclasses.replace(saved, per_task_usd=max_usd)
            try:
                self.ledger.check(task_id=s.task_id, tier=prov.tier,
                                  estimate_usd=estimate_usd(self.ledger.prices[prov.tier], 0, max_tokens))
            except BudgetExceeded as e:
                raise ContinueRefused(f"still no room: {e}") from None
            finally:
                self.ledger.budget = saved
        elif nxt.unverified is None:
            raise ContinueRefused("the task log is in a state that cannot be continued")
        if self._override_in_force(events):
            detail["summary"] = SUMMARY_OVERRIDE
        self._emit("continued", detail)
        self._note_invalid_table("continue")
        self._set_status("running")
        return self._loop_with_cap(max_usd)

    def _loop_with_cap(self, cap: float | None) -> TaskOutcome:
        task_id = self.spec.task_id
        row = self.conn.execute("SELECT repo_id FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row and row[0]:
            repo_id = row[0]
            route = self.conn.execute(
                "SELECT json_extract(detail_json, '$.repo_class') FROM task_events "
                "WHERE task_id=? AND kind='routing' ORDER BY seq LIMIT 1", (task_id,)).fetchone()
            if route and route[0] is not None:
                record_repo_class(self.conn, repo_id, RepoClass(route[0]))
            record_repo_class(self.conn, repo_id, self.policy.repo_class(repo_id))
        saved = self.ledger.budget
        if cap is not None:
            self.ledger.budget = dataclasses.replace(saved, per_task_usd=cap)
        try:
            return self._loop()
        finally:
            self.ledger.budget = saved

    def _outcome(self, events: list, v: View) -> TaskOutcome:
        status = v.stopped["status"]
        lv = v.last_verified
        last = v.last_ended
        if status == P.PASSED and lv:
            commit = lv["commit"]
        else:
            commit = last["final_commit"] if last else None
        return TaskOutcome(status=status, attempts=v.attempts, final_commit=commit,
                           receipt_id=lv["receipt_id"] if lv else None,
                           verdict=lv["verdict"] if lv else None,
                           usd=self.ledger.spent_task(self.spec.task_id), events=tuple(events))


def _hosts_evicted_before_sandbox_jobs(providers: Mapping[str, BaseProvider]):
    """While a task runs, every local model host attached to one of its providers is evicted before
    each sandbox job (strict alternation of model and sandbox)."""
    hosts, seen = [], set()
    for p in providers.values():
        h = getattr(p, "host", None)
        if h is not None and id(h) not in seen:
            seen.add(id(h))
            hosts.append(h)
    return sandbox.before_each_job(sandbox_hook(hosts)) if hosts else contextlib.nullcontext()


def run_task(conn: sqlite3.Connection, task: TaskSpec, *, providers: Mapping[str, BaseProvider],
             policy: Policy, on_event: Callable[[dict], None] | None = None, **tool_wiring) -> TaskOutcome:
    """Run (or resume) ``task`` until it ends. ``providers`` maps a role to a provider: ``default``,
    optionally ``default_alt``, ``strong`` and ``local`` (see ``select_roles``). ``on_event`` is
    called with every event as it is logged. A task that has already stopped is returned as stored,
    without any call; start a new task id to run again. Every local model host attached to a provider
    is evicted before each sandbox job of the run (verification and the agent's commands).

    Tool packs (``task.tools``, docs/TOOLS.md): ``tool_wiring`` may give ``tool_store`` (the artifact
    store holding the packs; None: the default), ``tool_env`` (where an http pack's key is read; None:
    ``os.environ``), ``provider_key_envs`` (key variables no pack may use) and ``tool_home``."""
    with _task_lock(conn, task.task_id), _hosts_evicted_before_sandbox_jobs(providers):
        return _Run(conn, task, providers, policy, on_event, **tool_wiring).run()


def continue_task(conn: sqlite3.Connection, task_id: str, *, spec: TaskSpec, providers: Mapping[str, BaseProvider],
                  policy: Policy, max_usd: float | None = None,
                  on_event: Callable[[dict], None] | None = None, **tool_wiring) -> TaskOutcome:
    """Continue a task that stopped for a reason a person or the clock can have changed.

    Allowed stops: BUDGET_CENSORED (only if a call would now be allowed; ``max_usd`` replaces the
    per-task cap for this continuation and is logged), AWAITING_DISPUTE (only once the dispute is
    resolved: upheld -> one retry that says so; check_amended -> the last candidate is verified again
    against the new check set; requirement_amended -> NEEDS_HUMAN, start a new task) and
    PROVIDER_ERROR (the next rung, if a provider for it exists). Anything else raises
    ``ContinueRefused``, as does a stop that still has no room; in both cases nothing is logged and
    nothing is sent. The continuation is logged as a `continued` event after the `stopped` event (the
    log is append-only) and resumes like any other run: calling this again after a crash goes on
    without repeating a request. ``spec`` supplies the repository and settings (its check set is
    replaced by the one the log names after an amendment). The task's tool packs are the recorded ones
    (``spec.tools`` None); ``tool_wiring`` is as for ``run_task``."""
    if spec.task_id != task_id:
        raise TaskConfigError("the spec belongs to a different task")
    with _task_lock(conn, task_id), _hosts_evicted_before_sandbox_jobs(providers):
        return _Run(conn, spec, providers, policy, on_event, **tool_wiring).continue_(max_usd)
