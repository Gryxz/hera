"""Write the test vectors of the Rust crates `hera-netcheck` and `hera-http1` (DR-RUST-2 4.6, R2).

The Python reference is the specification: every expected value in the vector files is computed
here by running the Python code, never typed by hand.

- `tests/vectors/netcheck/addresses.json`: `is_global_address`, `is_local_address`, `_ipv4_form`
  of `hera.privacy.gateway`, and what `ipaddress.ip_address` and its properties say.
- `tests/vectors/netcheck/urls.json`: `is_loopback_url`, `tool_url_problem`, `worker_url_problem`
  (reason strings included).
- `tests/vectors/netcheck/netloc_nfkc.json`: the characters for which `urllib.parse.urlsplit`
  refuses a netloc after NFKC normalisation (`_checknetloc`). The Rust crate holds this table.
- `tests/vectors/http1/responses.json`: what `http.client.HTTPResponse` makes of raw response
  bytes, read the way the gateway reads them: `read(cap + 1)` for tool and worker calls and
  `read()` for model calls (through urllib).

There are no request vectors, on purpose: `hera-http1` writes requests in one fixed format that
its own documentation specifies (`write_request`), and its unit tests check those exact bytes.
http.client's request side has more freedom than the gateway uses, so it is not the reference.

Usage, from the repository root, with Python 3.13 (the vectors were made with 3.13.18, `MADE_WITH`):

    PYTHONPATH=src python tests/gen_native_vectors.py           # rewrite the vector files
    PYTHONPATH=src python tests/gen_native_vectors.py --check   # exit 1 if a file is not current

Then run `cargo test -p hera-netcheck -p hera-http1 --locked` in `rust/`.

Patch releases of 3.13 can change what these files hold (for example the `ipaddress` tables, or
the bounds `http.client` puts on interim responses and trailers), so `--check` under another patch
release reports a stale file with both version numbers. The patch version itself is kept out of
the vector files.

Byte strings (`_pack`): a byte string is stored as a JSON string with one character per byte,
character U+00NN for byte 0xNN (ISO-8859-1), written with `ensure_ascii`, so bytes 0x00-0x1F and
0x7F-0xFF appear as `\\u00NN` escapes and the files stay ASCII and readable. A byte string that
holds a run of 32 or more equal bytes is instead a JSON list whose items are, in order, such
strings and `[character, count]` pairs, each pair standing for `count` copies of the one-byte
`character`; concatenating the items gives the bytes. Header names and values use the same form,
because http.client decodes them as ISO-8859-1.

Every file is a list with one case per line, so a change shows up as a small diff. Random cases
use fixed seeds, so two runs write identical files.
"""
from __future__ import annotations

import argparse
import io
import ipaddress
import json
import platform
import random
import sys
import unicodedata
from http import client as http_client
from pathlib import Path
from typing import Any

from hera.privacy.gateway import (
    _ipv4_form,
    is_global_address,
    is_local_address,
    is_loopback_url,
    tool_url_problem,
    worker_url_problem,
)

PYTHON = "3.13"
# The exact release the committed files were made with. Kept out of the files themselves.
MADE_WITH = "3.13.18"
# http.client reads Content-Length with int(), which refuses more decimal digits than this limit
# (CPython's default, which the gateway runs with). Pinned so the environment cannot change it.
INT_MAX_STR_DIGITS = 4300
ROOT = Path(__file__).resolve().parent / "vectors"
# The gateway's caps are far larger; a small cap makes truncation easy to exercise.
CAPS = (0, 7, 1_000_000)


# -- addresses -------------------------------------------------------------------------------

def _private(owner: object, name: str) -> Any:
    """`owner.name`, a private attribute of `ipaddress`; its absence ends the run, naming it."""
    try:
        return getattr(owner, name)
    except AttributeError:
        raise SystemExit(f"ipaddress has no {getattr(owner, '__name__', owner)}.{name} in Python "
                         f"{platform.python_version()}: update _boundaries()") from None


def _boundaries() -> list[str]:
    """First, last, and the neighbours just outside, of every network ipaddress classifies with."""
    v4 = _private(ipaddress, "_IPv4Constants")
    v6 = _private(ipaddress, "_IPv6Constants")
    nets = [_private(v4, "_linklocal_network"), _private(v4, "_loopback_network"),
            _private(v4, "_multicast_network"), _private(v4, "_public_network"),
            _private(v4, "_reserved_network"), ipaddress.ip_network("0.0.0.0/8"),
            *_private(v4, "_private_networks"), *_private(v4, "_private_networks_exceptions"),
            _private(v6, "_linklocal_network"), _private(v6, "_multicast_network"),
            _private(v6, "_sitelocal_network"),
            ipaddress.ip_network("64:ff9b::/96"), ipaddress.ip_network("2002::/16"),
            *_private(v6, "_private_networks"), *_private(v6, "_private_networks_exceptions"),
            *_private(v6, "_reserved_networks")]
    out = []
    for net in nets:
        first, last = int(net.network_address), int(net.broadcast_address)
        top = (1 << net.max_prefixlen) - 1
        for value in (first - 1, first, first + 1, last - 1, last, last + 1):
            if 0 <= value <= top:
                out.append(str(ipaddress.ip_address(value) if net.version == 4
                               else ipaddress.IPv6Address(value)))
    return out


def _embedded(v4: str) -> list[str]:
    """IPv6 forms that carry the IPv4 address `v4` (and near misses)."""
    a = int(ipaddress.IPv4Address(v4))
    hi, lo = a >> 16, a & 0xFFFF
    return [f"::ffff:{v4}", f"::ffff:{hi:x}:{lo:x}", f"::{v4}", f"64:ff9b::{v4}",
            f"64:ff9b:1::{v4}", f"2002:{hi:x}:{lo:x}::1", f"2002:{hi:x}:{lo:x}:ffff::",
            f"2001:0:4136:e378:8000:63bf:{hi ^ 0xFFFF:x}:{lo ^ 0xFFFF:x}",
            f"2001:0:{hi:x}:{lo:x}::ffff:ffff", f"::ffff:0:{v4}", f"0:0:0:0:0:ffff:{v4}"]


_ADDRESS_EDGES = [
    "", " ", "1.2.3.4", " 1.2.3.4", "1.2.3.4 ", "1.2.3.4\n", "01.2.3.4", "1.02.3.4", "1.2.3.04",
    "0.0.0.0", "00.0.0.0", "1.2.3", "1.2.3.4.5", "1..3.4", "1.2.3.", ".1.2.3", "256.1.1.1",
    "255.255.255.255", "1.2.3.256", "1.2.3.1000", "1.2.3.-1", "1.2.3.+1", "1.2.3.0x1",
    "\u0661.2.3.4", "1.2.3.\u00b2", "1.2.3.4/32", "1.2.3.4%eth0", "8.8.8.8", "1.1.1.1",
    "::", "::1", "::2", ":::", "::1::", "1::2::3", ":1::", "1::", "1:2:3:4:5:6:7:8",
    "1:2:3:4:5:6:7:8:9", "1:2:3:4:5:6:7::", "::2:3:4:5:6:7:8", "1:2:3:4:5:6:7", ":1:2:3:4:5:6:7",
    "1:2:3:4:5:6:7:", "1:2:3:4:5:6::7:8", "12345::", "1:2:3:4:5:6:7:8::", "::1:2:3:4:5:6:7:8",
    "ffff::", "FFFF::", "FfFf::1", "fe80::1", "FE80::1", "fe80::1%eth0", "fe80::1%", "fe80::1%%",
    "fe80::1%a%b", "::1%1", "::1%lo", "%", "%eth0", "2001:db8::1", "2001:db8::1/64",
    "2001:4860:4860::8888", "2606:4700:4700::1111", "::ffff:1.2.3.4", "::ffff:01.2.3.4",
    "::ffff:1.2.3", "::ffff:1.2.3.4.5", "1.2.3.4::", "::1.2.3.4:1", "1:2:3:4:5:6:1.2.3.4",
    "1:2:3:4:5:6:7:1.2.3.4", "::1:2:3:4:5:6:1.2.3.4", "::1:2:3:4:5:1.2.3.4",
    "0000:0000:0000:0000:0000:0000:0000:0001", "00000::1", "0:0:0:0:0:0:0:0", "g::1", "::g",
    "::\u0661", "\uff11::", "1:2:3:4:5:6:7:8%x", "a" * 46, "1:2:3:4:5:6:7:" + "8" * 40,
    "0:0:0:0:0:ffff:255.255.255.255", "::ffff:7f00:1", "::ffff:127.0.0.1", "::ffff:0.0.0.0",
    "::ffff:224.0.0.1", "::ffff:10.0.0.1", "::ffff:8.8.8.8", "::ffff:100.64.0.1",
    "64:ff9b::7f00:1", "64:ff9b::808:808", "64:ff9b::a00:1", "2002:7f00:1::", "2002:808:808::",
    "2002:a00:1::1", "2001:0:4136:e378:8000:63bf:80ff:fffe", "2001::", "2001:0:0:0:0:0:0:0",
    "2001:0:ffff:ffff::", "2001:1::1", "2001:1::2", "2001:1::3", "2001:3::1", "2001:4:112::1",
    "2001:20::1", "2001:30::1", "2001:2::1", "3fff::1", "4000::", "fc00::1", "fd00::1",
    "fec0::1", "ff02::1", "ff00::", "100::1", "100::1:0:0:0", "192.0.0.9", "192.0.0.10",
    "192.0.0.8", "192.0.0.170", "192.0.0.171", "192.0.0.172", "100.64.0.0", "100.127.255.255",
    "100.128.0.0", "224.0.0.1", "239.255.255.255", "240.0.0.1", "169.254.1.1", "127.255.255.255",
    "localhost", "example.com", "1.2.3.4.", "[::1]", "::ffff:1.2.3.4%x", "1.2.3.4\x00",
    "0:0:0:0:0:0:0:0:0", "::0:0:0:0:0:0:0", "::0:0:0:0:0:0:0:0", "0::0:0:0:0:0:0:0",
    "1:2:3:4::5:1.2.3.4", "fe80::1%\u00e9", "fe80::1%eth0%", "fe80::1/64%x", "fe80::1%x/64",
]


def address_cases() -> list[dict]:
    rng = random.Random(20261202)
    inputs = list(_ADDRESS_EDGES) + _boundaries()
    v4_samples = [str(ipaddress.IPv4Address(rng.getrandbits(32))) for _ in range(300)]
    for v4 in ["0.0.0.0", "127.0.0.1", "10.1.2.3", "100.64.0.1", "169.254.0.1", "192.0.0.9",
               "198.18.0.1", "224.0.0.1", "240.0.0.1", "255.255.255.255", "8.8.8.8",
               "1.1.1.1", "203.0.113.5", *v4_samples[:40]]:
        inputs += _embedded(v4)
    inputs += v4_samples
    for _ in range(300):
        ip = ipaddress.IPv6Address(rng.getrandbits(128))
        inputs += [str(ip), ip.exploded.upper()]
    # Random addresses inside the special IPv6 prefixes, which plain random draws never hit.
    for prefix in ("2001::", "2001:db8::", "2002::", "64:ff9b::", "64:ff9b:1::", "fe80::",
                   "fc00::", "ff00::", "100::", "3fff::", "::ffff:0:0"):
        base = int(ipaddress.IPv6Address(prefix))
        for _ in range(8):
            inputs.append(str(ipaddress.IPv6Address(base | rng.getrandbits(64))))
    seen, cases = set(), []
    for text in inputs:
        if text in seen:
            continue
        seen.add(text)
        cases.append(_address_case(text))
    return cases


def _address_case(text: str) -> dict:
    case = {"input": text, "is_global_address": is_global_address(text),
            "is_local_address": is_local_address(text)}
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        case.update(parsed=None, scoped=False, ipv4_form=None, properties=None)
        return case
    scope = getattr(ip, "scope_id", None)
    plain = ipaddress.ip_address(int(ip)) if ip.version == 4 else ipaddress.IPv6Address(int(ip))
    case.update(parsed=str(plain), scoped=scope is not None, ipv4_form=str(_ipv4_form(plain)),
                properties={name: getattr(ip, name) for name in (
                    "is_global", "is_private", "is_loopback", "is_link_local", "is_multicast",
                    "is_reserved", "is_unspecified")})
    return case


# -- URLs ------------------------------------------------------------------------------------

_URL_EDGES = [
    "", "https://", "https:///x", "https://api.example.com", "https://api.example.com/",
    "https://api.example.com/v1/x", "https://API.example.com/v1", "https://api.Example.com/v1",
    "HTTPS://api.example.com/v1", "Https://api.example.com/v1", "https://api.example.com:443/v1",
    "https://api.example.com:0/v1", "https://api.example.com:65535/v1",
    "https://api.example.com:65536/v1", "https://api.example.com:/v1",
    "https://api.example.com:x/v1", "https://api.example.com:+1/v1",
    "https://api.example.com:-1/v1", "https://api.example.com: 1/v1",
    "https://api.example.com:\u0661/v1", "https://api.example.com:00443/v1",
    "https://api.example.com:99999999999999999999/v1", "https://api.example.com:443:443/v1",
    "https://api.example.com/v1?x=1", "https://api.example.com/v1#f", "https://u@api.example.com/v1",
    "https://u:p@api.example.com/v1", "https://api.example.com/v1/@x", "https://api.example.com/?",
    "https://api.example.com./v1", "https://api.example.com../v1", "https://.example.com/v1",
    "https://api..example.com/v1", "https://example/v1", "https://example.c0m/v1",
    "https://example.123/v1", "https://-api.example.com/v1", "https://api-.example.com/v1",
    "https://a-pi.example.com/v1", "https://api_x.example.com/v1",
    "https://" + "a" * 63 + ".com/v1", "https://" + "a" * 64 + ".com/v1",
    "https://xn--bcher-kva.example/v1", "https://b\u00fccher.example/v1",
    "https://B\u00dcCHER.example/v1", "https://exa\u2100mple.com/v1", "https://exa\uff0fmple.com/v1",
    "https://exa\uff1ample.com/v1", "https://exa\ufe6bmple.com/v1", "https://ex\u212aample.com/v1",
    "https://example.com/\u00fc", "https://u\u00e9@localhost/", "http://u\u2100@localhost/",
    "https://1.2.3.4/v1", "https://1.2.3.4:8443/v1", "https://[::1]/v1", "https://[::1]:8443/v1",
    "https://[2001:db8::1]/v1", "https://[2001:db8::1]:443/v1", "https://[fe80::1%25eth0]/v1",
    "https://[fe80::1%eth0]/v1", "https://[1.2.3.4]/v1", "https://[::ffff:1.2.3.4]/v1",
    "https://[::ffff:127.0.0.1]/v1", "https://[v1.x]/v1", "https://[V1a.x]/v1", "https://[v.x]/v1",
    "https://[vg.x]/v1", "https://[v1.]/v1", "https://[::1/v1", "https://::1]/v1",
    "https://x[::1]/v1", "https://[::1]x/v1", "https://[::1]:x/v1", "https://[::1]]/v1",
    "https://[[::1]]/v1", "https://[]/v1", "https://[::1]:/v1", "https://a]@[::1]/v1",
    "https://[x]@example.com/v1", "http://localhost/", "http://localhost:8080/v1",
    "http://LOCALHOST/", "http://localhost./", "http://localhost.localdomain/",
    "http://api.localhost/", "https://api.localhost/v1", "https://api.localhost./v1",
    "https://localhost/v1", "https://localhost./v1", "https://localhost../v1",
    "https://LocalHost/v1", "http://127.0.0.1/", "http://127.1.2.3:11434/", "http://127.0.0.1./",
    "http://127.1/", "http://0x7f.0.0.1/", "http://2130706433/", "http://0177.0.0.1/",
    "http://0.0.0.0/", "http://[::]/", "http://[::1]/", "http://[::1%251]/", "http://[0::1]/",
    "http://[::ffff:7f00:1]/", "http://[::ffff:127.0.0.1]/", "http://[64:ff9b::7f00:1]/",
    "ftp://localhost/", "localhost/", "//localhost/", "http:/localhost/", "http:localhost",
    "http://localhost", "http://", "http://:80/", "http://@localhost/", "http://user@/",
    " http://localhost/", "\x00http://localhost/", "\x01 https://api.example.com/v1",
    "\thttps://api.example.com/v1", "ht\ttps://api.example.com/v1", "https://api.exa\tmple.com/v1",
    "https://api.example.com/v\n1", "https://api.exa\rmple.com/v1", "https://api.example.com/v1 ",
    "https://api.example.com /v1", "https:// api.example.com/v1", "https://api example.com/v1",
    "1https://api.example.com/v1", "h-s+.://api.example.com/v1", "h_s://api.example.com/v1",
    "\u00e9://api.example.com/v1", "https:api.example.com/v1", "https:/api.example.com/v1",
    "https:\\\\api.example.com\\v1", "https://api.example.com\\v1", "https://224.0.0.1/v1",
    "https://10.0.0.1/v1", "https://192.168.1.10:8443/dhca", "https://0.0.0.0/v1",
    "https://[ff02::1]/v1", "https://[::]/v1", "https://[fd00::1]/v1", "https://worker.lan/v1",
    "https://worker/v1", "https://worker:8443", "https://worker:8443/", "https://worker.:8443/x",
    "https://.:8443/", "https://..:8443/", "https://%6c%6f%63%61%6c%68%6f%73%74/v1",
    "https://local%68ost/v1", "https://localhost%00/v1", "https://[::1%25lo]:8443/",
    "https://[::1]:8443?x", "https://[::1]:8443#x", "HTTP://LOCALHOST/", "https://LOCALHOST/",
    "https://localhost:0/", "https://localhost:65536/", "https://worker.example.com:0/",
    "https://worker.example.com:65536/", "https://worker.example.com:-0/",
    "https://worker.example.com:\u00b2/", "https://[::1]:\uff11/",
    # `port` reads its digits with int(), which refuses more than 4300 of them.
    "https://api.example.com:" + "0" * (INT_MAX_STR_DIGITS - 3) + "443/v1",
    "https://api.example.com:" + "0" * (INT_MAX_STR_DIGITS - 2) + "443/v1",
]


def url_cases() -> list[dict]:
    hosts = ["api.example.com", "API.example.com", "example", "a.b-c.d", "a.b.c1", "x.y.123",
             "localhost", "LOCALHOST", "localhost.", "foo.localhost", "foo.localhost.",
             "127.0.0.1", "127.9.9.9", "10.0.0.1", "8.8.8.8", "0.0.0.0", "224.0.0.1",
             "[::1]", "[::]", "[2001:db8::1]", "[::ffff:127.0.0.1]", "[::ffff:8.8.8.8]",
             "[fe80::1%25en0]", "[ff02::1]", "[64:ff9b::808:808]", "[v7.abc]", "", ".",
             "b\u00fccher.example", "a_b.example.com", "-a.example.com"]
    ports = ["", ":", ":443", ":8443", ":0", ":65535", ":65536", ":x"]
    paths = ["", "/", "/v1/tool"]
    urls = list(_URL_EDGES)
    for scheme in ("https", "http"):
        for host in hosts:
            for port in ports:
                for path in paths:
                    urls.append(f"{scheme}://{host}{port}{path}")
    seen, cases = set(), []
    for url in urls:
        if url in seen:
            continue
        seen.add(url)
        cases.append({"url": url, "is_loopback_url": is_loopback_url(url),
                      "tool_url_problem": tool_url_problem(url),
                      "worker_url_problem": worker_url_problem(url)})
    return cases


def netloc_nfkc() -> dict:
    """Characters whose NFKC form holds one of `/?#@:`; `_checknetloc` refuses a netloc with one.

    Holds only if no canonical composition can absorb one of those ASCII characters, that is, if
    none appears anywhere in a canonical decomposition; checked here, so the Rust rule "refuse if
    any character is in this table" equals Python's rule."""
    forbidden = "/?#@:"
    for code in range(0x110000):
        decomposition = unicodedata.decomposition(chr(code))
        if decomposition and not decomposition.startswith("<"):
            for part in decomposition.split():
                if chr(int(part, 16)) in forbidden:
                    raise SystemExit(f"U+{code:04X} composes from {chr(int(part, 16))!r}: "
                                     "the table rule is wrong")
    chars = [code for code in range(0x80, 0x110000)
             if any(c in unicodedata.normalize("NFKC", chr(code)) for c in forbidden)]
    return {"unicode_version": unicodedata.unidata_version, "forbidden": forbidden,
            "code_points": chars}


# -- HTTP responses --------------------------------------------------------------------------

class _FakeSocket:
    def __init__(self, data: bytes) -> None:
        self._data = data

    def makefile(self, mode: str = "rb", *args, **kwargs):
        return io.BufferedReader(io.BytesIO(self._data))


def _run_response(raw: bytes, cap: int | None) -> dict:
    """What the Python transport gets from `raw`: `read(cap + 1)` cut to `cap` (tool and worker
    calls), or `read()` with no cap (`cap` None: model calls through urllib)."""
    resp = http_client.HTTPResponse(_FakeSocket(raw), method="POST")
    try:
        resp.begin()
        data = resp.read() if cap is None else resp.read(cap + 1)
    except Exception as exc:          # the reason string is "transport error: " + this name
        return {"error": type(exc).__name__}
    truncated = cap is not None and len(data) > cap
    headers = [[_pack(k.encode("latin-1")), _pack(v.encode("latin-1"))] for k, v in resp.getheaders()]
    return {"status": resp.status, "headers": headers,
            "body": _pack(data[:cap] if truncated else data), "truncated": truncated}


def _ok(head: str, body: bytes = b"") -> bytes:
    return head.encode("latin-1") + body


_RESPONSE_EDGES: list[tuple[str, bytes]] = [
    ("empty input", b""),
    ("minimal", b"HTTP/1.1 200 OK\r\n\r\n"),
    ("body until close", b"HTTP/1.1 200 OK\r\n\r\nhello world"),
    ("content-length", b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nhello"),
    ("content-length, extra bytes after", b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nhello world"),
    ("content-length, short body", b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\nhello"),
    ("content-length zero", b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\nignored"),
    ("content-length plus sign", b"HTTP/1.1 200 OK\r\nContent-Length: +3\r\n\r\nhello"),
    ("content-length minus zero", b"HTTP/1.1 200 OK\r\nContent-Length: -0\r\n\r\nhello"),
    ("content-length negative", b"HTTP/1.1 200 OK\r\nContent-Length: -3\r\n\r\nhello"),
    ("content-length underscore", b"HTTP/1.1 200 OK\r\nContent-Length: 1_0\r\n\r\nhello world!"),
    ("content-length double underscore", b"HTTP/1.1 200 OK\r\nContent-Length: 1__0\r\n\r\nhello world!"),
    ("content-length trailing underscore", b"HTTP/1.1 200 OK\r\nContent-Length: 10_\r\n\r\nhello world!"),
    ("content-length spaces", b"HTTP/1.1 200 OK\r\nContent-Length:   4   \r\n\r\nhello"),
    ("content-length nbsp", b"HTTP/1.1 200 OK\r\nContent-Length: 4\xa0\r\n\r\nhello"),
    ("content-length nel", b"HTTP/1.1 200 OK\r\nContent-Length: \x854\x85\r\n\r\nhello"),
    ("content-length 0x1c", b"HTTP/1.1 200 OK\r\nContent-Length: 4\x1c\r\n\r\nhello"),
    ("content-length hex", b"HTTP/1.1 200 OK\r\nContent-Length: 0x4\r\n\r\nhello"),
    ("content-length superscript", b"HTTP/1.1 200 OK\r\nContent-Length: \xb2\r\n\r\nhello"),
    ("content-length empty", b"HTTP/1.1 200 OK\r\nContent-Length:\r\n\r\nhello"),
    ("content-length leading zeros", b"HTTP/1.1 200 OK\r\nContent-Length: 0004\r\n\r\nhello"),
    ("content-length huge", b"HTTP/1.1 200 OK\r\nContent-Length: 99999999999999999999999\r\n\r\nhello"),
    ("content-length two values", b"HTTP/1.1 200 OK\r\nContent-Length: 3, 3\r\n\r\nhello"),
    ("content-length twice, first wins", b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nContent-Length: 4\r\n\r\nhello"),
    ("content-length lower case name", b"HTTP/1.1 200 OK\r\ncontent-length: 2\r\n\r\nhello"),
    ("content-length folded", b"HTTP/1.1 200 OK\r\nContent-Length:\r\n 3\r\n\r\nhello"),
    ("content-length folded twice", b"HTTP/1.1 200 OK\r\nContent-Length: 3\r\n 3\r\n\r\nhello"),
    ("content-length space before colon", b"HTTP/1.1 200 OK\r\nContent-Length : 2\r\n\r\nhello"),
    ("chunked", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n6\r\n world\r\n0\r\n\r\n"),
    ("chunked upper case", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: CHUNKED\r\n\r\n5\r\nhello\r\n0\r\n\r\n"),
    ("chunked with trailing space", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked \r\n\r\n5\r\nhello\r\n0\r\n\r\n"),
    ("chunked, gzip first", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: gzip, chunked\r\n\r\n5\r\nhello\r\n0\r\n\r\n"),
    ("chunked twice, first wins", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: identity\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n0\r\n\r\n"),
    ("chunked and content-length", b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n0\r\n\r\n"),
    ("chunked, extension", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5;a=b\r\nhello\r\n0;x\r\n\r\n"),
    ("chunked, upper hex", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nA\r\n0123456789\r\n0\r\n\r\n"),
    ("chunked, 0x prefix", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n0x5\r\nhello\r\n0\r\n\r\n"),
    ("chunked, 0x prefix underscore", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n0x_5\r\nhello\r\n0\r\n\r\n"),
    ("chunked, underscore", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n1_0\r\n0123456789abcdef\r\n0\r\n\r\n"),
    ("chunked, plus sign", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n+5\r\nhello\r\n0\r\n\r\n"),
    ("chunked, minus zero end", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n-0\r\n\r\n"),
    ("chunked, negative size", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n-5\r\nhello\r\n0\r\n\r\n"),
    ("chunked, spaces around size", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n \t5 \r\nhello\r\n0\r\n\r\n"),
    ("chunked, vertical tab", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n\x0b5\x0c\r\nhello\r\n0\r\n\r\n"),
    ("chunked, nbsp around size", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n\xa05\r\nhello\r\n0\r\n\r\n"),
    ("chunked, empty size line", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n\r\nhello\r\n0\r\n\r\n"),
    ("chunked, bad size", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nzz\r\nhello\r\n0\r\n\r\n"),
    ("chunked, huge size", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nffffffffffffffffffffffff\r\nhello world, more than seven\r\n"),
    ("chunked, missing crlf after data", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhelloXY6\r\n world\r\n0\r\n\r\n"),
    ("chunked, lf only", b"HTTP/1.1 200 OK\nTransfer-Encoding: chunked\n\n5\nhello\n0\n\n"),
    ("chunked, short chunk", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n9\r\nhello"),
    ("chunked, no last chunk", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n"),
    ("chunked, no crlf after data, eof", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello"),
    ("chunked, trailers", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n0\r\nX-T: 1\r\nY: 2\r\n\r\nafter"),
    ("chunked, trailer eof", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n0\r\nX-T: 1\r\n"),
    ("chunked, no trailer end", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n0\r\n"),
    ("chunked, 101 trailers", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\nhi\r\n0\r\n" + b"T: x\r\n" * 101 + b"\r\n"),
    ("chunked, 100 trailers", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\nhi\r\n0\r\n" + b"T: x\r\n" * 100 + b"\r\n"),
    ("chunked, long trailer", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\nhi\r\n0\r\n" + b"T" * 65537 + b"\r\n\r\n"),
    ("chunked, long size line", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5;" + b"x" * 65540 + b"\r\nhello\r\n0\r\n\r\n"),
    ("chunked, size line 65536", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5;" + b"x" * 65532 + b"\r\nhello\r\n0\r\n\r\n"),
    ("chunked, exactly cap 7", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n7\r\n1234567\r\nzz\r\n"),
    ("chunked, exactly cap 7 split", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n3\r\n123\r\n4\r\n4567\r\n0\r\n\r\n"),
    ("chunked, cap+1 at boundary then bad", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n4\r\n1234\r\n4\r\n5678\r\nzz\r\n"),
    ("chunked, cap+1 at boundary then end", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n4\r\n1234\r\n4\r\n5678\r\n0\r\n\r\n"),
    ("chunked, one byte chunks", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n" + b"".join(b"1\r\n%c\r\n" % c for c in b"abcdefghijkl") + b"0\r\n\r\n"),
    ("chunked 204", b"HTTP/1.1 204 No Content\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n0\r\n\r\n"),
    ("204 with body", b"HTTP/1.1 204 No Content\r\nContent-Length: 5\r\n\r\nhello"),
    ("304 with body", b"HTTP/1.1 304 Not Modified\r\n\r\nhello"),
    ("101 final", b"HTTP/1.1 101 Switching Protocols\r\n\r\nhello"),
    ("199 final", b"HTTP/1.1 199 Odd\r\n\r\nhello"),
    ("100 then 200", b"HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nhi"),
    ("100 with headers then 200", b"HTTP/1.1 100 Continue\r\nX: 1\r\n\r\nHTTP/1.1 201 Created\r\n\r\nhi"),
    ("100 then eof", b"HTTP/1.1 100 Continue\r\n\r\n"),
    ("100 then garbage", b"HTTP/1.1 100 Continue\r\n\r\ngarbage\r\n\r\n"),
    ("100 times 100", b"HTTP/1.1 100 Continue\r\n\r\n" * 100 + b"HTTP/1.1 200 OK\r\n\r\nhi"),
    ("99 times 100", b"HTTP/1.1 100 Continue\r\n\r\n" * 99 + b"HTTP/1.1 200 OK\r\n\r\nhi"),
    ("100 bad protocol then 200", b"XTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 200 OK\r\n\r\nhi"),
    ("100 http2 then 200", b"HTTP/2 100 Continue\r\n\r\nHTTP/1.1 200 OK\r\n\r\nhi"),
    ("http/1.0", b"HTTP/1.0 200 OK\r\n\r\nhi"),
    ("http/0.9", b"HTTP/0.9 200 OK\r\n\r\nhi"),
    ("http/1.2", b"HTTP/1.2 200 OK\r\n\r\nhi"),
    ("http/1.", b"HTTP/1. 200 OK\r\n\r\nhi"),
    ("http/2", b"HTTP/2 200 OK\r\n\r\nhi"),
    ("http/2.0", b"HTTP/2.0 200 OK\r\n\r\nhi"),
    ("http/", b"HTTP/ 200 OK\r\n\r\nhi"),
    ("lower case http", b"http/1.1 200 OK\r\n\r\nhi"),
    ("icy", b"ICY 200 OK\r\n\r\nhi"),
    ("no reason", b"HTTP/1.1 200\r\n\r\nhi"),
    ("no reason, space", b"HTTP/1.1 200 \r\n\r\nhi"),
    ("only version", b"HTTP/1.1\r\n\r\nhi"),
    ("blank status line", b"\r\nHTTP/1.1 200 OK\r\n\r\nhi"),
    ("spaces status line", b"   \r\n\r\nhi"),
    ("leading spaces", b"  HTTP/1.1 200 OK\r\n\r\nhi"),
    ("many spaces", b"HTTP/1.1    200    OK  then  \r\n\r\nhi"),
    ("tabs in status", b"HTTP/1.1\t200\tOK\r\n\r\nhi"),
    ("nbsp in status", b"HTTP/1.1\xa0200\xa0OK\r\n\r\nhi"),
    ("x1c in status", b"HTTP/1.1\x1c200 OK\r\n\r\nhi"),
    ("vt in status", b"HTTP/1.1\x0b200 OK\r\n\r\nhi"),
    ("nul in status", b"HTTP/1.1\x00200 OK\r\n\r\nhi"),
    ("status 99", b"HTTP/1.1 99 Low\r\n\r\nhi"),
    ("status 999", b"HTTP/1.1 999 High\r\n\r\nhi"),
    ("status 1000", b"HTTP/1.1 1000 High\r\n\r\nhi"),
    ("status 0200", b"HTTP/1.1 0200 OK\r\n\r\nhi"),
    ("status +200", b"HTTP/1.1 +200 OK\r\n\r\nhi"),
    ("status 2_00", b"HTTP/1.1 2_00 OK\r\n\r\nhi"),
    ("status -200", b"HTTP/1.1 -200 OK\r\n\r\nhi"),
    ("status 20x", b"HTTP/1.1 20x OK\r\n\r\nhi"),
    ("status 2xx", b"HTTP/1.1 2xx OK\r\n\r\nhi"),
    ("status 301", b"HTTP/1.1 301 Moved\r\nLocation: https://elsewhere.example/\r\n\r\n"),
    ("status 404", b"HTTP/1.1 404 Not Found\r\nContent-Length: 9\r\n\r\nnot found"),
    ("status 500", b"HTTP/1.1 500 Oops\r\n\r\nerror"),
    ("status line lf only", b"HTTP/1.1 200 OK\n\nhi"),
    ("status line no newline", b"HTTP/1.1 200 OK"),
    ("status line cr only", b"HTTP/1.1 200 OK\r\r\nhi"),
    ("status line 65536", b"HTTP/1.1 200 " + b"x" * (65536 - 13 - 2) + b"\r\n\r\nhi"),
    ("status line 65537", b"HTTP/1.1 200 " + b"x" * (65537 - 13 - 2) + b"\r\n\r\nhi"),
    ("status line 65536 no newline", b"HTTP/1.1 200 " + b"x" * (65536 - 13)),
    ("header line 65536", b"HTTP/1.1 200 OK\r\nX: " + b"y" * (65536 - 3 - 2) + b"\r\n\r\nhi"),
    ("header line 65537", b"HTTP/1.1 200 OK\r\nX: " + b"y" * (65537 - 3 - 2) + b"\r\n\r\nhi"),
    ("100 headers", b"HTTP/1.1 200 OK\r\n" + b"H: v\r\n" * 99 + b"\r\nhi"),
    ("101 headers", b"HTTP/1.1 200 OK\r\n" + b"H: v\r\n" * 100 + b"\r\nhi"),
    ("102 headers", b"HTTP/1.1 200 OK\r\n" + b"H: v\r\n" * 101 + b"\r\nhi"),
    ("100 header lines, eof", b"HTTP/1.1 200 OK\r\n" + b"H: v\r\n" * 100),
    ("headers, eof", b"HTTP/1.1 200 OK\r\nX: 1\r\nY: 2"),
    ("headers, eof after crlf", b"HTTP/1.1 200 OK\r\nX: 1\r\n"),
    ("header lf only", b"HTTP/1.1 200 OK\r\nX: 1\nY: 2\n\nhi"),
    ("header bare cr inside", b"HTTP/1.1 200 OK\r\nX: a\rY: b\r\n\r\nhi"),
    ("header cr cr lf", b"HTTP/1.1 200 OK\r\nX: a\r\r\nY: b\r\n\r\nhi"),
    ("header bare cr then content-length", b"HTTP/1.1 200 OK\r\nX: a\rContent-Length: 1\r\n\r\nhi"),
    ("header bare cr starts blank", b"HTTP/1.1 200 OK\r\n\rX: 1\r\n\r\nhi"),
    ("header no colon", b"HTTP/1.1 200 OK\r\nX: 1\r\nnot a header\r\nY: 2\r\n\r\nhi"),
    ("header no colon then content-length", b"HTTP/1.1 200 OK\r\nbad\r\nContent-Length: 1\r\n\r\nhi"),
    ("header empty name", b"HTTP/1.1 200 OK\r\n: v\r\nY: 2\r\n\r\nhi"),
    ("header space in name", b"HTTP/1.1 200 OK\r\nX Y: 1\r\nZ: 2\r\n\r\nhi"),
    ("header continuation", b"HTTP/1.1 200 OK\r\nX: a\r\n  b\r\n\tc\r\nY: 2\r\n\r\nhi"),
    ("header first line continuation", b"HTTP/1.1 200 OK\r\n continued\r\nX: 1\r\n\r\nhi"),
    ("header value with spaces", b"HTTP/1.1 200 OK\r\nX:   a b  \r\n\r\nhi"),
    ("header value tabs", b"HTTP/1.1 200 OK\r\nX:\t\ta\t\r\n\r\nhi"),
    ("header empty value", b"HTTP/1.1 200 OK\r\nX:\r\nY: \r\n\r\nhi"),
    ("header empty value continued", b"HTTP/1.1 200 OK\r\nX:\r\n\r\n\r\nhi"),
    ("header colon in value", b"HTTP/1.1 200 OK\r\nX: a:b: c\r\n\r\nhi"),
    ("header latin-1", b"HTTP/1.1 200 OK\r\nX: caf\xe9\r\n\xc0b: 1\r\n\r\nhi"),
    ("header utf-8 bytes", b"HTTP/1.1 200 OK\r\nX: caf\xc3\xa9\r\n\r\nhi"),
    ("header nul", b"HTTP/1.1 200 OK\r\nX: a\x00b\r\n\r\nhi"),
    ("header nel", b"HTTP/1.1 200 OK\r\nX: a\x85b\r\nY: 1\r\n\r\nhi"),
    ("header form feed", b"HTTP/1.1 200 OK\r\nX: a\x0cb\r\n\r\nhi"),
    ("header From first", b"HTTP/1.1 200 OK\r\nFrom someone\r\nX: 1\r\n\r\nhi"),
    ("header From middle", b"HTTP/1.1 200 OK\r\nX: 1\r\nFrom someone\r\nY: 2\r\n\r\nhi"),
    ("header From last", b"HTTP/1.1 200 OK\r\nX: 1\r\nFrom someone\r\n\r\nhi"),
    ("header From: field", b"HTTP/1.1 200 OK\r\nFrom: a@b\r\n\r\nhi"),
    ("header From only", b"HTTP/1.1 200 OK\r\nFrom x\r\n\r\nhi"),
    ("header From then continuation", b"HTTP/1.1 200 OK\r\nX: 1\r\nFrom x\r\n y\r\nZ: 3\r\n\r\nhi"),
    ("header multipart content type", b"HTTP/1.1 200 OK\r\nContent-Type: multipart/mixed; boundary=b\r\nbad line\r\n--b\r\n\r\nhi"),
    ("header rfc822 content type", b"HTTP/1.1 200 OK\r\nContent-Type: message/rfc822\r\nbad\r\nX: 1\r\n\r\nhi"),
    ("connection keep-alive, no length", b"HTTP/1.1 200 OK\r\nConnection: keep-alive\r\n\r\nall of it"),
    ("binary body", b"HTTP/1.1 200 OK\r\nContent-Length: 6\r\n\r\n\x00\x01\xff\r\n\x80"),
    ("binary body until close", b"HTTP/1.1 200 OK\r\n\r\n\x00\xff\xfe" * 5),
]

# Cases added at review. They are not mutation seeds, so the seeded mutations stay the same cases.
_REVIEW_EDGES: list[tuple[str, bytes]] = [
    ("http/1.0, chunked", b"HTTP/1.0 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n3\r\nabc\r\n0\r\n\r\n"),
    ("100 then chunked 200", b"HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n3\r\nabc\r\n0\r\n\r\n"),
    ("content-length above every cap+1, short body", b"HTTP/1.1 200 OK\r\nContent-Length: 1000002\r\n\r\nhello"),
    ("content-length at the int() digit limit", b"HTTP/1.1 200 OK\r\nContent-Length: " + b"9" * INT_MAX_STR_DIGITS + b"\r\n\r\nhello"),
    ("content-length over the int() digit limit", b"HTTP/1.1 200 OK\r\nContent-Length: " + b"9" * (INT_MAX_STR_DIGITS + 1) + b"\r\n\r\nhello"),
    ("content-length, leading zeros over the digit limit", b"HTTP/1.1 200 OK\r\nContent-Length: " + b"0" * INT_MAX_STR_DIGITS + b"4\r\n\r\nhello"),
    ("content-length, underscores do not count as digits", b"HTTP/1.1 200 OK\r\nContent-Length: " + b"0_" * (INT_MAX_STR_DIGITS - 1) + b"4\r\n\r\nhello"),
    # read(-1) on the buffer reads to the end, so -1 differs from the other negative sizes.
    ("chunked, size -1", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n-1\r\nhello\r\n0\r\n\r\n"),
    ("chunked, size -1 after a chunk", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n3\r\nabc\r\n-0x1\r\nhello\r\n0\r\n\r\n"),
    ("chunked, size -2", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n-2\r\nhello\r\n0\r\n\r\n"),
    # The lowest Py_ssize_t still reaches fp.read() and fails there with ValueError. One below
    # it fails converting to Py_ssize_t with OverflowError instead; hera-http1 lists that as a
    # known difference, so it has no case here (the vectors record agreement, not exceptions).
    ("chunked, size -2**63", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n-8000000000000000\r\nhello\r\n0\r\n\r\n"),
    ("chunked, size above 2**63", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n10000000000000000\r\nhello\r\n0\r\n\r\n"),
    # _read_status: a status line without a third word unpacks `line.split(None, 1)`, so the
    # status text keeps the trailing whitespace, and int() does not strip 0x1C-0x1F from it.
    ("status line of two words, 0x1c after the status", b"HTTP/1.1 200\x1c\r\n\r\nhi"),
    ("status line of two words, space and 0x1f after the status", b"HTTP/1.1 200 \x1f\r\n\r\nhi"),
    ("status line of two words, VT, NEL and NBSP after the status", b"HTTP/1.1 200 \x0b\x85\xa0\r\n\r\nhi"),
    ("status line of two words, unknown version, 0x1f after the status", b"HTTP/\xff.1 200\x1f\n"),
    ("status line of three words, 0x1c after the status", b"HTTP/1.1 200\x1c OK\r\n\r\nhi"),
    ("status line of three words, 0x1c after the reason", b"HTTP/1.1 200 OK\x1c\r\n\r\nhi"),
    ("interim 100 of two words", b"HTTP/1.1 100\r\n\r\nHTTP/1.1 200 OK\r\n\r\nhi"),
    ("interim 100 of two words, 0x1c after the status", b"HTTP/1.1 100\x1c\r\n\r\nHTTP/1.1 200 OK\r\n\r\nhi"),
    ("interim 100 of two words, 0x1f after the status", b"HTTP/1.1 100\x1f\r\n\r\nHTTP/1.1 200 OK\r\n\r\nhi"),
]


def _framing_cases() -> list[tuple[str, bytes]]:
    """Every pairing of a framing header with a body that fits, is short, or is too long."""
    out = []
    for frame in ("Content-Length: 0", "Content-Length: 7", "Content-Length: 8",
                  "Content-Length: 20", "Transfer-Encoding: chunked", ""):
        for body_len in (0, 6, 7, 8, 20):
            body = bytes(range(65, 65 + body_len))
            if frame.startswith("Transfer"):
                payload = (b"%x\r\n" % body_len + body + b"\r\n" if body_len else b"") + b"0\r\n\r\n"
            else:
                payload = body
            head = "HTTP/1.1 200 OK\r\n" + (frame + "\r\n" if frame else "") + "\r\n"
            out.append((f"framing {frame or 'none'} / {body_len} bytes", head.encode() + payload))
    return out


def _mutations(rng: random.Random, seeds: list[bytes], count: int) -> list[tuple[str, bytes]]:
    """Random small edits of valid responses: the cases nobody would think to write down."""
    alphabet = b"\r\n \t:;0123456789abcdefxHTP/.-_+\x00\x85\xa0\xff"
    out = []
    for n in range(count):
        data = bytearray(rng.choice(seeds))
        for _ in range(rng.randint(1, 3)):
            pos = rng.randint(0, len(data))
            kind = rng.randrange(3)
            if kind == 0 and pos < len(data):
                del data[pos]
            elif kind == 1:
                data[pos:pos] = bytes([rng.choice(alphabet)])
            elif pos < len(data):
                data[pos] = rng.choice(alphabet)
        out.append((f"mutation {n}", bytes(data)))
    return out


def _pack(raw: bytes) -> str | list:
    """`raw` as one string, or, if it holds a run of 32 or more equal bytes, as a list of strings
    and `[byte, count]` runs (keeps the 64 KiB line cases small)."""
    pieces, text, i = [], [], 0
    while i < len(raw):
        j = i
        while j < len(raw) and raw[j] == raw[i]:
            j += 1
        if j - i >= 32:
            if text:
                pieces.append(bytes(text).decode("latin-1"))
                text = []
            pieces.append([raw[i:i + 1].decode("latin-1"), j - i])
        else:
            text.extend(raw[i:j])
        i = j
    if text:
        pieces.append(bytes(text).decode("latin-1"))
    if all(isinstance(p, str) for p in pieces):
        return "".join(pieces)
    return pieces


def response_cases() -> list[dict]:
    seeds = [raw for name, raw in _RESPONSE_EDGES if len(raw) < 300 and raw]
    named = (_RESPONSE_EDGES + _framing_cases() + _mutations(random.Random(4242), seeds, 600)
             + _REVIEW_EDGES)
    cases = []
    for name, raw in named:
        case = {"name": name, "raw": _pack(raw),
                "read_capped": {str(cap): _run_response(raw, cap) for cap in CAPS},
                "read_all": _run_response(raw, None)}
        cases.append(case)
    return cases


# -- files -----------------------------------------------------------------------------------

def _dump_list(cases: list) -> str:
    lines = [json.dumps(case, ensure_ascii=True, sort_keys=True) for case in cases]
    return "[\n" + ",\n".join(lines) + "\n]\n"


def vector_files() -> dict[Path, str]:
    nfkc = json.dumps(netloc_nfkc(), ensure_ascii=True, sort_keys=True, indent=1) + "\n"
    return {
        ROOT / "netcheck" / "addresses.json": _dump_list(address_cases()),
        ROOT / "netcheck" / "urls.json": _dump_list(url_cases()),
        ROOT / "netcheck" / "netloc_nfkc.json": nfkc,
        ROOT / "http1" / "responses.json": _dump_list(response_cases()),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true",
                        help="do not write; exit 1 if a committed vector file is not current")
    args = parser.parse_args(argv)
    if f"{sys.version_info.major}.{sys.version_info.minor}" != PYTHON:
        print(f"the vectors are made with Python {PYTHON}; this is {sys.version.split()[0]}",
              file=sys.stderr)
        return 2
    sys.set_int_max_str_digits(INT_MAX_STR_DIGITS)
    stale = []
    for path, text in vector_files().items():
        current = path.read_text(encoding="ascii") if path.exists() else None
        if current == text:
            continue
        stale.append(path)
        if not args.check:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="ascii")
    rel = [str(p.relative_to(ROOT.parent.parent)) for p in stale]
    if args.check:
        if stale:
            print("vector files not current (rerun without --check): " + ", ".join(rel))
            running = platform.python_version()
            if running != MADE_WITH:
                print(f"the committed files were made with Python {MADE_WITH}; this is {running}. "
                      "Patch releases differ in the ipaddress tables (and in http.client), so "
                      f"check with {MADE_WITH} before regenerating.")
            return 1
        print("vector files are current")
        return 0
    print("wrote: " + ", ".join(rel) if rel else "vector files already current")
    return 0


if __name__ == "__main__":
    sys.exit(main())
