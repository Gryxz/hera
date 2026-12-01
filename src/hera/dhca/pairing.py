"""Pairing a worker with a coordinator (unit R9.3; docs/TWO-MACHINES.md section 9). Pure logic only.

The flow, in short:
- On the worker, `hera worker pair` makes the worker's own key and certificate once (they never leave
  it), writes an *arm file* (the SHA-256 of a fresh one-time code, an expiry, the worker certificate's
  fingerprint) that the running worker listener picks up, and prints ONE line to paste:
  `hera-pair:1 address=HOST:PORT fingerprint=<64 hex> code=XXXX-XXXX-XXXX-XXXX`.
- On the coordinator, `hera pair NAME '<line>'` parses the line strictly, connects through the
  gateway's worker path with the pasted fingerprint as the pin (so the worker's certificate is
  checked right after the TLS handshake, before any request byte), then sends one pair message: the
  code and the coordinator's PUBLIC certificate. The worker checks the code, pins that certificate,
  burns the code and leaves pairing mode. The coordinator then writes the `workers` row.

The code is 80 random bits from `secrets`, as 16 Crockford base32 characters in four groups. It dies
after `TTL_S` seconds, after `MAX_TRIES` wrong codes, or on first success (`PairingState`). The worker
keeps only its SHA-256 and compares in constant time.

No clock is read here (callers pass `now`), no network, no file access. Standard library only. This
module is imported by the worker listener (`hera/worker/server.py`), so it imports nothing from
`hera.privacy.gateway`: the gateway keeps its own copy of the message rules it needs for its typed
scan view (`gateway.pair_scan_copy`), pinned to these by tests/test_pairing.py.
"""
from __future__ import annotations

import base64
import binascii
import dataclasses
import hashlib
import hmac
import ipaddress
import json
import re
import secrets
from typing import Callable

LINE_TAG = "hera-pair:1"
PAIR_KIND = "pair"
PAIR_REPLY_KIND = "pair/reply"
VERSION = 1
TTL_S = 600                         # the code lives 10 minutes
MAX_TRIES = 3                       # wrong codes before lockout
CODE_BITS = 80
CODE_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"   # Crockford base32: no I, L, O, U
CODE_RE = re.compile(r"[0-9A-HJKMNP-TV-Z]{4}(?:-[0-9A-HJKMNP-TV-Z]{4}){3}", re.ASCII)
MAX_PAIR_BYTES = 8192               # the whole pair request on the wire (a P-256 certificate is ~0.6 KiB)
MAX_CERT_DER = 4096
MAX_ARM_BYTES = 4096
DHCA_PATH = "/v1/dhca"              # the worker listener's default path (hera/worker/server.py DEFAULT_PATH)
DEFAULT_PORT = 8443
PLACEHOLDER_HOST = "REPLACE-WITH-WORKER-ADDRESS"
REPLY_STATUSES = ("paired", "wrong_code", "locked", "expired", "closed", "failed")

_HEX64 = re.compile(r"[0-9a-f]{64}", re.ASCII)
_HEX_NUM = re.compile(r"0x[0-9a-f]*", re.ASCII)
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.ASCII)
_PEM = re.compile(r"-----BEGIN CERTIFICATE-----\n((?:[A-Za-z0-9+/]{64}\n)*[A-Za-z0-9+/=]{1,64}\n)"
                  r"-----END CERTIFICATE-----\n", re.ASCII)


class PairingError(ValueError):
    """Something the owner can act on, in plain words. Never contains the code."""


# ================================================================ the one-time code

def new_code(token_bytes: Callable[[int], bytes] = secrets.token_bytes) -> str:
    """A fresh code: 80 random bits as `XXXX-XXXX-XXXX-XXXX` (Crockford base32)."""
    n = int.from_bytes(token_bytes(CODE_BITS // 8), "big")
    chars = [CODE_ALPHABET[(n >> (5 * i)) & 31] for i in range(CODE_BITS // 5 - 1, -1, -1)]
    return "-".join("".join(chars[i:i + 4]) for i in range(0, 16, 4))


def check_code(text: object) -> str:
    """The code exactly as printed (upper case accepted in lower case too), else PairingError."""
    if not isinstance(text, str) or len(text) != 19:
        raise PairingError("the code must look like XXXX-XXXX-XXXX-XXXX")
    code = text.upper()
    if CODE_RE.fullmatch(code) is None:
        raise PairingError("the code must look like XXXX-XXXX-XXXX-XXXX")
    return code


def code_hash(code: str) -> str:
    """What the worker keeps instead of the code: SHA-256 of the checked code, 64 hex."""
    return hashlib.sha256(check_code(code).encode("ascii")).hexdigest()


# ================================================================ the pasted line

@dataclasses.dataclass(frozen=True)
class PairLine:
    host: str
    port: int
    fingerprint: str
    code: str = dataclasses.field(repr=False)

    @property
    def url(self) -> str:
        return f"https://{self.host}:{self.port}{DHCA_PATH}"


def check_host(host: object) -> str:
    """A worker address: a DNS name (such as a Tailscale MagicDNS name) or an IPv4 literal, in
    lower case. Never loopback, `localhost`, unspecified or multicast, never the placeholder."""
    if not isinstance(host, str) or not host or len(host) > 253:
        raise PairingError("the address must be the worker's name or IPv4 address")
    h = host.lower()
    if h == PLACEHOLDER_HOST.lower():
        raise PairingError(f"replace {PLACEHOLDER_HOST} with the worker's address (its Tailscale name)")
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        ip = None
    if ip is not None:
        if ip.version != 4:
            raise PairingError("the address must be a name or an IPv4 address")
        if ip.is_loopback or ip.is_unspecified or ip.is_multicast or ip in ipaddress.ip_network("0.0.0.0/8"):
            raise PairingError("that address points at this same computer (loopback); "
                               "use the worker's Tailscale name or 100.x.y.z address")
        return h
    labels = h.split(".")
    # A last label that is decimal or `0x` hex makes the resolver read the whole name as an IPv4
    # number (inet_aton: `0x7f000001`, `127.0.0.0x1` are 127.0.0.1), so it is never a name.
    if (not all(_LABEL.fullmatch(lab) for lab in labels) or labels[-1].isdigit()
            or _HEX_NUM.fullmatch(labels[-1])):
        raise PairingError("the address must be the worker's name or IPv4 address")
    if h == "localhost" or h.endswith(".localhost"):
        raise PairingError("that address points at this same computer (loopback); "
                           "use the worker's Tailscale name or 100.x.y.z address")
    return h


def check_port(port: object) -> int:
    if type(port) is not int or not 1 <= port <= 65535:
        raise PairingError("the port must be a number from 1 to 65535")
    return port


def format_line(host: str, port: int, fingerprint: str, code: str) -> str:
    """The one line `hera worker pair` prints. `host` may be PLACEHOLDER_HOST (the owner must edit
    it); anything else must pass `check_host`."""
    if host != PLACEHOLDER_HOST:
        host = check_host(host)
    if not isinstance(fingerprint, str) or _HEX64.fullmatch(fingerprint) is None:
        raise PairingError("the fingerprint must be 64 lower-case hex")
    return f"{LINE_TAG} address={host}:{check_port(port)} fingerprint={fingerprint} code={check_code(code)}"


def parse_line(text: object) -> PairLine:
    """Parse a pasted line strictly: the tag, then `address=HOST:PORT`, `fingerprint=<64 hex>` and
    `code=XXXX-XXXX-XXXX-XXXX`, in that order, separated by single spaces. Surrounding white space
    is ignored; nothing else is accepted. The error never repeats the code."""
    if not isinstance(text, str) or len(text) > 512:
        raise PairingError("that is not a pairing line from `hera worker pair`")
    parts = text.strip().split(" ")
    if len(parts) != 4 or parts[0] != LINE_TAG:
        raise PairingError("that is not a pairing line from `hera worker pair` (copy the whole line, "
                           f"starting {LINE_TAG})")
    keys = ("address=", "fingerprint=", "code=")
    if not all(p.startswith(k) for p, k in zip(parts[1:], keys)):
        raise PairingError("the pairing line must have address=, fingerprint= and code=, in that order")
    address, fp, code = (p[len(k):] for p, k in zip(parts[1:], keys))
    host, sep, port_text = address.rpartition(":")
    if (not sep or not port_text.isascii() or not port_text.isdigit() or len(port_text) > 5
            or port_text.startswith("0")):
        raise PairingError("the address must be HOST:PORT, for example my-pc.tailnet.ts.net:8443")
    host = check_host(host)
    port = check_port(int(port_text))
    if _HEX64.fullmatch(fp) is None:
        raise PairingError("the fingerprint must be 64 lower-case hex characters")
    return PairLine(host, port, fp, check_code(code))


# ================================================================ the arm file (worker machine only)

def encode_arm(code_hash_hex: str, expires_at: float, fingerprint: str) -> bytes:
    """What `hera worker pair` writes for the listener: no code, only its hash."""
    if _HEX64.fullmatch(code_hash_hex or "") is None or _HEX64.fullmatch(fingerprint or "") is None:
        raise PairingError("bad arm file fields")
    if isinstance(expires_at, bool) or not isinstance(expires_at, (int, float)) or expires_at != expires_at:
        raise PairingError("bad arm file fields")
    return _canonical({"code_sha256": code_hash_hex, "expires_at": int(expires_at),
                       "kind": "pair-arm", "v": VERSION, "worker_fingerprint": fingerprint})


def decode_arm(data: bytes, now: float) -> tuple[str, int, str]:
    """(code_sha256, expires_at, worker_fingerprint) from an arm file, else PairingError. Refuses
    an expired one and one that claims to live longer than TTL_S from `now` (plus 60 s of slack)."""
    if type(data) is not bytes or len(data) > MAX_ARM_BYTES:
        raise PairingError("the pairing file is not one `hera worker pair` wrote")
    obj = _strict_json(data, {"code_sha256", "expires_at", "kind", "v", "worker_fingerprint"})
    if (obj is None or obj["kind"] != "pair-arm" or type(obj["v"]) is not int or obj["v"] != VERSION
            or type(obj["expires_at"]) is not int):
        raise PairingError("the pairing file is not one `hera worker pair` wrote")
    for k in ("code_sha256", "worker_fingerprint"):
        if type(obj[k]) is not str or _HEX64.fullmatch(obj[k]) is None:
            raise PairingError("the pairing file is not one `hera worker pair` wrote")
    if obj["expires_at"] <= now:
        raise PairingError("the pairing code in the file has already expired; run `hera worker pair` again")
    if obj["expires_at"] > now + TTL_S + 60:
        raise PairingError("the pairing file claims a code that lives longer than 10 minutes")
    return obj["code_sha256"], obj["expires_at"], obj["worker_fingerprint"]


# ================================================================ the code's life on the worker

class PairingState:
    """One armed code on the worker. `attempt(code, now)` returns one of:
    "paired" (right code: the state is burned), "wrong_code" (a try is used), "locked" (that was
    the last wrong try, or tries were already used up), "expired", "closed" (already used).
    Comparison is constant time over SHA-256 values. Pure: `now` is passed in."""

    def __init__(self, code_sha256: str, expires_at: float, *, tries: int = MAX_TRIES) -> None:
        if _HEX64.fullmatch(code_sha256 or "") is None:
            raise ValueError("code_sha256 must be 64 lower-case hex")
        self._hash = code_sha256
        self.expires_at = expires_at
        self.tries_left = tries
        self.ended: str | None = None        # "paired", "locked" or "expired" once it is over

    def is_open(self, now: float) -> bool:
        if self.ended is None and now >= self.expires_at:
            self.ended = "expired"
        return self.ended is None

    def attempt(self, code: str, now: float) -> str:
        if not self.is_open(now):
            return {"paired": "closed"}.get(self.ended, self.ended)
        try:
            candidate = hashlib.sha256(check_code(code).encode("ascii")).hexdigest()
        except PairingError:
            candidate = "0" * 64                # a malformed code is a wrong one, compared all the same
        if hmac.compare_digest(candidate, self._hash):
            self.ended = "paired"
            return "paired"
        self.tries_left -= 1
        if self.tries_left <= 0:
            self.ended = "locked"
            return "locked"
        return "wrong_code"


# ================================================================ the pair message

def cert_der(pem: object) -> bytes:
    """The DER of exactly one PEM certificate (64-column base64, LF line ends, nothing before or
    after), shaped like an X.509 certificate (a SEQUENCE of a SEQUENCE, a SEQUENCE and a BIT
    STRING, nothing left over), at most MAX_CERT_DER bytes. Refuses anything else, so a private key
    or any other PEM block can never be taken for it."""
    m = _PEM.fullmatch(pem) if isinstance(pem, str) and len(pem) <= 2 * MAX_CERT_DER else None
    if m is None:
        raise PairingError("not exactly one PEM certificate")
    body = m.group(1).replace("\n", "")
    try:
        der = base64.b64decode(body, validate=True)
    except (binascii.Error, ValueError):
        raise PairingError("not exactly one PEM certificate") from None
    if base64.b64encode(der).decode("ascii") != body:     # the one canonical spelling only
        raise PairingError("not exactly one PEM certificate")
    if not der or len(der) > MAX_CERT_DER or not _certificate_shape(der):
        raise PairingError("not an X.509 certificate")
    return der


def _tlv(data: bytes, i: int) -> tuple[int, int, int]:
    """(tag, content start, content end) of the DER element at `i`; ValueError if malformed."""
    if i + 2 > len(data):
        raise ValueError("short")
    tag, n = data[i], data[i + 1]
    if tag & 0x1F == 0x1F:
        raise ValueError("high tag")
    i += 2
    if n & 0x80:
        k = n & 0x7F
        if not 1 <= k <= 2 or i + k > len(data):
            raise ValueError("length")
        n = int.from_bytes(data[i:i + k], "big")
        if n < 0x80 or (k == 2 and n < 0x100):
            raise ValueError("non-minimal length")
        i += k
    if i + n > len(data):
        raise ValueError("short")
    return tag, i, i + n


def _certificate_shape(der: bytes) -> bool:
    try:
        tag, s, e = _tlv(der, 0)
        if tag != 0x30 or e != len(der):
            return False
        want = (0x30, 0x30, 0x03)
        i = s
        for t in want:
            got, _, i = _tlv(der, i)
            if got != t:
                return False
        return i == e
    except ValueError:
        return False


def encode_pair_request(code: str, cert_pem: str) -> bytes:
    """The pair message header (canonical JSON): the code and the coordinator's public certificate."""
    cert_der(cert_pem)
    return _canonical({"cert": cert_pem, "code": check_code(code), "kind": PAIR_KIND, "v": VERSION})


def envelope(segments) -> bytes:
    """`Gateway.send(envelope=…)` for the pair message: its one segment, then LF (no body)."""
    segs = list(segments)
    if len(segs) != 1:
        raise PairingError("a pair request has exactly one segment")
    return segs[0].data + b"\n"


def decode_pair_request(body: bytes) -> tuple[str, str, bytes]:
    """(code, certificate PEM, certificate DER) from the wire body `header + LF`, else PairingError.
    Strict: canonical JSON, exactly the four keys, nothing after the LF, at most MAX_PAIR_BYTES."""
    if type(body) is not bytes or len(body) > MAX_PAIR_BYTES or not body.endswith(b"\n"):
        raise PairingError("not a pair request")
    obj = _strict_json(body[:-1], {"cert", "code", "kind", "v"})
    if obj is None or obj["kind"] != PAIR_KIND or type(obj["v"]) is not int or obj["v"] != VERSION:
        raise PairingError("not a pair request")
    code = check_code(obj["code"]) if type(obj["code"]) is str else None
    if code is None or code != obj["code"]:
        raise PairingError("not a pair request")
    return code, obj["cert"], cert_der(obj["cert"])


def encode_pair_reply(status: str) -> bytes:
    if status not in REPLY_STATUSES:
        raise ValueError("unknown pair reply status")
    return _canonical({"kind": PAIR_REPLY_KIND, "status": status, "v": VERSION})


def decode_pair_reply(data: bytes) -> str:
    if type(data) is not bytes or len(data) > 256:
        raise PairingError("the worker's answer was not understood")
    obj = _strict_json(data, {"kind", "status", "v"})
    if (obj is None or obj["kind"] != PAIR_REPLY_KIND or type(obj["v"]) is not int or obj["v"] != VERSION
            or obj["status"] not in REPLY_STATUSES):
        raise PairingError("the worker's answer was not understood")
    return obj["status"]


# ================================================================ canonical JSON

def _canonical(obj: dict) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                      allow_nan=False).encode("ascii")


def _strict_json(data: bytes, keys: set[str]) -> dict | None:
    """The object if `data` is canonical JSON of an object with exactly `keys`, else None."""
    def no_dupes(pairs):
        out = {}
        for k, v in pairs:
            if k in out:
                raise ValueError("duplicate key")
            out[k] = v
        return out

    def refuse(_v):
        raise ValueError("number form")
    try:
        obj = json.loads(data.decode("ascii"), object_pairs_hook=no_dupes, parse_float=refuse,
                         parse_constant=refuse)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    if type(obj) is not dict or set(obj) != keys:
        return None
    try:
        if _canonical(obj) != data:
            return None
    except (TypeError, ValueError):
        return None
    return obj
