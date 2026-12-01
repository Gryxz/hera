"""Helpers shared by the scanners. Standard library only; no network imports."""
from __future__ import annotations

import unicodedata

ZERO_WIDTH = "​‌‍﻿"
_ZW_TABLE = {ord(c): None for c in ZERO_WIDTH}
# Unicode Default_Ignorable_Code_Point ranges (they render as nothing). unicodedata has no
# DI property, so the ranges are listed here; category Cf is dropped as well.
_IGNORABLE_RANGES = (
    (0x00AD, 0x00AD), (0x034F, 0x034F), (0x061C, 0x061C), (0x115F, 0x1160),
    (0x17B4, 0x17B5), (0x180B, 0x180F), (0x200B, 0x200F), (0x202A, 0x202E),
    (0x2060, 0x206F), (0x3164, 0x3164), (0xFE00, 0xFE0F), (0xFEFF, 0xFEFF),
    (0xFFA0, 0xFFA0), (0xFFF0, 0xFFF8), (0x1BCA0, 0x1BCA3), (0x1D173, 0x1D17A),
    (0xE0000, 0xE0FFF),
)


def _ignorable(c: str) -> bool:
    o = ord(c)
    if unicodedata.category(c) == "Cf":
        return True
    return any(lo <= o <= hi for lo, hi in _IGNORABLE_RANGES)


def clean(text: str) -> str:
    """The copy a scanner reads: invisible characters removed, accents folded away, then
    NFKC-normalised. Combining marks are dropped (NFKD, strip Mn/Me) so an accent added after
    a key or term cannot compose it into a different letter and hide the match.
    Only the scanned copy changes; the bytes sent and logged are untouched."""
    kept = "".join(c for c in text if not _ignorable(c))
    folded = "".join(c for c in unicodedata.normalize("NFKD", kept)
                     if unicodedata.category(c) not in ("Mn", "Me"))
    return unicodedata.normalize("NFKC", folded)


def to_text(data: bytes) -> str:
    """Decode leniently and clean, so invisible characters cannot split a match."""
    return clean(data.decode("utf-8", errors="replace"))


def unique(items) -> list[str]:
    seen: dict[str, None] = {}
    for item in items:
        seen.setdefault(item, None)
    return list(seen)
