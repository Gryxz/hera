"""What `hera providers check` finds out about a provider, as pass / fail / not tested per capability.

Every call goes through ``provider.complete`` (so through the gateway and the ledger, caps and all).
The plain check is one call. The full check adds three tiny ones (a token-limit probe, a tool call,
and the tool-result follow-up): in total four calls, with at most TOTAL_OUTPUT_TOKENS tokens of
output, whose ceiling cost ``ceiling_usd`` states before anything is sent.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from pathlib import Path

from ..ledger import BudgetExceeded
from ..privacy.labels import label_builtin, label_bytes
from ..privacy.policy import Policy
from ..types import ModelReply, RepoClass
from .base import (Message, ProviderBlocked, ProviderError, calls_artefact_id, estimate_usd,
                   render_calls_artefact)

PLAIN_PROMPT = b"Reply with the single word: ready"
PLAIN_TOKENS = 16
LIMIT_PROMPT = b"Count from 1 to 300 with the numbers separated by spaces. Write nothing else."
LIMIT_TOKENS = 8
TOOL_PROMPT = b"Call the echo tool once with text set to hello. Do not answer in prose."
TOOL_TOKENS = 128
FOLLOW_TOKENS = 64
TOTAL_OUTPUT_TOKENS = PLAIN_TOKENS + LIMIT_TOKENS + TOOL_TOKENS + FOLLOW_TOKENS
_APPROX_PROMPT_BYTES = 900              # request size assumed for the cost ceiling (tiny prompts)
ECHO_SPEC = {"name": "echo", "description": "Return the text it is given.",
             "parameters": {"type": "object", "properties": {"text": {"type": "string"}},
                            "required": ["text"]}}

CAPABILITIES = ("plain reply", "usage present and parseable", "token limit honoured",
                "tool call round trip", "thinking absent")


@dataclass
class Result:
    name: str
    status: str = "not tested"          # "pass" | "fail" | "not tested"
    note: str = ""
    shape: str = ""                     # keys-only structure of the reply that did not parse


def ceiling_usd(provider, *, full: bool) -> float:
    """The most the check can cost: every call at its full output limit (the cap check's own estimate)."""
    price = provider.ledger.prices[provider.tier]
    calls = [PLAIN_TOKENS] + ([LIMIT_TOKENS, TOOL_TOKENS, FOLLOW_TOKENS] if full else [])
    return sum(estimate_usd(price, _APPROX_PROMPT_BYTES, t) for t in calls)


def plain_results(reply: ModelReply) -> list[Result]:
    """Capabilities one plain reply shows; the rest are 'not tested'."""
    u = reply.usage
    out = [Result("plain reply", "pass" if reply.text.strip() else "fail",
                  "" if reply.text.strip() else "the reply had no text"),
           Result("usage present and parseable")]
    total_input = u.input_tokens + u.cache_read_tokens + u.cache_write_tokens
    if reply.usage_reported and total_input > 0 and u.output_tokens > 0:
        out[1].status, out[1].note = "pass", f"{total_input} in, {u.output_tokens} out"
    else:
        out[1].status = "fail"
        out[1].note = ("no usage in the reply: calls are billed as an estimate" if not reply.usage_reported
                       else "token counts of zero: billing would be wrong")
    out += [Result("token limit honoured"), Result("tool call round trip"),
            Result("thinking absent", "fail" if reply.reasoning_seen else "pass",
                   "reasoning text came back (removed from the reply; it costs output tokens)"
                   if reply.reasoning_seen else "")]
    return out


def _failure(r: Result, e: ProviderError) -> Result:
    r.status = "fail"
    r.note = ("HTTP %s " % e.status if e.status else "") + (e.kind or "provider error")
    r.shape = getattr(e, "shape", "")
    return r


def _limit(provider, labels, say) -> Result:
    r = Result("token limit honoured")
    aid = "hera:providers-check:limit:v1"
    label_builtin(labels, artefact_id=aid, data=LIMIT_PROMPT)
    try:
        reply = provider.complete([Message("user", aid, LIMIT_PROMPT)], max_tokens=LIMIT_TOKENS,
                                  purpose="provider-check")
    except ProviderError as e:
        if getattr(e, "kind", "") == "truncated":       # the whole limit went before any text: honoured
            r.status, r.note = "pass", "stopped at the limit (no visible text)"
            return r
        return _failure(r, e)
    used = reply.usage.output_tokens if reply.usage_reported else None
    if used is not None:
        ok = used <= LIMIT_TOKENS + 2
        r.note = f"{used} output tokens for a limit of {LIMIT_TOKENS}"
    else:
        ok = len(reply.text) <= LIMIT_TOKENS * 8
        r.note = "no usage reported; judged by text length"
    if ok and reply.end_reason not in ("", "length", "unknown"):
        r.note += f"; ended with {reply.end_reason}"
    r.status = "pass" if ok else "fail"
    return r


def _tool_round_trip(provider, labels) -> Result:
    r = Result("tool call round trip")
    run = uuid.uuid4().hex[:8]
    # what the model says in this check is a reply to a public prompt written here: an in-memory
    # policy with one public pseudo-repository labels it so it can travel back to the same provider
    policy = Policy(repos={"provider-check": (Path("."), RepoClass.PUBLIC)})
    aid = "hera:providers-check:tool:v1"
    label_builtin(labels, artefact_id=aid, data=TOOL_PROMPT)
    user = Message("user", aid, TOOL_PROMPT)
    try:
        tools = provider.render_tools([ECHO_SPEC])
        reply = provider.complete([user], max_tokens=TOOL_TOKENS, purpose="provider-check", tools=tools)
        calls = provider.normalise_tool_calls(reply)
    except ProviderError as e:
        return _failure(r, e)
    if len(calls) != 1 or calls[0].name != "echo" or not isinstance(calls[0].arguments.get("text"), str):
        r.status = "fail"
        names = ",".join(c.name if c.name == "__invalid__" else "<name>" for c in calls) or "none"
        r.note = f"expected one echo call with a text argument; got {len(calls)} call(s) ({names})"
        r.note += f", ended with {reply.end_reason or 'unknown'}"
        if not calls:
            r.note += ("; the model answered in plain text. Check that `model =` in hera.toml is the model the server "
                       "is running and that this model supports tool calls")
        return r
    text = reply.text.encode("utf-8")
    asst = Message("assistant", f"hera:providers-check:{run}:assistant", text, tool_calls=calls)
    label_bytes(labels, policy, artefact_id=asst.artefact_id, repo_id="provider-check", data=text)
    label_bytes(labels, policy, artefact_id=calls_artefact_id(asst), repo_id="provider-check",
                data=render_calls_artefact(calls))
    result = b"hello"
    rid = f"hera:providers-check:{run}:result"
    label_builtin(labels, artefact_id=rid, data=result)
    follow = [user, asst, Message("tool", rid, result, tool_call_id=calls[0].id)]
    try:
        again = provider.complete(follow, max_tokens=FOLLOW_TOKENS, purpose="provider-check", tools=tools)
    except ProviderError as e:
        return _failure(r, e)
    r.status = "pass" if again.text.strip() else "fail"
    r.note = "" if again.text.strip() else "the follow-up after the tool result had no text"
    return r


def full_results(provider, first: ModelReply, labels, say=print) -> list[Result]:
    """Plain results from the first reply plus the limit probe and the tool round trip."""
    by = {r.name: r for r in plain_results(first)}
    for name, fn in (("token limit honoured", lambda: _limit(provider, labels, say)),
                     ("tool call round trip", lambda: _tool_round_trip(provider, labels))):
        try:
            by[name] = fn()
        except (BudgetExceeded, ProviderBlocked) as e:
            why = f"{e.cap} cap reached" if isinstance(e, BudgetExceeded) else f"blocked: {e.reason}"
            by[name] = Result(name, "not tested", why)
    return [by[n] for n in CAPABILITIES]
