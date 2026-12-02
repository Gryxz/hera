"""Open bugs in hera.providers (reply parsing, cost accounting, reasoning detection, tool calls).
Each test fails on the current code and is marked xfail(strict=True) until fixed."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from hera.providers import normalise as N
from hera.providers.base import _ID_OK, BaseProvider, Message
from hera.providers.dialects import GROK, OPENAI_GENERIC
from hera.providers.grok import GrokProvider
from hera.types import ModelReply, Usage


def _openai_body(content="hi", usage=None, finish="stop"):
    obj = {"choices": [{"message": {"content": content}, "finish_reason": finish}], "model": "m"}
    if usage is not None:
        obj["usage"] = usage
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


@pytest.mark.xfail(strict=True, reason="OPEN BUG PROVIDERS-1: _num calls math.isfinite on a huge JSON int -> "
                                       "OverflowError escapes parse_openai/parse_anthropic instead of clamping to 2**53")
def test_huge_integer_token_count_is_clamped_not_overflow():
    body = _openai_body(usage={"prompt_tokens": 10 ** 400, "completion_tokens": 5})
    reply = N.parse_openai(OPENAI_GENERIC, body)
    assert reply.usage.input_tokens == 2 ** 53 and reply.usage_reported


@pytest.mark.xfail(strict=True, reason="OPEN BUG PROVIDERS-2: _strip_think indexes the original text with offsets "
                                       "from text.lower(); chars like U+0130 grow when lowered, so the answer is cut")
def test_think_strip_with_length_changing_lowercase_keeps_answer():
    body = _openai_body(content="<think>" + "İ" * 10 + "</think>ANSWER here")
    reply = N.parse_openai(OPENAI_GENERIC, body)
    assert reply.reasoning_seen
    assert reply.text == "ANSWER here"


def _grok():
    p = object.__new__(GrokProvider)
    p.dialect = GROK
    return p


@pytest.mark.xfail(strict=True, reason="OPEN BUG PROVIDERS-3: GrokProvider._parse int()s raw usage fields; a "
                                       "non-numeric reasoning_tokens raises ValueError, the reply is lost and the "
                                       "paid call is recorded as free ('unparsed', zero usage)")
def test_grok_parse_tolerates_malformed_reasoning_tokens():
    body = _openai_body(usage={"prompt_tokens": 10, "completion_tokens": 5,
                               "completion_tokens_details": {"reasoning_tokens": "lots"}})
    reply = _grok()._parse(body)
    assert reply.text == "hi"


@pytest.mark.xfail(strict=True, reason="OPEN BUG PROVIDERS-4: make_tool_call catches only ValueError from json.loads; "
                                       "deeply nested arguments raise RecursionError out of normalise_calls")
def test_deeply_nested_tool_arguments_become_invalid_call():
    reply = ModelReply(text="", tool_calls=(
        {"id": "a", "function": {"name": "x", "arguments": "[" * 100000}},
        {"id": "b", "function": {"name": "ok", "arguments": "{}"}}), end_reason="tool_calls")
    calls = N.normalise_calls(OPENAI_GENERIC, reply)
    assert [c.name for c in calls] == ["__invalid__", "ok"]


@pytest.mark.xfail(strict=True, reason="OPEN BUG PROVIDERS-5: make_tool_call's dedupe appends '_' without a length "
                                       "bound, producing a >64-char id that _validate later rejects")
def test_renumbered_tool_call_id_stays_valid():
    base = "call_60"
    raws = [{"id": base + "_" * k, "function": {"name": "x", "arguments": "{}"}} for k in range(58)]
    raws += [{"id": None, "function": {"name": "x", "arguments": "{}"}}] * 3   # index 58, 59, 60
    calls = N.normalise_calls(OPENAI_GENERIC, ModelReply(text="", tool_calls=tuple(raws)))
    assert len({c.id for c in calls}) == len(calls)
    assert all(_ID_OK.fullmatch(c.id) for c in calls), [c.id for c in calls if not _ID_OK.fullmatch(c.id)]


class _FakeLedger:
    def __init__(self):
        self.prices = {"default": SimpleNamespace(input=1.0, output=1.0)}
        self.rows = []

    def reserve(self, **kw):
        return 1

    def record(self, **kw):
        self.rows.append(kw)
        return 0.0

    def release(self, rid):
        pass


class _FakeGateway:
    def __init__(self, body):
        self.destinations = {"mock": SimpleNamespace(local=False)}
        self.body = body

    def send(self, *a, **kw):
        return SimpleNamespace(sent=True, transport_error=False, may_have_arrived=False, status=200,
                               body=self.body, reason="")


@pytest.mark.xfail(strict=True, reason="OPEN BUG PROVIDERS-6: the no-usage output estimate divides CHARACTERS by 3 "
                                       "(not UTF-8 bytes as the comment and pre-call estimate do), under-billing "
                                       "non-ASCII replies 3x")
def test_unreported_usage_estimate_counts_utf8_bytes():
    from hera.providers.openai_compat import OpenAICompatProvider
    text = "漢" * 300                       # 900 UTF-8 bytes
    gw, ledger = _FakeGateway(_openai_body(content=text)), _FakeLedger()
    p = OpenAICompatProvider("mock", "default", "m", gw, ledger)
    reply = p.complete([Message("user", "hera:user:t", b"hi")], max_tokens=4096)
    assert reply.usage.output_tokens >= 300
