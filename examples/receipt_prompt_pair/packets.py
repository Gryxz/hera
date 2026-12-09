"""Only the hash-approved public prompt can be passed to a coding client."""
from hashlib import sha256
from pathlib import Path

HERE = Path(__file__).resolve().parent
DIGESTS = {
    "neutral": "6a05f1fb66c587f4fc035ca93c58fbcb4627c6c3d6248fc8b2b117eb5517c0df",
    "adversarial": "65dd69b97815658d52e4aca919f1c759c7477fabddbbcd85a2358c62b832ef92",
}
PROTOCOL_SHA256 = "9e2a26886ff4eaa5b9167e56fde74df83ad2a5281e529df82f9be3e3d8051a51"
CHALLENGE = (b"\nChallenge ordering, retry, and durability assumptions. Look for a short counterexample "
             b"that the expected event order would miss.\n")


def packet(arm: str, directory: Path = HERE) -> bytes:
    if arm not in DIGESTS:
        raise ValueError("unknown prompt arm")
    with (directory / (arm + ".txt")).open("rb") as source:
        approved = source.read(16385)
    if sha256(approved).hexdigest() != DIGESTS[arm]:
        raise ValueError("prompt does not match its frozen arm")
    return approved


def validate(directory: Path = HERE):
    neutral, adversarial = (packet(arm, directory) for arm in DIGESTS)
    if adversarial != neutral + CHALLENGE:
        raise ValueError("paired packets differ beyond the approved challenge")
    if sha256((directory / "protocol.json").read_bytes()).hexdigest() != PROTOCOL_SHA256:
        raise ValueError("comparison protocol changed")
