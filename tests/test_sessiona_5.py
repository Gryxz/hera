"""Session A bug 32: [local_model] max_context_tokens and enable_thinking must also apply to a local
provider with no supervised host (no `command`), when the registry passes them as local_settings.
Invented data only; the server is a 127.0.0.1 scripted one."""
from __future__ import annotations

import pytest

from hera.config import Budget
from hera.ledger import Ledger
from hera.modelhost import HostSettings
from hera.privacy.gateway import Destination, Gateway
from hera.privacy.grants import GrantStore
from hera.privacy.labels import LabelStore
from hera.providers import OpenAICompatProvider
from hera.providers.base import Message, ProviderError
from scripted_llm import PRICES, ScriptedLLM, step


@pytest.fixture
def llm():
    s = ScriptedLLM("openai", [step("fake reply", usage=(10, 2)) for _ in range(5)])
    yield s
    s.close()


def make(conn, llm, *, tier="local", **kw):
    gw = Gateway(conn, LabelStore(conn), GrantStore(conn),
                 {"lm": Destination("lm", llm.url, {"content-type": "application/json"}, local=True)},
                 timeout=10)
    return OpenAICompatProvider("lm", tier, "mock-model", gw, Ledger(conn, Budget(), PRICES), **kw)


def ask(p, text="hello", max_tokens=16, **kw):
    return p.complete([Message("user", "u1", text.encode())], max_tokens=max_tokens, **kw)


def test_thinking_off_is_sent_without_a_host_and_the_caller_can_override(conn, llm):
    p = make(conn, llm, local_settings=HostSettings(enable_thinking=False))
    assert ask(p).text == "fake reply"
    ask(p, chat_template_kwargs={"enable_thinking": True})
    assert [r["chat_template_kwargs"] for r in llm.requests] == [{"enable_thinking": False},
                                                                  {"enable_thinking": True}]


def test_an_oversized_prompt_is_refused_without_a_host_and_nothing_is_sent_or_recorded(conn, llm):
    p = make(conn, llm, local_settings=HostSettings(max_context_tokens=12000))
    with pytest.raises(ProviderError, match="context limit"):
        ask(p, "x" * 60_000, max_tokens=4096)                 # about 24000 estimated tokens
    assert llm.requests == []
    assert conn.execute("SELECT COUNT(*) FROM model_calls").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM transmissions").fetchone()[0] == 0
    assert ask(p, "y" * 9_000).text == "fake reply"           # about 3000 tokens: fits


def test_without_local_settings_the_request_is_unchanged(conn, llm):
    p = make(conn, llm)
    ask(p, "x" * 60_000, max_tokens=4096)
    assert "chat_template_kwargs" not in llm.requests[0]


def test_local_settings_are_refused_on_a_tier_other_than_local(conn, llm):
    with pytest.raises(ValueError, match="tier 'local'"):
        make(conn, llm, tier="default", local_settings=HostSettings())
