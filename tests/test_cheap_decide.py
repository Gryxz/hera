"""Regression tests for bugs found in decisions.py, decide/core.py and modelpolicy.py (cheap sweep 2)."""
from __future__ import annotations

import pytest

from hera import decisions as D
from hera import modelpolicy as M
from hera.decide import core
from hera.interfaces import Advice


def test_shadow_consult_nested_abstain_reason_is_capped():
    advice = Advice(probs={}, abstain=True, abstain_reason="x" * 5000)
    consult = core.Consult("b", advice, None, "abstain")
    plain = D._advice_plain(consult)
    assert len(plain["advice"]["abstain_reason"]) <= D.ABSTAIN_REASON_CAP


def test_state_with_non_string_keys_is_refused():
    with pytest.raises((TypeError, ValueError)):
        core.state_bytes({1: "a"})
    with pytest.raises((TypeError, ValueError)):
        core.state_bytes({"a": {True: 1}})


def test_lock_digest_with_trailing_newline_is_refused():
    bad = "sha256:" + "a" * 64 + "\n"
    data = {"version": 1, "models": {bad: {"name": "m.gguf", "format": "gguf", "size": 1}}}
    with pytest.raises(M.ModelRefused):
        M._validate_lock(data)
