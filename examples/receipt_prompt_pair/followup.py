"""Pinned public packets for the Claude-only reply-format follow-up."""
from hashlib import sha256

from . import packets

HERE = packets.HERE / "format_followup"
DIGESTS = {
    "neutral": "dcb37b02d7d54793548684b2bf5029c12a8ed42270a0a98fa6f829fd1e58906d",
    "adversarial": "b9e9d802e226cc2a172325da1d8a595e5ead375bb119dfeac177c5e1257f0afe",
}
PROTOCOL_SHA256 = "af3b50f63d3447f800b78aebf67447c45cb6b6bde549a55804b45fefe966f9f6"
RULE = (b"\nOutput format: raw JSON only. The first character must be { and the last character must be }. "
        b"Omit Markdown fences, headings, and commentary.\n")


def packet(arm: str) -> bytes:
    with (HERE / (arm + ".txt")).open("rb") as source:
        data = source.read(16385)
    original = packets.packet(arm)
    first, rest = original.split(b"\n", 1)
    if sha256(data).hexdigest() != DIGESTS[arm] or data != first + b"\n" + RULE + rest:
        raise ValueError("unapproved format follow-up packet")
    return data


def validate():
    packets.validate()
    for arm in DIGESTS:
        packet(arm)
    if sha256((HERE / "protocol.json").read_bytes()).hexdigest() != PROTOCOL_SHA256:
        raise ValueError("format follow-up protocol changed")
