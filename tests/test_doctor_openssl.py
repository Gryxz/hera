"""`hera doctor` openssl check: PASS with a working openssl, WARN with a plain fix when it is missing or broken."""
import shutil
import subprocess

import pytest

from hera import doctor


def test_warn_when_openssl_is_not_on_path(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))          # an empty directory: no openssl anywhere
    c = doctor.check_openssl()
    assert c.id == "openssl" and c.status == "WARN" and "not found" in c.summary and c.fix and "install" in c.fix


@pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl not installed")
def test_ok_with_a_real_openssl():
    c = doctor.check_openssl()
    assert c.status == "OK" and c.fix is None and "P-256" in c.summary
    assert "OpenSSL" in c.summary or "LibreSSL" in c.summary


def _fake(monkeypatch, version_out, genkey_rc=0):
    monkeypatch.setattr("hera.certs.shutil.which", lambda n: "/fake/openssl")

    def run(argv, **kw):
        assert isinstance(argv, list) and not kw.get("shell", False)
        if argv[1] == "version":
            return subprocess.CompletedProcess(argv, 0 if version_out else 1, version_out, b"")
        return subprocess.CompletedProcess(argv, genkey_rc, b"", b"nope")
    monkeypatch.setattr(doctor.subprocess, "run", run)
    monkeypatch.setattr("hera.certs.subprocess.run", run)


def test_warn_when_openssl_cannot_report_a_version(monkeypatch):
    _fake(monkeypatch, b"")
    c = doctor.check_openssl()
    assert c.status == "WARN" and "version" in c.summary and c.fix


def test_warn_when_the_key_cannot_be_made(monkeypatch):
    _fake(monkeypatch, b"LibreSSL 2.8.3\n", genkey_rc=1)
    c = doctor.check_openssl()
    assert c.status == "WARN" and "LibreSSL 2.8.3" in c.summary and "P-256" in c.summary and c.fix


def test_flavour_is_detected(monkeypatch):
    from hera import certs
    _fake(monkeypatch, b"LibreSSL 3.3.6\n")
    assert certs.openssl_version("/fake/openssl") == ("LibreSSL", "LibreSSL 3.3.6")
    _fake(monkeypatch, b"OpenSSL 3.0.13 30 Jan 2024 (Library: OpenSSL 3.0.13 30 Jan 2024)\n")
    assert certs.openssl_version("/fake/openssl")[0] == "OpenSSL"


def test_the_check_is_in_collect(monkeypatch):
    assert "openssl" in [c.id for c in doctor.collect()]
