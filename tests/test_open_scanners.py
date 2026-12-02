"""Open bugs in src/hera/privacy/scanners/ (bug hunt). Each test fails on current code."""
import base64
import time

import pytest

from hera.privacy.scanners import scan_pii, scan_secrets
from hera.privacy.scanners.terms import make_term_scanner

AWS = "AKIAIOSFODNN7EXAMPLQ"


def test_unpadded_base64_secret_is_decoded():
    tok = base64.b64encode(AWS.encode()).rstrip(b"=")
    assert scan_secrets(b"blob: " + tok) != []


def test_base64_layer_strips_zero_width_like_plain_text():
    hidden = ("AKIA​IOSFODNN7EXAMPLQ").encode("utf-8")
    assert scan_secrets(hidden) == ["secret:aws_access_key"]          # plain text: caught
    assert "secret:aws_access_key (decoded)" in scan_secrets(base64.b64encode(hidden))


@pytest.mark.xfail(strict=True, reason="OPEN BUG SCANNERS-3: percent-decoding maps each byte to a Latin-1 char instead of UTF-8, so %E2%80%8B is not a stripped zero-width char")
def test_percent_encoded_utf8_zero_width_inside_secret():
    assert "secret:aws_access_key (decoded)" in scan_secrets(b"k=AKIA%E2%80%8BIOSFODNN7EXAMPLQ")


def test_generic_assignment_regex_is_not_quadratic():
    data = b"token" * 4000                       # 20 KB
    t = time.perf_counter()
    scan_secrets(data)
    assert time.perf_counter() - t < 0.5


@pytest.mark.parametrize("tail", ["12/25", "123"])
def test_card_followed_by_expiry_or_cvv(tail):
    assert "pii:payment_card" in scan_pii(f"card 4111 1111 1111 1111 {tail}".encode())


@pytest.mark.xfail(strict=True, reason="OPEN BUG SCANNERS-6: fuzzy term matching ignores space/./-/_ separators but not newline or tab")
@pytest.mark.parametrize("sep", ["\n", "\t", "\r\n"])
def test_fuzzy_term_split_by_line_break_or_tab(sep):
    scan = make_term_scanner([{"term": "projectx", "match": "fuzzy"}])
    assert scan(b"pro ject x") == ["term:block#0"]
    assert scan(f"pro{sep}jectx".encode()) == ["term:block#0"]


@pytest.mark.parametrize("data", [b"token" * 40000, b"a-" * 100000 + b"token", (b"token" + b" " * 50) * 4000])
def test_generic_assignment_regex_is_linear_on_hostile_runs(data):
    t = time.perf_counter()
    scan_secrets(data)
    assert time.perf_counter() - t < 2.0
