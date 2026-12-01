"""Invisible format characters and look-alike spellings must not split a scanner match (finding 53)."""
import pytest

from hera.privacy.scanners._common import clean, to_text
from hera.privacy.scanners.pii import scan_pii
from hera.privacy.scanners.secrets import scan_secrets
from hera.privacy.scanners.terms import make_term_scanner

# U+200B was already stripped; the rest are other invisible format (Cf) characters.
SPLITTERS = ["​", "⁠", "­", "⁣", "᠎", "‮", "⁦"]


@pytest.mark.parametrize("ch", SPLITTERS)
def test_to_text_strips_invisible_format_characters(ch):
    assert to_text(("glo" + ch + "bex").encode("utf-8")) == "globex"


def test_clean_applies_nfkc():
    assert clean("ＧＬＯＢＥＸ") == "GLOBEX"
    # accents are folded away (NFKD, combining marks dropped) so a trailing accent cannot hide a match
    assert clean("cafe\u0301") == "cafe" and clean("caf\u00e9") == "cafe"


def test_clean_keeps_ordinary_text():
    text = "Hello, world.\n\tTabs and newlines stay. cafe 日本"
    assert clean(text) == text
    assert clean(text.replace("cafe", "café")) == text


@pytest.mark.parametrize("ch", SPLITTERS)
def test_split_aws_key_is_still_caught(ch):
    data = b"AKIA" + ch.encode("utf-8") + b"ABCDEFGHIJKLMNOP"
    assert "secret:aws_access_key" in scan_secrets(data)


@pytest.mark.parametrize("ch", SPLITTERS)
def test_split_email_is_still_caught(ch):
    data = b"jane.doe" + ch.encode("utf-8") + b"@acmecorp.com"
    assert "pii:email" in scan_pii(data)


@pytest.mark.parametrize("text", [
    "globex", "glo​bex", "glo­bex", "glo⁠bex",
    "ＧＬＯＢＥＸ",
])
def test_fuzzy_term_survives_evasion(text):
    scan = make_term_scanner([{"term": "Globex", "match": "fuzzy"}])
    assert scan(text.encode("utf-8")) == ["term:block#0"]


def test_case_insensitive_term_matches_nfd_spelling():
    scan = make_term_scanner([{"term": "Café Rouge", "match": "case_insensitive"}])
    assert scan("café rouge".encode("utf-8")) == ["term:block#0"]
