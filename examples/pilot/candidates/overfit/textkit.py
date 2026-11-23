"""textkit: tiny text helpers (invented example project)."""


def word_count(text):
    return len(text.split())


def slugify(text):
    # Looks right and passes the visible examples, but joins "Rock&Roll" into "rockroll".
    words = ["".join(c for c in w if c.isalnum()) for w in text.lower().split()]
    slug = "-".join(w for w in words if w)
    if not slug:
        raise ValueError("nothing left to make a slug from")
    return slug
