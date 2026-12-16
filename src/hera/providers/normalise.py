"""Normalisation: a reply in any dialect becomes HERA's ``ModelReply``, or a typed error.

Tolerant in what it accepts (content as null, string or list of parts; arguments as a JSON string,
an object or nothing; missing or repeated call ids; reasoning in several places), strict in what it
passes on:

- reasoning text is dropped here and never stored, logged or sent back (only ``reasoning_seen``);
- a reply that cannot be interpreted safely raises ``ReplyRejected`` with a short fixed ``kind``;
  ``BaseProvider.complete`` records its usage (or the conservative estimate) before it propagates;
- calls cut off by the output limit are never run (they become ``__invalid__`` calls);
- nothing here raises KeyError/TypeError to the caller.
"""
from __future__ import annotations

import json
import math
import re

from ..types import ModelReply, ToolCall, Usage
from .base import INVALID_TOOL, ReplyRejected, make_tool_call, scrub_surrogates
from .dialects import Dialect, shape_of

_RAW_CAP = 4000
_COMMON_REASONING = ("reasoning_content", "reasoning", "reasoning_details", "thinking")


def _reject(kind: str, body: bytes, *, had_reply: bool = False, usage: Usage | None = None,
            reported: bool = False) -> ReplyRejected:
    return ReplyRejected("malformed provider response", kind=kind, shape=shape_of(body),
                         usage=usage or Usage(), usage_reported=reported, had_reply=had_reply)


def _load(body: bytes):
    if not body or not body.strip():
        raise _reject("empty_body", body)
    try:
        obj = json.loads(body)
    except ValueError:
        head = body.lstrip()[:200].lower()
        raise _reject("html_body" if head.startswith((b"<!doctype html", b"<html", b"<head", b"<body"))
                      else "not_json", body) from None
    if not isinstance(obj, dict):
        raise _reject("malformed", body)
    return scrub_surrogates(obj)      # every consumer sees encodable text only


_MAX_COUNT = 2 ** 53     # a larger claimed count is clamped (over-counts, so the caps fail closed)


def _num(v):
    """A token count: a non-negative finite number (or digit string) as int, at most 2**53; None if
    absent; raises ValueError if present but not a count."""
    if v is None:
        return None
    if isinstance(v, bool):
        raise ValueError
    if isinstance(v, str) and v.strip().isdigit():
        s = v.strip()
        return _MAX_COUNT if len(s) > 16 else min(int(s), _MAX_COUNT)
    if isinstance(v, int):                       # never through float: a huge int overflows isfinite
        if v < 0:
            raise ValueError
        return min(v, _MAX_COUNT)
    if isinstance(v, float) and math.isfinite(v) and v >= 0:
        return min(int(v), _MAX_COUNT)
    raise ValueError


def _path(obj, dotted: str):
    for part in dotted.split("."):
        if not isinstance(obj, dict):
            return None
        obj = obj.get(part)
    return obj


def _first(u: dict, paths) -> int | None:
    for p in paths:
        v = _num(_path(u, p))
        if v is not None:
            return v
    return None


def openai_usage(d: Dialect, u) -> tuple[Usage, bool]:
    """(usage, reported). Anything missing or odd means NOT reported: the caller then bills a
    size-based estimate rather than zero. Cached tokens are split out of the prompt; reasoning tokens
    are added to the output unless total_tokens shows they are already inside completion_tokens
    (when the total cannot tell, they are added: over-count, never under-count). A total above the
    prompt plus that output counts tokens nothing itemises, such as thought tokens left out of
    completion_tokens: the output is then the total less the prompt (PROVIDERS-8)."""
    if not isinstance(u, dict):
        return Usage(), False
    try:
        prompt, completion = _num(u.get(d.input_field)), _num(u.get(d.output_field))
        if prompt is None or completion is None:
            return Usage(), False
        cached = _first(u, d.cached_fields) or 0
        reasoning = _first(u, d.reasoning_fields_usage) or 0
        total = u.get("total_tokens")
    except ValueError:
        return Usage(), False
    if reasoning:
        included = isinstance(total, int) and not isinstance(total, bool) and total == prompt + completion
        if not included:
            completion += reasoning
    try:
        counted = _num(total)
    except ValueError:                  # an odd total tells nothing: the counts above stand
        counted = None
    if counted is not None and counted - prompt > completion:
        completion = counted - prompt
    return Usage(input_tokens=max(prompt - cached, 0), output_tokens=completion,
                 cache_read_tokens=cached), True


def anthropic_usage(d: Dialect, u) -> tuple[Usage, bool]:
    if not isinstance(u, dict):
        return Usage(), False
    try:
        i, o = _num(u.get(d.input_field)), _num(u.get(d.output_field))
        if i is None or o is None:
            return Usage(), False
        cr = _first(u, d.cached_fields) or 0
        cw = _num(u.get(d.cache_write_field)) or 0 if d.cache_write_field else 0
    except ValueError:
        return Usage(), False
    return Usage(input_tokens=i, output_tokens=o, cache_read_tokens=cr, cache_write_tokens=cw), True


def _strip_think(text: str, tags) -> tuple[str, bool]:
    """Remove reasoning wrapped in think tags from the START of content (and a bare closing tag when
    the opening one was part of the prompt). Unterminated: everything is reasoning."""
    seen = False
    for tag in tags:
        open_re = re.compile(re.escape(f"<{tag}>"), re.IGNORECASE)
        close_re = re.compile(re.escape(f"</{tag}>"), re.IGNORECASE)
        while True:
            t = text.lstrip()
            if open_re.match(t):
                m = close_re.search(t)
                seen = True
                if m is None:
                    return "", True
                text = t[m.end():]
                continue
            break
        closes = list(close_re.finditer(text))
        if closes and not open_re.search(text):
            seen = True
            text = text[closes[-1].end():]
    return text.lstrip("\n") if seen else text, seen


def _content_text(content, body: bytes, usage_hint) -> tuple[str, bool]:
    """(text, reasoning_seen) from null, a string or a list of parts."""
    if content is None:
        return "", False
    if isinstance(content, str):
        return content, False
    if isinstance(content, list):
        out, seen = [], False
        for part in content:
            if isinstance(part, str):
                out.append(part)
            elif isinstance(part, dict):
                kind = part.get("type")
                if kind in ("thinking", "reasoning", "reasoning_text", "redacted_thinking"):
                    seen = True
                elif kind in (None, "text", "output_text") and isinstance(part.get("text"), str):
                    out.append(part["text"])
        return "".join(out), seen
    raise _reject("malformed", body, had_reply=usage_hint[2], usage=usage_hint[0], reported=usage_hint[1])


def parse_openai(d: Dialect, body: bytes) -> ModelReply:
    obj = _load(body)
    usage, reported = openai_usage(d, obj.get("usage"))
    ran = isinstance(obj.get("usage"), dict)      # a usage object is the evidence that a run was billed
    hint = (usage, reported, ran)
    choices = obj.get("choices")
    if not isinstance(choices, list) or not choices:
        if obj.get("error"):
            raise _reject("error_body", body)           # an error answered with status 200: no reply
        raise _reject("no_reply", body, had_reply=ran,
                      usage=usage, reported=reported)
    choice = choices[0]
    if not isinstance(choice, dict):
        raise _reject("malformed", body, had_reply=ran, usage=usage, reported=reported)
    msg = choice.get("message")
    if not isinstance(msg, dict):
        legacy = choice.get("text")                      # old completions shape
        if isinstance(legacy, str):
            msg = {"content": legacy}
        else:
            raise _reject("malformed", body, had_reply=ran, usage=usage, reported=reported)
    text, seen = _content_text(msg.get("content"), body, hint)
    if d.think_tags:
        text, tag_seen = _strip_think(text, d.think_tags)
        seen = seen or tag_seen
    for key in set(d.reasoning_fields) | set(_COMMON_REASONING):
        if msg.get(key):
            seen = True
    raw_calls = msg.get("tool_calls")
    if raw_calls is None or raw_calls == []:
        fc = msg.get("function_call")                     # legacy single call
        calls = ({"id": None, "function": fc},) if isinstance(fc, dict) else ()
    elif isinstance(raw_calls, list):
        calls = tuple(raw_calls)
    elif isinstance(raw_calls, dict):
        calls = (raw_calls,)
    else:
        raise _reject("malformed", body, had_reply=ran, usage=usage, reported=reported)
    end = d.end_reason(choice.get("finish_reason"))
    if isinstance(msg.get("refusal"), str) and msg["refusal"].strip() and not calls:
        end = "refusal"
    if choice.get("error") and not calls:
        end = "error"
    model = obj.get("model")
    return ModelReply(text=text, usage=usage, tool_calls=calls,
                      model_id=model if isinstance(model, str) else "", usage_reported=reported,
                      end_reason=end, reasoning_seen=seen)


def parse_anthropic(d: Dialect, body: bytes) -> ModelReply:
    obj = _load(body)
    usage, reported = anthropic_usage(d, obj.get("usage"))
    ran = isinstance(obj.get("usage"), dict)
    if obj.get("type") == "error" or ("error" in obj and "content" not in obj):
        raise _reject("error_body", body)
    blocks = obj.get("content")
    if not isinstance(blocks, list):
        raise _reject("malformed", body, had_reply=ran, usage=usage, reported=reported)
    text, calls, seen = [], [], False
    for b in blocks:
        if not isinstance(b, dict):
            continue
        t = b.get("type")
        if t == "text" and isinstance(b.get("text"), str):
            text.append(b["text"])
        elif t == "tool_use":
            calls.append(b)
        elif t in ("thinking", "redacted_thinking"):
            seen = True
    end = d.end_reason(obj.get("stop_reason"))
    model = obj.get("model")
    return ModelReply(text="".join(text), usage=usage, tool_calls=tuple(calls),
                      model_id=model if isinstance(model, str) else "", usage_reported=reported,
                      end_reason=end, reasoning_seen=seen)


def _openai_parts(raw):
    if not isinstance(raw, dict):
        return None, None, None
    fn = raw.get("function")
    fn = fn if isinstance(fn, dict) else raw              # flat shape: name/arguments at the top
    args = fn.get("arguments", fn.get("parameters", fn.get("input")))
    return raw.get("id") or raw.get("call_id"), fn.get("name"), "" if args is None else args


def _anthropic_parts(raw):
    if not isinstance(raw, dict):
        return None, None, None
    args = raw.get("input")
    return raw.get("id"), raw.get("name"), args      # a missing input is not "no arguments": invalid


def normalise_calls(d: Dialect, reply: ModelReply) -> tuple[ToolCall, ...]:
    """The reply's calls as ToolCalls. Missing or repeated ids are renumbered, arguments are parsed
    (a JSON string, an object, or empty = no arguments), anything unparseable becomes an
    ``__invalid__`` call, and when the reply was cut off by the output limit NO call is trusted."""
    parts = _anthropic_parts if d.family == "anthropic_messages" else _openai_parts
    out: list[ToolCall] = []
    seen: set[str] = set()
    for i, raw in enumerate(reply.tool_calls):
        cid, name, args = parts(raw)
        out.append(make_tool_call(i, cid, name, args, seen))
    if reply.end_reason == "length":
        out = [ToolCall(c.id, INVALID_TOOL,
                        {"raw": json.dumps(c.arguments, default=str, ensure_ascii=False)[:_RAW_CAP]})
               for c in out]
    return tuple(out)
