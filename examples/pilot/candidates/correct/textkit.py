"""textkit: tiny text helpers (invented example project)."""
import re


def word_count(text):
    return len(text.split())


def slugify(text):
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    if not slug:
        raise ValueError("nothing left to make a slug from")
    return slug
