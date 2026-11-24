"""Certificate helper (R9.2): real openssl when present, plus a fake subprocess to inspect how it is called."""
import base64
import hashlib
import os
import re
import shutil
import stat
import subprocess
import sys

import pytest

from hera import certs

needs_openssl = pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl not installed")
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")


@needs_openssl
@posix_only
def test_key_is_private_and_cert_is_readable(tmp_path):
    key, cert = certs.make_keypair("worker-1", tmp_path)
    assert key == tmp_path / "worker-1.key" and cert == tmp_path / "worker-1.crt"
    assert stat.S_IMODE(key.stat().st_mode) == 0o600
    assert stat.S_IMODE(cert.stat().st_mode) == 0o644


@needs_openssl
@posix_only
def test_key_mode_is_exact_under_a_strict_umask(tmp_path):
    old = os.umask(0o077)
    try:
        key, cert = certs.make_keypair("strict", tmp_path)
    finally:
        os.umask(old)
    assert stat.S_IMODE(key.stat().st_mode) == 0o600 and stat.S_IMODE(cert.stat().st_mode) == 0o644


@needs_openssl
def test_it_is_a_p256_certificate(tmp_path):
    key, cert = certs.make_keypair("p256", tmp_path)
    out = subprocess.run(["openssl", "x509", "-in", str(cert), "-noout", "-text"],
                         capture_output=True, text=True, check=True).stdout
    assert re.search(r"prime256v1|P-256", out)


@needs_openssl
def test_fingerprint_matches_an_independent_computation(tmp_path):
    _, cert = certs.make_keypair("fp", tmp_path)
    body = cert.read_text().split("-----BEGIN CERTIFICATE-----")[1].split("-----END CERTIFICATE-----")[0]
    expected = hashlib.sha256(base64.b64decode(body)).hexdigest()
    assert certs.fingerprint(cert) == expected and len(expected) == 64
    # and against openssl's own DER output
    der = subprocess.run(["openssl", "x509", "-in", str(cert), "-outform", "DER"], capture_output=True, check=True).stdout
    assert hashlib.sha256(der).hexdigest() == expected


def test_fingerprint_rejects_junk(tmp_path):
    f = tmp_path / "x.crt"
    f.write_text("not a certificate")
    with pytest.raises(certs.CertError):
        certs.fingerprint(f)
    f.write_text("-----BEGIN CERTIFICATE-----\n!!!notbase64!!!\n-----END CERTIFICATE-----\n")
    with pytest.raises(certs.CertError):
        certs.fingerprint(f)


@pytest.mark.parametrize("name", ["", "A", "has space", "under_score", "a/b", "../x", "x" * 33, "dot.name", "é", "a\nb"])
def test_bad_names_are_refused(tmp_path, name):
    with pytest.raises(certs.CertError):
        certs.make_keypair(name, tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_good_name_limits():
    assert certs.check_name("a") == "a" and certs.check_name("x" * 32) == "x" * 32 and certs.check_name("a-1")


@needs_openssl
def test_existing_files_are_never_overwritten(tmp_path):
    key, cert = certs.make_keypair("dup", tmp_path)
    before = (key.read_bytes(), cert.read_bytes())
    with pytest.raises(certs.CertError, match="already exists"):
        certs.make_keypair("dup", tmp_path)
    assert (key.read_bytes(), cert.read_bytes()) == before
    cert.unlink()                                  # only the key left: still refused, key untouched
    with pytest.raises(certs.CertError, match="already exists"):
        certs.make_keypair("dup", tmp_path)
    assert key.read_bytes() == before[0]


def test_default_directory_is_certs_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("HERA_HOME", str(tmp_path / "home"))
    if shutil.which("openssl") is None:
        pytest.skip("openssl not installed")
    key, _ = certs.make_keypair("dflt")
    assert key.parent == tmp_path / "home" / "certs"


def test_openssl_is_called_with_an_argv_list_and_no_shell(tmp_path, monkeypatch):
    calls = []

    def fake_run(argv, **kw):
        calls.append((argv, kw))
        assert isinstance(argv, list) and all(isinstance(a, str) for a in argv)
        assert not kw.get("shell", False)
        out = b"-----BEGIN EC PRIVATE KEY-----\nAAAA\n-----END EC PRIVATE KEY-----\n" if "ecparam" in argv else \
            b"-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n"
        return subprocess.CompletedProcess(argv, 0, out, b"")

    monkeypatch.setattr(certs.shutil, "which", lambda n: "/fake/openssl")
    monkeypatch.setattr(certs.subprocess, "run", fake_run)
    key, cert = certs.make_keypair("fake", tmp_path)
    assert len(calls) == 2 and all(c[0][0] == "/fake/openssl" for c in calls)
    assert "-name" in calls[0][0] and "prime256v1" in calls[0][0]
    assert key.exists() and cert.exists()


def test_a_failing_openssl_leaves_no_files(tmp_path, monkeypatch):
    def fake_run(argv, **kw):
        if "ecparam" in argv:
            return subprocess.CompletedProcess(argv, 0, b"-----BEGIN EC PRIVATE KEY-----\nAA\n-----END EC PRIVATE KEY-----\n", b"")
        return subprocess.CompletedProcess(argv, 1, b"", b"boom")

    monkeypatch.setattr(certs.shutil, "which", lambda n: "/fake/openssl")
    monkeypatch.setattr(certs.subprocess, "run", fake_run)
    with pytest.raises(certs.CertError, match="boom"):
        certs.make_keypair("bad", tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_missing_openssl_is_a_plain_error(tmp_path, monkeypatch):
    monkeypatch.setattr(certs.shutil, "which", lambda n: None)
    with pytest.raises(certs.CertError, match="not found"):
        certs.make_keypair("none", tmp_path)


def test_source_never_uses_a_shell():
    src = open(certs.__file__).read()
    assert "shell=True" not in src and "os.system" not in src
