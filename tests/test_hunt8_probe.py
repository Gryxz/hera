"""Bug hunt: src/hera/probe.py. Pure functions only; nothing touches ~/.hera."""
import json

import pytest

from hera import probe
from hera.inference.adapters.llamacpp import score_reply


def _body(a: str, b: str, key: str = "prob") -> bytes:
    """A llama.cpp reply whose two candidates carry the given raw JSON numbers."""
    return ('{"completion_probabilities": [{"probs": ['
            f'{{"tok_str": "A", "{key}": {a}}}, {{"tok_str": "B", "{key}": {b}}}]}}]}}').encode()


def test_deeply_nested_reply_is_reported_not_raised():
    body = b"[" * 500_000                      # under the host's 1_000_000 byte reply cap
    rep = probe.local_result(200, body)
    assert rep["ok"] is False and rep["usable_for_score"] is False


@pytest.mark.parametrize("key, a, b", [("prob", "NaN", "NaN"), ("prob", "-1", "7"),
                                       ("logprob", "Infinity", "5")])
def test_impossible_probabilities_are_not_usable_for_score(key, a, b):
    body = _body(a, b, key)
    assert score_reply(200, body, probe.LOCAL_OPTIONS, probe.LOCAL_OPTIONS)[0] is None   # the scorer refuses
    assert probe.local_result(200, body)["usable_for_score"] is False


def test_zero_mass_option_is_not_usable_for_score():
    body = _body("1.0", "0.0")
    assert score_reply(200, body, probe.LOCAL_OPTIONS, probe.LOCAL_OPTIONS) == (None, "option_token_missing")
    assert probe.local_result(200, body)["usable_for_score"] is False
