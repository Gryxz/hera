"""Open bugs in src/hera/inference/ (job spec parsing, adapters). Invented data only.

Each test is marked xfail(strict=True) with an "OPEN BUG INFERENCE-<n>" reason: it fails on the current
code and must start passing (and have its marker removed) when the bug is fixed."""
from __future__ import annotations

import json

import pytest

from hera.inference.adapters.llamacpp import score_reply


@pytest.mark.xfail(strict=True, reason="OPEN BUG INFERENCE-2: llamacpp _masses calls math.isfinite on a huge JSON "
                                       "int prob/logprob -> OverflowError escapes score_reply instead of abstaining")
@pytest.mark.parametrize("field,value", [("prob", 10 ** 400), ("logprob", -10 ** 400)])
def test_score_reply_huge_int_probability_abstains(field, value):
    body = json.dumps({"completion_probabilities": [{"probs": [
        {"tok_str": "A", field: value}, {"tok_str": "B", "prob": 0.5}]}]}).encode()
    ppm, reason = score_reply(200, body, ["x", "y"], ["x", "y"])
    assert ppm is None and reason == "no_token_probs"


@pytest.mark.xfail(strict=True, reason="OPEN BUG INFERENCE-3: score_reply catches only ValueError from json.loads; "
                                       "a deeply nested host reply raises RecursionError instead of abstaining")
def test_score_reply_deeply_nested_body_abstains():
    d = 100_000
    ppm, reason = score_reply(200, ("[" * d + "]" * d).encode(), ["x", "y"], ["x", "y"])
    assert ppm is None and reason == "no_token_probs"
