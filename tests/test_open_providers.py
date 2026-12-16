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


def test_huge_integer_token_count_is_clamped_not_overflow():
    body = _openai_body(usage={"prompt_tokens": 10 ** 400, "completion_tokens": 5})
    reply = N.parse_openai(OPENAI_GENERIC, body)
    assert reply.usage.input_tokens == 2 ** 53 and reply.usage_reported


def test_think_strip_with_length_changing_lowercase_keeps_answer():
    body = _openai_body(content="<think>" + "İ" * 10 + "</think>ANSWER here")
    reply = N.parse_openai(OPENAI_GENERIC, body)
    assert reply.reasoning_seen
    assert reply.text == "ANSWER here"


def _grok():
    p = object.__new__(GrokProvider)
    p.dialect = GROK
    return p


def test_grok_parse_tolerates_malformed_reasoning_tokens():
    body = _openai_body(usage={"prompt_tokens": 10, "completion_tokens": 5,
                               "completion_tokens_details": {"reasoning_tokens": "lots"}})
    reply = _grok()._parse(body)
    assert reply.text == "hi"


def test_deeply_nested_tool_arguments_become_invalid_call():
    reply = ModelReply(text="", tool_calls=(
        {"id": "a", "function": {"name": "x", "arguments": "[" * 100000}},
        {"id": "b", "function": {"name": "ok", "arguments": "{}"}}), end_reason="tool_calls")
    calls = N.normalise_calls(OPENAI_GENERIC, reply)
    assert [c.name for c in calls] == ["__invalid__", "ok"]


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


def test_unreported_usage_estimate_counts_utf8_bytes():
    from hera.providers.openai_compat import OpenAICompatProvider
    text = "漢" * 300                       # 900 UTF-8 bytes
    gw, ledger = _FakeGateway(_openai_body(content=text)), _FakeLedger()
    p = OpenAICompatProvider("mock", "default", "m", gw, ledger)
    reply = p.complete([Message("user", "hera:user:t", b"hi")], max_tokens=4096)
    assert reply.usage.output_tokens >= 300


def test_plain_provider_check_accepts_fully_cached_input():
    from hera.providers.check import plain_results
    from hera.types import ModelReply, Usage

    reply = ModelReply(text="ready", usage=Usage(input_tokens=0, output_tokens=1, cache_read_tokens=4),
                       usage_reported=True)
    check = next(result for result in plain_results(reply) if result.name == "usage present and parseable")
    assert check.status == "pass"


# ---- PROVIDERS-8: thought tokens that only total_tokens counts --------------------------------
# A thinking model behind Gemini's OpenAI-compatible endpoint may leave its thought tokens out of
# completion_tokens and give no reasoning_tokens item, while total_tokens counts them: here prompt
# 8 + visible answer 9 + thoughts 511 = 528. The gemini dialect says "completion_tokens may exclude
# thought tokens (HERA adds them when the total says so)", and docs/PROVIDERS.md says "over-count,
# never under-count".
THOUGHTS_ONLY_IN_TOTAL = {"prompt_tokens": 8, "completion_tokens": 9, "total_tokens": 528}


def test_thought_tokens_that_only_total_tokens_counts_are_billed(conn):
    from hera.config import Budget, TierPrice
    from hera.ledger import Ledger
    from hera.providers.dialects import GEMINI
    from hera.providers.openai_compat import OpenAICompatProvider
    usage, reported = N.openai_usage(GEMINI, THOUGHTS_ONLY_IN_TOTAL)
    assert reported and (usage.input_tokens, usage.output_tokens) == (8, 520)
    # the same reply through the provider: the ledger row is what the caps and `hera report` read
    ledger = Ledger(conn, Budget(), {"default": TierPrice(input=1.0, output=4.0)})
    gw = _FakeGateway(_openai_body(content="ready", usage=THOUGHTS_ONLY_IN_TOTAL))
    p = OpenAICompatProvider("mock", "default", "gemini-x", gw, ledger, dialect=GEMINI)
    reply = p.complete([Message("user", "hera:user:t", b"hi")], max_tokens=1024, task_id="t1")
    assert reply.text == "ready" and reply.usage_reported
    row = conn.execute("SELECT * FROM model_calls").fetchone()
    assert (row["purpose"], row["input_tokens"], row["output_tokens"]) == ("implement", 8, 520)
    assert row["usd"] == pytest.approx((8 * 1.0 + 520 * 4.0) / 1e6)


@pytest.mark.parametrize("usage, expected", [
    # nothing hidden: the total is the prompt plus the completion, so nothing is added
    ({"prompt_tokens": 8, "completion_tokens": 9, "total_tokens": 17}, (8, 9, 0)),
    # cached input is still split out of the prompt, and the thoughts still go to the output
    ({"prompt_tokens": 8, "completion_tokens": 9, "total_tokens": 528,
      "prompt_tokens_details": {"cached_tokens": 6}}, (2, 520, 6)),
    # reasoning tokens itemised outside completion_tokens, and more that only the total counts
    ({"prompt_tokens": 8, "completion_tokens": 9, "total_tokens": 528,
      "completion_tokens_details": {"reasoning_tokens": 11}}, (8, 520, 0)),
    # a total below the prompt plus the completion never lowers the counts
    ({"prompt_tokens": 8, "completion_tokens": 9, "total_tokens": 3}, (8, 9, 0)),
    # a total that is not a count tells nothing and is ignored, as before
    ({"prompt_tokens": 8, "completion_tokens": 9, "total_tokens": "lots"}, (8, 9, 0)),
    ({"prompt_tokens": 8, "completion_tokens": 9, "total_tokens": -528}, (8, 9, 0)),
    ({"prompt_tokens": 8, "completion_tokens": 9, "total_tokens": True}, (8, 9, 0)),
    ({"prompt_tokens": 8, "completion_tokens": 9, "total_tokens": float("nan")}, (8, 9, 0)),
    # digits and floats are counts here as in the other fields
    ({"prompt_tokens": 8, "completion_tokens": 9, "total_tokens": "528"}, (8, 520, 0)),
    ({"prompt_tokens": 8, "completion_tokens": 9, "total_tokens": 528.0}, (8, 520, 0)),
    # a huge total is clamped like any count (PROVIDERS-1), so the caps fail closed
    ({"prompt_tokens": 8, "completion_tokens": 9, "total_tokens": 10 ** 400}, (8, 2 ** 53 - 8, 0)),
])
def test_the_output_is_what_total_tokens_counts_beyond_the_prompt(usage, expected):
    from hera.providers.dialects import GEMINI
    for dialect in (GEMINI, OPENAI_GENERIC):
        u, reported = N.openai_usage(dialect, usage)
        assert reported and (u.input_tokens, u.output_tokens, u.cache_read_tokens) == expected


def test_grok_keeps_what_total_tokens_counts_beyond_itemised_reasoning():
    # 310 reasoning tokens itemised outside completion_tokens, and 200 more that only the total counts
    body = _openai_body(content="x", usage={"prompt_tokens": 100, "completion_tokens": 14,
                                            "total_tokens": 624,
                                            "completion_tokens_details": {"reasoning_tokens": 310}})
    assert _grok()._parse(body).usage.output_tokens == 524
    # with no itemised count, the shared parser alone decides
    body = _openai_body(content="x", usage={"prompt_tokens": 100, "completion_tokens": 14,
                                            "total_tokens": 424})
    assert _grok()._parse(body).usage.output_tokens == 324
