import errno
import hashlib
import os
import ssl

import pytest

from hera import certs

pytestmark = pytest.mark.skipif(certs.find_openssl() is None, reason="needs openssl")


def test_failed_key_write_leaves_no_half_pair(tmp_path, monkeypatch):
    real_fdopen = os.fdopen

    class Full:
        def __init__(self, f):
            self.f = f

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self.f.close()

        def write(self, data):
            raise OSError(errno.ENOSPC, "No space left on device")

    with monkeypatch.context() as m:
        m.setattr(certs.os, "fdopen", lambda fd, mode="r", *a, **k: Full(real_fdopen(fd, mode, *a, **k)))
        with pytest.raises(OSError):
            certs.make_keypair("worker", tmp_path)
    assert sorted(p.name for p in tmp_path.iterdir()) == []


def test_cleanup_keeps_a_cert_this_call_did_not_create(tmp_path, monkeypatch):
    real_run = certs._run
    theirs = tmp_path / "worker.crt"

    def run(argv):
        out = real_run(argv)
        if argv[1] == "req":
            theirs.write_bytes(b"someone else's file")  # appears after the exists check
        return out

    monkeypatch.setattr(certs, "_run", run)
    with pytest.raises((FileExistsError, certs.CertError)):
        certs.make_keypair("worker", tmp_path)
    assert theirs.exists() and theirs.read_bytes() == b"someone else's file"


def test_fingerprint_matches_the_certificate_ssl_loads(tmp_path):
    _, crt = certs.make_keypair("worker", tmp_path)
    pem = crt.read_text()
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.load_verify_locations(cafile=str(crt))
    der = ssl.PEM_cert_to_DER_cert(pem)
    assert der in ctx.get_ca_certs(binary_form=True)
    # HERA ignores a mid-line marker. OpenSSL versions differ in how they enumerate malformed PEM.
    crt.write_text("note: -----BEGIN CERTIFICATE-----AAAA-----END CERTIFICATE-----\n" + pem)
    ctx2 = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    try:
        ctx2.load_verify_locations(cafile=str(crt))
    except ssl.SSLError:
        pass
    else:
        assert ctx2.get_ca_certs(binary_form=True) == [der]
    assert certs.fingerprint(crt) == hashlib.sha256(der).hexdigest()
