"""Session B bug 33: a prompt the local model's context limit refuses before sending must say so in
its error kind ("context_length"), so the agent loop can report it as a context budget problem and
not as a provider failure. The refusal itself is unchanged: nothing is sent, nothing is recorded."""
from __future__ import annotations

import contextlib
from types import SimpleNamespace

import pytest

from hera.modelhost import HostSettings
from hera.providers.base import ProviderError
from hera.providers.dialects import ERROR_KINDS
from test_sessiona_5 import ask, llm, make  # noqa: F401  (llm is a fixture)


class FakeHost:
    """Just enough of a ModelHost: settings, and a lease with a small context cap."""
    def __init__(self, cap: int):
        self.settings = HostSettings(max_context_tokens=12000)
        self.cap = cap

    @contextlib.contextmanager
    def lease(self):
        yield SimpleNamespace(context_cap=self.cap)


def nothing_sent(conn, llm):
    assert llm.requests == []
    assert conn.execute("SELECT COUNT(*) FROM model_calls").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM transmissions").fetchone()[0] == 0


def test_the_context_limit_refusal_without_a_host_has_kind_context_length(conn, llm):
    p = make(conn, llm, local_settings=HostSettings(max_context_tokens=12000))
    with pytest.raises(ProviderError, match="context limit") as e:
        ask(p, "x" * 60_000, max_tokens=4096)
    assert e.value.kind == "context_length" and e.value.kind in ERROR_KINDS
    assert e.value.status is None
    nothing_sent(conn, llm)


def test_the_context_limit_refusal_with_a_host_has_kind_context_length(conn, llm):
    p = make(conn, llm, host=FakeHost(cap=12000))
    with pytest.raises(ProviderError, match="context limit") as e:
        ask(p, "x" * 60_000, max_tokens=4096)
    assert e.value.kind == "context_length"
    nothing_sent(conn, llm)


def test_the_lease_cap_refusal_has_kind_context_length(conn, llm):
    p = make(conn, llm, host=FakeHost(cap=3000))
    with pytest.raises(ProviderError, match="does not fit") as e:
        ask(p, "x" * 12_000)                                    # about 4000 estimated tokens
    assert e.value.kind == "context_length"
    nothing_sent(conn, llm)
    assert ask(p, "y" * 6_000).text == "fake reply"             # about 2000 tokens: fits


def test_a_host_failure_is_not_called_a_context_problem(conn, llm):
    from hera.modelhost import HostError

    class DownHost(FakeHost):
        @contextlib.contextmanager
        def lease(self):
            raise HostError("not running")
            yield
    p = make(conn, llm, host=DownHost(cap=12000))
    with pytest.raises(ProviderError, match="not available") as e:
        ask(p)
    assert e.value.kind != "context_length"
