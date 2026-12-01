"""Final review: [local_model] settings for a hostless local provider, local timeouts, and the
config snapshot's per-provider timeout_s."""
from __future__ import annotations

import pytest

from hera import config
from hera.agent import loop
from hera.config import Budget, Config, ProviderSpec, TierPrice
from hera.ledger import Ledger
from hera.privacy.gateway import Gateway
from hera.privacy.grants import GrantStore
from hera.privacy.labels import LabelStore
from hera.providers import build_providers
from hera.providers.base import Message, ProviderError

PRICES = {"default": TierPrice(2.0, 10.0), "local": TierPrice(0.0, 0.0)}
LOCAL = dict(kind="openai_compat", url="http://127.0.0.1:9/v1/chat/completions", model="m", local=True,
             tier="local")


def cfg(local_model=None, **specs) -> Config:
    return Config(Budget(), PRICES, "", {}, dict(local_model or {}),
                  {n: ProviderSpec(name=n, **s) for n, s in specs.items()})


@pytest.fixture
def parts(conn):
    return Gateway(conn, LabelStore(conn), GrantStore(conn), {}), Ledger(conn, Budget(), PRICES)


def _sent_or_refused(provider, monkeypatch):
    """Call complete() with a 30 KB prompt; return "sent" if it reached the shared flow, else the
    ProviderError kind."""
    from hera.providers.base import BaseProvider
    monkeypatch.setattr(BaseProvider, "complete", lambda self, *a, **kw: "sent")
    try:
        return provider.complete([Message("user", "u1", b"x" * 30000)], max_tokens=4096)
    except ProviderError as e:
        return e.kind


def test_thinking_alone_does_not_cap_a_hostless_local_context(parts, monkeypatch):
    gw, ledger = parts
    got = build_providers(cfg({"enable_thinking": True}, lm=dict(LOCAL)), gw, ledger, {})
    assert got["lm"].local_settings is not None and got["lm"].local_settings.enable_thinking is True
    assert _sent_or_refused(got["lm"], monkeypatch) == "sent"


def test_an_explicit_context_limit_still_applies_without_a_host(parts, monkeypatch):
    gw, ledger = parts
    got = build_providers(cfg({"max_context_tokens": 12000}, lm=dict(LOCAL)), gw, ledger, {})
    assert _sent_or_refused(got["lm"], monkeypatch) == "context_length"


def test_hosted_model_settings_do_not_reach_a_local_provider_on_another_port(parts):
    gw, ledger = parts
    got = build_providers(cfg({"command": ["srv"], "port": 8091, "max_context_tokens": 4000},
                              hosted=dict(LOCAL, url="http://127.0.0.1:8091/v1/chat/completions"),
                              other=dict(LOCAL, url="http://127.0.0.1:8093/v1/chat/completions")),
                          gw, ledger, {})
    assert got["hosted"].host is not None
    assert got["other"].host is None and got["other"].local_settings is None


def test_a_local_destination_on_a_non_local_tier_is_refused_at_build(parts):
    # finding 2 (refuted): local=true must go with tier "local", so 600 s and no-resend always coincide
    gw, ledger = parts
    got = build_providers(cfg(None, lm=dict(LOCAL, tier="default")), gw, ledger, {})
    assert "lm" not in got and "lm" in got.absent


def test_snapshot_records_the_provider_timeout():
    a = config.snapshot_bytes(cfg(None, lm=dict(LOCAL, timeout_s=30.0)))
    b = config.snapshot_bytes(cfg(None, lm=dict(LOCAL)))
    assert a != b
    assert config.snapshot_dict(cfg(None, lm=dict(LOCAL, timeout_s=30.0)))["providers"]["lm"]["timeout_s"] == 30.0
