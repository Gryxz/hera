"""A paid reply with no usage figure is billed by size, and the size counts its tool calls:
a reply that is only a big tool call must not be recorded as a near-free call."""
import json

import pytest

from test_providers import Env, Mock


@pytest.fixture
def mock():
    m = Mock()
    yield m
    m.close()


@pytest.fixture
def env(conn, mock):
    return Env(conn, mock)


def test_tool_call_only_reply_without_usage_counts_the_arguments(env, mock):
    args = json.dumps({"path": "big.py", "content": "x = 1\n" * 5000})
    calls = [{"id": "c1", "type": "function", "function": {"name": "write_file", "arguments": args}}]
    mock.json(choices=[{"message": {"content": None, "tool_calls": calls}}])
    reply = env.openai().complete([env.msg("user", "u", "q")], max_tokens=100_000)
    assert reply.usage_reported is False and reply.text == ""
    assert reply.usage.output_tokens >= len(args) // 3
    row = env.calls()[0]
    assert row["purpose"].endswith(":estimated")
    assert row["usd"] >= len(args) / 3 * 4.0 / 1e6


def test_estimate_never_exceeds_the_limit(env, mock):
    args = json.dumps({"content": "y" * 3000})
    calls = [{"id": "c1", "type": "function", "function": {"name": "write_file", "arguments": args}}]
    mock.json(choices=[{"message": {"content": None, "tool_calls": calls}}])
    reply = env.openai().complete([env.msg("user", "u", "q")], max_tokens=50)
    assert reply.usage.output_tokens == 50


def test_input_estimate_matches_the_precall_rate(env, mock):
    mock.json(choices=[{"message": {"content": "x"}}])
    env.openai().complete([env.msg("user", "u", "q" * 3000)], max_tokens=10)
    body = mock.bodies[0]
    assert env.calls()[0]["input_tokens"] >= -(-len(body) // 3)
