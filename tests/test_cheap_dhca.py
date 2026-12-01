"""Regression tests for bugs found in the DHCA owned files (cheap-work sweep)."""
from __future__ import annotations

import pytest

from hera.dhca import pairing as PR
from hera.dhca.dispatch import parse_record

FP = "a" * 64
CODE = "ABCD-EFGH-JKMN-PQRS"


# ---- dispatch.parse_record: a worker-made record nested deep enough to overflow the JSON parser
def test_parse_record_deep_nesting_is_value_error():
    data = b"[" * 32000 + b"]" * 32000           # 64,000 bytes: under RECORD_CAP_BYTES
    # Dispatcher._verify catches (ValueError, UnicodeDecodeError, KeyError, OSError) only; a
    # RecursionError would escape run_job and leave the lease stuck in COLLECTING.
    with pytest.raises(ValueError):
        parse_record(data)


# ---- pairing.parse_line: a non-ASCII digit in the port must be a PairingError, never a crash
@pytest.mark.parametrize("port", ["8²43", "٨٤٤٣"])
def test_parse_line_non_ascii_port_refused(port):
    line = f"{PR.LINE_TAG} address=my-pc.tailnet.ts.net:{port} fingerprint={FP} code={CODE}"
    with pytest.raises(PR.PairingError):
        PR.parse_line(line)


# ---- pairing.check_host: numeric IPv4 spellings that inet_aton/getaddrinfo read as loopback
@pytest.mark.parametrize("host", ["0x7f000001", "127.0.0.0x1", "0x7f.0.0.1", "0177.0.0.0x1", "0x0"])
def test_check_host_refuses_non_dotted_ipv4_forms(host):
    with pytest.raises(PR.PairingError):
        PR.check_host(host)


def test_check_host_still_accepts_names():
    assert PR.check_host("My-PC.tailnet.ts.net") == "my-pc.tailnet.ts.net"
    assert PR.check_host("box0x1.lan") == "box0x1.lan"
    assert PR.check_host("100.64.0.7") == "100.64.0.7"
