"""A provider named ``strong`` takes the strong role only when its tier is ``strong``.

The strong-tier share cap and strong prices go by tier, so a ``[providers.strong]`` left at the
default tier must not get the diagnosis and escalation calls (that would skip the cap)."""
from types import SimpleNamespace

from hera.agent.orchestrator import DEFAULT, STRONG, select_roles


def _p(tier):
    return SimpleNamespace(tier=tier)


def test_strong_name_with_default_tier_does_not_take_strong_role():
    providers = {"default": _p("default"), "strong": _p("default")}
    roles = select_roles(providers)
    assert STRONG not in roles
    assert roles[DEFAULT] is providers["default"]


def test_strong_role_falls_back_to_a_strong_tier_provider():
    providers = {"default": _p("default"), "strong": _p("default"), "big": _p("strong")}
    assert select_roles(providers)[STRONG] is providers["big"]


def test_strong_name_with_strong_tier_still_wins():
    providers = {"default": _p("default"), "a": _p("strong"), "strong": _p("strong")}
    assert select_roles(providers)[STRONG] is providers["strong"]
