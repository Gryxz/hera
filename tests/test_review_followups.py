"""Regression tests for the final diff review's privacy findings."""
import os
import sqlite3

import pytest

from hera.privacy import translog
from hera.privacy.gateway import Destination, PROXY_ENV, remote_proxy_for
from hera.privacy.scanners.pii import scan_pii
from hera.privacy.scanners.secrets import scan_secrets
from hera.privacy.scanners.terms import make_term_scanner
from hera.store import db

KEY = "AKIAIOSFODNN7EXAMPLE"
INVISIBLE = ["️", "︀", "\U000E0100", "᠋", "឴", "͏", "­", "⁠"]


def test_trailing_combining_mark_does_not_hide_aws_key():
    assert scan_secrets((KEY + "́").encode())


@pytest.mark.parametrize("ch", INVISIBLE)
def test_invisible_mark_inside_key_does_not_split_it(ch):
    assert scan_secrets(f"aws {KEY[:8]}{ch}{KEY[8:]}".encode())


@pytest.mark.parametrize("ch", INVISIBLE)
def test_invisible_mark_inside_email_does_not_split_it(ch):
    assert "pii:email" in scan_pii(f"contact alice{ch}@acmecorp.io".encode())


@pytest.mark.parametrize("mode", ["exact", "case_insensitive", "word", "fuzzy"])
@pytest.mark.parametrize("text", ["codename falcoń here", "codename fal️con here",
                                  "codename falc᠋on here"])
def test_term_survives_accent_and_variation_selector(mode, text):
    assert make_term_scanner([{"term": "falcon", "match": mode}])(text.encode())


def test_accented_term_still_matches_itself():
    assert make_term_scanner([{"term": "café", "match": "word"}])("we met at the café today".encode())


def test_verify_uses_one_snapshot(tmp_path):
    path = tmp_path / "s.db"
    a = db.connect(path); db.migrate(a)
    b = db.connect(path)
    for i in range(3):
        translog.append(a, destination="d", purpose="p", decision="sent", payload=b"x%d" % i)
    seen = []
    real = a.execute

    class Spy:
        """Wraps the connection so a second writer appends right after the row scan."""
        def __getattr__(self, n):
            return getattr(a, n)

        def execute(self, sql, *args):
            if sql.startswith("SELECT seq FROM sqlite_sequence") and not seen:
                seen.append(1)
                translog.append(b, destination="d", purpose="p", decision="sent", payload=b"late")
            return real(sql, *args)

    assert translog.verify(Spy()) == (True, None)
    assert seen
    assert translog.verify(a) == (True, None)
    assert not a.in_transaction


def _dest(url, local=False):
    return Destination(name="n", url=url, local=local)


def test_proxy_ignored_without_explicit_env(monkeypatch):
    monkeypatch.delenv(PROXY_ENV, raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    assert remote_proxy_for(_dest("https://api.example.com/v1")) == {}


def test_explicit_proxy_only_for_remote_https(monkeypatch):
    monkeypatch.setenv(PROXY_ENV, "http://proxy.invalid:3128")
    assert remote_proxy_for(_dest("https://api.example.com/v1")) == {"https": "http://proxy.invalid:3128"}
    assert remote_proxy_for(_dest("http://api.example.com/v1")) == {}
    assert remote_proxy_for(_dest("http://127.0.0.1:8080/v1", local=True)) == {}
    assert remote_proxy_for(_dest("https://localhost:8443/v1")) == {}
    assert remote_proxy_for(_dest("https://api.example.com/v1", local=True)) == {}


def test_explicit_proxy_rejects_odd_scheme(monkeypatch):
    monkeypatch.setenv(PROXY_ENV, "socks5://proxy.invalid:1080")
    assert remote_proxy_for(_dest("https://api.example.com/v1")) == {}


def test_doctor_warns_on_ambient_proxy(monkeypatch):
    from hera import doctor
    monkeypatch.delenv(PROXY_ENV, raising=False)
    for k in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(k, raising=False)
    assert doctor.check_proxy().status == doctor.OK
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    c = doctor.check_proxy()
    assert c.status == doctor.WARN and PROXY_ENV in c.fix
    monkeypatch.setenv(PROXY_ENV, "http://proxy.invalid:3128")
    assert doctor.check_proxy().status == doctor.OK
