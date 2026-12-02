"""The implementer loop: one attempt = a conversation with one model, working through tools.

Resume without repeating a paid call. Each model turn is a row in ``turns`` keyed by
(attempt, seq). The row holds a hash of the request that was sent, the model's reply (stored BEFORE
any tool runs), then the tool results and a checkpoint commit of the worktree. Calling
``run_attempt`` again for the same task and attempt number replays the stored turns: the request for
turn N is rebuilt from the stored history; if the hash differs from the stored one the run stops with
``ResumeMismatch`` (it never silently diverges), otherwise the stored reply is used and the provider
is not called. A turn that has a reply but no stored tool results re-runs its tools after the
worktree is reset to the previous checkpoint. The only window in which a paid call can be repeated is
between the provider's response arriving and the turn row being written (a few statements in this
process); see docs/AGENT.md.

Tool packs (docs/TOOLS.md sections 9 and 11). When the toolbox offers packs, their specs travel as
labelled ``toolspec:<hash>`` segments of every request (labelled again at each attempt start, from the
latest decision), and a call to an ``x_<name>`` tool goes to ``toolpacks.runtime`` with every message
and calls artefact id of the attempt so far, so a stricter label anywhere in the conversation blocks an
http call. Each execution writes one ``tool_uses`` row: a call that ran before a crash and runs again on
resume is a second row (``execution = 2``), never a silent repeat. With no packs nothing changes.

Nothing here imports a network library: every request goes through the provider and the gateway.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import sqlite3
import time
from dataclasses import dataclass, replace

from ..ledger import BudgetExceeded, cost_usd
from ..privacy.labels import label_builtin
from ..providers.base import (BaseProvider, Message, ProviderBlocked, ProviderError,
                              ReplyRejected, calls_artefact_id, render_calls_artefact)
from ..types import ModelReply, ToolCall, Usage
from .tools import ToolBox

MAX_NUDGES = 2
MAX_TOOL_RESULT_BYTES = 2_000_000
PROVIDER_FAILURES = 2
NUDGE_TEXT = "Use the tools. Call submit when you are done."
EMPTY_REPLY_TEXT = "(no reply)"
STATUSES = ("submitted", "disputed", "out_of_turns", "no_progress", "blocked", "budget_censored",
            "provider_error")


class ResumeMismatch(Exception):
    """The request rebuilt for a stored turn differs from what was sent the first time."""


@dataclass(frozen=True)
class AttemptResult:
    status: str                       # one of STATUSES ("running" is never returned)
    final_commit: str                 # checkpoint at the end; only a "submitted" one is to be verified
    summary: str = ""                 # the model's summary (submitted)
    declared_scope: tuple = ()
    twin_pattern: str = ""
    dispute: dict | None = None       # {"check_id", "requirement_id", "argument"} when disputed
    turns: int = 0
    usd: float = 0.0
    reason: str = ""                  # fixed reason for blocked / budget_censored / provider_error / ...


def attempt_id_for(task_id: str, attempt_seq: int) -> str:
    return f"{task_id}-a{attempt_seq}"


def request_sha256(provider: BaseProvider, messages, toolspecs=()) -> str:
    """``toolspecs``: the toolspec segments of the request (only when packs are offered, so a request
    without packs hashes exactly as before)."""
    doc = {"provider": provider.name, "model": provider.model_id,
           "messages": [[m.role, hashlib.sha256(m.data).hexdigest(), m.tool_call_id,
                         [[c.id, c.name, c.arguments] for c in m.tool_calls]] for m in messages]}
    if toolspecs:
        doc["toolspecs"] = [[s.artefact_id, hashlib.sha256(s.data).hexdigest()] for s in toolspecs]
    return hashlib.sha256(json.dumps(doc, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False).encode("utf-8")).hexdigest()


# ---- (de)serialisation of stored turns --------------------------------------------------
_LONE_SURROGATE = re.compile("[\ud800-\udfff]")


def _scrub(obj):
    """Replace every lone UTF-16 surrogate (which JSON lets through as an escape, and which
    sqlite and UTF-8 refuse) with U+FFFD, in strings, dict keys and values, lists and tuples."""
    if isinstance(obj, str):
        return _LONE_SURROGATE.sub("\ufffd", obj)
    if isinstance(obj, dict):
        return {_scrub(k): _scrub(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return type(obj)(_scrub(v) for v in obj)
    return obj


def _reply_json(reply: ModelReply, calls: tuple[ToolCall, ...]) -> str:
    u = reply.usage
    return json.dumps({"text": reply.text, "model_id": reply.model_id, "usage_reported": reply.usage_reported,
                       "usage": {"input_tokens": u.input_tokens, "output_tokens": u.output_tokens,
                                 "cache_read_tokens": u.cache_read_tokens,
                                 "cache_write_tokens": u.cache_write_tokens},
                       "tool_calls": [{"id": c.id, "name": c.name, "arguments": c.arguments}
                                      for c in calls]}, ensure_ascii=False)


def _reply_from_json(text: str) -> tuple[ModelReply, tuple[ToolCall, ...]]:
    d = json.loads(text)
    calls = tuple(ToolCall(c["id"], c["name"], c["arguments"]) for c in d["tool_calls"])
    return (ModelReply(text=d["text"], usage=Usage(**d["usage"]), model_id=d.get("model_id", ""),
                       tool_calls=calls, usage_reported=d.get("usage_reported", True)), calls)


def _result_doc(o) -> dict:
    d = {"artefact_id": o.artefact_id, "builtin": o.builtin,
         "data_b64": base64.b64encode(o.data).decode("ascii"), "ended": o.ended, "payload": o.payload}
    if getattr(o, "pack", False):
        d["pack"] = True              # its label is the runtime's; only pack results carry this key
    return d


def _results_json(outputs) -> str:
    return json.dumps([_result_doc(o) for o in outputs])


def _results_from_json(toolbox: ToolBox, text: str):
    out = []
    for d in json.loads(text):
        if d.get("pack"):
            out.append(toolbox.restore_pack_output(base64.b64decode(d["data_b64"]), d["artefact_id"]))
            continue
        out.append(toolbox.make_output(base64.b64decode(d["data_b64"]), d["artefact_id"], d["builtin"],
                                       d.get("ended"), d.get("payload")))
    return out


# ---- attempt rows ------------------------------------------------------------------------
def _result_from_row(conn: sqlite3.Connection, row) -> AttemptResult:
    n, usd = conn.execute("SELECT COUNT(*), COALESCE(SUM(usd),0) FROM turns WHERE attempt_id=?",
                          (row["id"],)).fetchone()
    status, text = row["status"], row["summary"] or ""
    dispute = json.loads(text) if status == "disputed" and text else None
    return AttemptResult(
        status=status, final_commit=row["final_commit"] or "",
        summary=text if status == "submitted" else "",
        declared_scope=tuple(json.loads(row["declared_scope_json"] or "[]")),
        twin_pattern=row["twin_pattern"] or "", dispute=dispute, turns=n, usd=usd,
        reason=text if status not in ("submitted", "disputed") else "")


def _finish(conn: sqlite3.Connection, attempt_id: str, status: str, final_commit: str, *,
            summary: str = "", declared_scope=(), twin_pattern: str = "") -> AttemptResult:
    conn.execute("UPDATE attempts SET status=?, final_commit=?, summary=?, declared_scope_json=?, "
                 "twin_pattern=?, ended_at=? WHERE id=?",
                 (status, final_commit, summary, json.dumps(list(declared_scope)), twin_pattern,
                  time.time(), attempt_id))
    return _result_from_row(conn, conn.execute("SELECT * FROM attempts WHERE id=?",
                                               (attempt_id,)).fetchone())


def run_attempt(conn: sqlite3.Connection, *, task_id: str, attempt_seq: int, provider: BaseProvider,
                toolbox: ToolBox, messages, max_turns: int = 30, max_tokens: int = 4096,
                purpose: str = "implement") -> AttemptResult:
    """Run (or resume) attempt ``attempt_seq`` of ``task_id``. Returns when the attempt reaches an
    end status; a crash leaves it "running" and the next call resumes it. A finished attempt is
    returned as stored, without any call. Raises ResumeMismatch if ``messages`` or the stored history
    no longer reproduce the requests that were sent."""
    attempt_id = attempt_id_for(task_id, attempt_seq)
    wt = toolbox.worktree
    row = conn.execute("SELECT * FROM attempts WHERE id=?", (attempt_id,)).fetchone()
    if row is None:
        # a checkpoint of whatever the worktree holds now, so a resume can always reset to it
        base = wt.commit_all(f"hera attempt {attempt_id} start")
        conn.execute("INSERT INTO attempts(id,task_id,seq,tier,provider,model_id,candidate,status,"
                     "base_commit,started_at) VALUES(?,?,?,?,?,?,?,'running',?,?)",
                     (attempt_id, task_id, attempt_seq, provider.tier, provider.name, provider.model_id,
                      getattr(wt, "name", ""), base, time.time()))
        row = conn.execute("SELECT * FROM attempts WHERE id=?", (attempt_id,)).fetchone()
    elif row["status"] != "running":
        return _result_from_row(conn, row)

    tools = provider.render_tools(toolbox.specs)
    # labelled at each attempt start (a resume is one) from the latest decisions; [] without packs
    toolspecs = toolbox.toolspec_segments() if getattr(toolbox, "packs", ()) else []
    history: list[Message] = list(messages)
    checkpoint = row["base_commit"]
    nudges = 0
    tool_bytes = 0

    for seq in range(1, max_turns + 1):
        sha = request_sha256(provider, history, toolspecs)
        turn = conn.execute("SELECT * FROM turns WHERE attempt_id=? AND seq=?", (attempt_id, seq)).fetchone()
        replayed = turn is not None and turn["reply_json"] is not None
        if replayed:
            if turn["request_sha256"] != sha:
                raise ResumeMismatch(f"turn {seq} of {attempt_id}: the request no longer matches the stored one")
            reply, calls = _reply_from_json(turn["reply_json"])
        else:
            try:
                reply = _complete(provider, history, tools, max_tokens, task_id, purpose, toolspecs)
            except ProviderBlocked as e:
                return _finish(conn, attempt_id, "blocked", checkpoint, summary=e.reason)
            except BudgetExceeded as e:
                return _finish(conn, attempt_id, "budget_censored", checkpoint,
                               summary=f"{e.cap} cap reached")
            except ProviderError as e:
                if e.kind == "context_length":      # the prompt outgrew the context limit: same as our own budget
                    return _finish(conn, attempt_id, "out_of_turns", checkpoint, summary="context budget")
                return _finish(conn, attempt_id, "provider_error", checkpoint,
                               summary=f"provider error (HTTP {e.status})" if e.status else "provider error")
            try:
                calls = provider.normalise_tool_calls(reply)
            except Exception:
                calls = ()
            # stored and echoed text must be encodable, or the paid reply could never be written
            calls = tuple(ToolCall(_scrub(c.id), _scrub(c.name), _scrub(c.arguments)) for c in calls)
            reply = replace(reply, text=_scrub(reply.text), tool_calls=calls)
            usd = cost_usd(provider.ledger.prices[provider.tier], reply.usage)
            conn.execute("INSERT OR REPLACE INTO turns(attempt_id,seq,request_sha256,reply_json,usd,created_at) "
                         "VALUES(?,?,?,?,?,?)", (attempt_id, seq, sha, _reply_json(reply, calls), usd, time.time()))
            turn = conn.execute("SELECT * FROM turns WHERE attempt_id=? AND seq=?", (attempt_id, seq)).fetchone()

        text = reply.text if (reply.text or calls) else EMPTY_REPLY_TEXT
        assistant = Message("assistant", f"{attempt_id}:{seq}:assistant", text.encode("utf-8"),
                            tool_calls=calls)
        toolbox.label_model_text(assistant.artefact_id, assistant.data)
        if calls:
            toolbox.label_model_text(calls_artefact_id(assistant), render_calls_artefact(calls))
        history.append(assistant)

        if not calls:
            if turn["tool_results_json"] is None:
                conn.execute("UPDATE turns SET tool_results_json='[]', checkpoint_commit=? "
                             "WHERE attempt_id=? AND seq=?", (checkpoint, attempt_id, seq))
            nudges += 1
            if nudges > MAX_NUDGES:
                return _finish(conn, attempt_id, "no_progress", checkpoint, summary="no tool calls")
            nudge = NUDGE_TEXT.encode("utf-8")
            nid = "hera:nudge:v1"
            label_builtin(toolbox.label_store, artefact_id=nid, data=nudge)
            history.append(Message("user", nid, nudge))
            continue
        nudges = 0

        if turn["tool_results_json"] is not None:
            outputs = _results_from_json(toolbox, turn["tool_results_json"])
            checkpoint = turn["checkpoint_commit"] or checkpoint
        else:
            if replayed:        # the reply is stored but the tools did not finish: undo partial effects
                wt.reset_to(checkpoint)
            outputs = []
            for i, call in enumerate(calls):
                aid = f"{attempt_id}:{seq}:{i}:result"
                if toolspecs and toolbox.is_pack_tool(call.name):
                    out = toolbox.execute_pack(call, task_id=task_id, attempt_id=attempt_id, turn_seq=seq,
                                               call_index=i, artefact_id=aid,
                                               history=_seen_ids(history, outputs),
                                               system=[m.artefact_id for m in history if m.role == "system"])
                else:
                    out = toolbox.execute(call, artefact_id=aid)
                outputs.append(out)
                if out.ended:
                    break
            checkpoint = wt.commit_all(f"hera checkpoint {attempt_id}/{seq}")
            conn.execute("UPDATE turns SET tool_results_json=?, checkpoint_commit=? "
                         "WHERE attempt_id=? AND seq=?", (_results_json(outputs), checkpoint, attempt_id, seq))

        for call, out in zip(calls, outputs):
            history.append(Message("tool", out.artefact_id, out.data, tool_call_id=call.id))
            tool_bytes += len(out.data)
        ended = next((o for o in outputs if o.ended), None)
        if ended is not None:
            p = ended.payload or {}
            if ended.ended == "submitted":
                return _finish(conn, attempt_id, "submitted", checkpoint, summary=p.get("summary", ""),
                               declared_scope=p.get("declared_scope", ()),
                               twin_pattern=p.get("twin_pattern", ""))
            return _finish(conn, attempt_id, "disputed", checkpoint, summary=json.dumps(p, ensure_ascii=False))
        if tool_bytes > MAX_TOOL_RESULT_BYTES:
            return _finish(conn, attempt_id, "out_of_turns", checkpoint, summary="context budget")

    return _finish(conn, attempt_id, "out_of_turns", checkpoint, summary="turn limit")


NOT_RUN_TEXT = "not run: the attempt ended before this call"


def replay_messages(conn: sqlite3.Connection, attempt_id: str, toolbox: ToolBox, start_messages) -> list[Message]:
    """The conversation of a FINISHED attempt as the loop held it: ``start_messages`` then, per stored
    turn, the model's message and its tool results (a nudge after a reply without calls). Calls that
    never ran because ``submit``/``dispute`` ended the reply get a fixed "not run" result, so every
    tool call in the history has a result, as both wire formats require when a conversation goes on.
    Used by the orchestrator to continue the same conversation in a retry. Labels are (re)written
    exactly as the loop writes them."""
    history: list[Message] = list(start_messages)
    rows = conn.execute("SELECT * FROM turns WHERE attempt_id=? ORDER BY seq", (attempt_id,)).fetchall()
    for i, turn in enumerate(rows):
        if turn["reply_json"] is None:
            break
        reply, calls = _reply_from_json(turn["reply_json"])
        text = reply.text if (reply.text or calls) else EMPTY_REPLY_TEXT
        assistant = Message("assistant", f"{attempt_id}:{turn['seq']}:assistant", text.encode("utf-8"),
                            tool_calls=calls)
        toolbox.label_model_text(assistant.artefact_id, assistant.data)
        if calls:
            toolbox.label_model_text(calls_artefact_id(assistant), render_calls_artefact(calls))
        history.append(assistant)
        if not calls:
            if i + 1 < len(rows):
                nudge = NUDGE_TEXT.encode("utf-8")
                label_builtin(toolbox.label_store, artefact_id="hera:nudge:v1", data=nudge)
                history.append(Message("user", "hera:nudge:v1", nudge))
            continue
        if turn["tool_results_json"] is None:
            raise ValueError("the attempt has a turn without tool results; it is not finished")
        outputs = _results_from_json(toolbox, turn["tool_results_json"])
        for j, call in enumerate(calls):
            if j < len(outputs):
                out = outputs[j]
                history.append(Message("tool", out.artefact_id, out.data, tool_call_id=call.id))
            else:
                aid = f"{attempt_id}:{turn['seq']}:{j}:result"
                data = NOT_RUN_TEXT.encode("utf-8")
                label_builtin(toolbox.label_store, artefact_id=aid, data=data)
                history.append(Message("tool", aid, data, tool_call_id=call.id))
    return history


def _seen_ids(history, outputs=()) -> list[str]:
    """Every artefact id the model has seen in this attempt: each message and, for an assistant
    message with calls, its calls artefact, in order, then the results of the calls already run in
    this turn (stricter, never fewer). The COMPLETE list, never a window of recent turns."""
    ids: list[str] = []
    for m in history:
        ids.append(m.artefact_id)
        if m.tool_calls:
            ids.append(calls_artefact_id(m))
    ids.extend(o.artefact_id for o in outputs)
    return ids


def _billed_and_final(e: ProviderError) -> bool:
    """A reply that arrived, was billed, and would come back the same: resending pays twice."""
    return (isinstance(e, ReplyRejected) and e.had_reply
            and e.kind in ("refusal", "content_filter", "truncated"))


def _complete(provider: BaseProvider, history, tools, max_tokens: int, task_id: str,
              purpose: str, toolspecs=()) -> ModelReply:
    failures = 0
    extra = {"extra_segments": list(toolspecs)} if toolspecs else {}     # none: the call is as before
    while True:
        try:
            return provider.complete(history, max_tokens=max_tokens, task_id=task_id, purpose=purpose,
                                     tools=tools, **extra)
        except ProviderError as e:
            failures += 1
            # a local model that ran past its deadline would only run past it again: no resend
            # a prompt the context limit refused would be refused again: no resend
            if failures >= PROVIDER_FAILURES or e.kind == "context_length" or _billed_and_final(e) \
                    or (provider.tier == "local" and e.kind == "timeout"):
                raise
