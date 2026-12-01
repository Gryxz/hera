"""Bug hunt: src/hera/hostcheck.py. The real OpenAI-compatible provider and parser; only the transport
(gateway) and the model host are stubs."""
import contextlib
import json
from types import SimpleNamespace

from hera.config import Budget, TierPrice
from hera.hostcheck import run_checks
from hera.ledger import Ledger
from hera.providers.openai_compat import OpenAICompatProvider


def body(msg, finish="stop", tokens=2):
    return {"choices": [{"finish_reason": finish, "message": msg}],
            "usage": {"prompt_tokens": 5, "completion_tokens": tokens, "total_tokens": 5 + tokens}}


def checks(conn, answer):
    """Run the checks; ``answer(request)`` returns (status, reply dict)."""
    class Gateway:
        destinations = {"local-llm": SimpleNamespace(local=True)}

        def send(self, dest, segments, *, envelope, **kw):
            status, reply = answer(json.loads(envelope(segments)))
            return SimpleNamespace(sent=True, status=status, body=json.dumps(reply).encode(),
                                   transport_error=False, may_have_arrived=True, reason="")

    host = SimpleNamespace(lease=contextlib.nullcontext, fetch_models=lambda: ["m"])
    ledger = Ledger(conn, Budget(), {"local": TierPrice(0, 0)})
    provider = OpenAICompatProvider("local-llm", "local", "m", Gateway(), ledger)
    return {i.name: i for i in run_checks(host, provider)}


def prompt(request):
    return request["messages"][-1]["content"]


def clean():
    return 200, body({"content": "391"})


def test_reasoning_in_a_truncated_reply_fails_thinking_off(conn):
    def answer(req):
        if "single word" in prompt(req):      # thinking spends the whole limit: no text
            return 200, body({"content": "", "reasoning_content": "hmm"}, "length", 32)
        return clean()

    item = checks(conn, answer)["thinking_off"]
    assert not item.ok, item.detail


def test_thinking_parts_in_list_content_fail_thinking_off(conn):
    def answer(req):
        return 200, body({"content": [{"type": "thinking", "thinking": "hmm"},
                                      {"type": "text", "text": "391"}]})

    item = checks(conn, answer)["thinking_off"]
    assert not item.ok, item.detail


def test_failed_thinking_probe_is_not_a_pass(conn):
    def answer(req):
        if "17 times 23" in prompt(req):
            return 500, {"error": {"message": "boom"}}
        return clean()

    item = checks(conn, answer)["thinking_off"]
    assert not item.ok, item.detail
