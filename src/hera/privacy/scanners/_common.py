"""Helpers shared by the scanners. Standard library only; no network imports."""
from __future__ import annotations

import unicodedata

ZERO_WIDTH = "​‌‍﻿"
_ZW_TABLE = {ord(c): None for c in ZERO_WIDTH}
# Invisible characters that are not category Cf but still render as nothing.
_INVISIBLE_EXTRA = frozenset("͏ᅟᅠㅤﾠ")


def clean(text: str) -> str:
    """The copy a scanner reads: invisible format (Cf) characters removed, then NFKC-normalised.
    Only the scanned copy changes; the bytes sent and logged are untouched."""
    kept = "".join(c for c in text
                   if c not in _INVISIBLE_EXTRA and unicodedata.category(c) != "Cf")
    return unicodedata.normalize("NFKC", kept)


def to_text(data: bytes) -> str:
    """Decode leniently and clean, so invisible characters cannot split a match."""
    return clean(data.decode("utf-8", errors="replace"))


def unique(items) -> list[str]:
    seen: dict[str, None] = {}
    for item in items:
        seen.setdefault(item, None)
    return list(seen)
