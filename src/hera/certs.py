"""Certificate helper for pairing machines (R9.2): one ECDSA P-256 key and a self-signed certificate per machine.

Stdlib ``ssl`` cannot create certificates, so this calls the ``openssl`` command-line tool (OpenSSL or macOS's
LibreSSL) through ``subprocess`` with an argument list, never a shell string. It runs no network. The private
key is created with mode 0600 directly (``os.open``), so there is no window where it is readable by others.
The fingerprint is computed here in Python from the certificate bytes; openssl's own text output is never trusted.
Nothing calls this module yet; R9.3 wires it into the CLI.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import os
import re
import shutil
import subprocess
from pathlib import Path

from . import paths

NAME_RE = re.compile(r"[a-z0-9-]{1,32}")
CURVE = "prime256v1"          # the name OpenSSL and LibreSSL both use for NIST P-256
DAYS = 3650
TIMEOUT = 30
# markers only at the start of a line, as OpenSSL reads them (a mid-line one is comment text)
_PEM = re.compile(r"^-----BEGIN CERTIFICATE-----[ \t\r]*\n(.*?)^-----END CERTIFICATE-----", re.S | re.M)


class CertError(Exception):
    """Something the owner can act on, in plain words."""


def find_openssl() -> str | None:
    """The ``openssl`` found on PATH, or None."""
    return shutil.which("openssl")


def openssl_version(exe: str) -> tuple[str, str | None]:
    """(flavour, version text): flavour is 'OpenSSL', 'LibreSSL' or 'unknown'; text is the program's own line."""
    try:
        r = subprocess.run([exe, "version"], capture_output=True, timeout=TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return "unknown", None
    line = r.stdout.decode("utf-8", "replace").strip().splitlines()
    text = line[0] if line else None
    if r.returncode != 0 or not text:
        return "unknown", None
    low = text.lower()
    flavour = "LibreSSL" if "libressl" in low else "OpenSSL" if "openssl" in low else "unknown"
    return flavour, text


def check_name(name: str) -> str:
    if not isinstance(name, str) or NAME_RE.fullmatch(name) is None:
        raise CertError("a name must be 1 to 32 characters: lower-case letters a-z, digits 0-9 and '-'")
    return name


def _run(argv: list[str]) -> bytes:
    try:
        r = subprocess.run(argv, capture_output=True, timeout=TIMEOUT)
    except (OSError, subprocess.SubprocessError) as e:
        raise CertError(f"could not run openssl: {type(e).__name__}") from e
    if r.returncode != 0:
        raise CertError("openssl failed: " + r.stderr.decode("utf-8", "replace").strip()[:300])
    return r.stdout


def _write_new(path: Path, data: bytes, mode: int) -> None:
    """Create ``path`` (never overwrite) with exactly ``mode``. On a failed write the file this call
    created is removed again; a file that already existed is never touched."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, mode)           # a strict umask may only narrow the mode; make it exact
        with os.fdopen(fd, "wb") as f:
            fd = -1
            f.write(data)
    except BaseException:
        if fd != -1:
            os.close(fd)
        try:
            os.unlink(path)
        except OSError:
            pass
        raise


def make_keypair(name: str, dest_dir: Path | str | None = None) -> tuple[Path, Path]:
    """Make ``<name>.key`` (0600) and ``<name>.crt`` (0644) in ``dest_dir`` (default: certs_dir()).

    Returns (key_path, cert_path). Refuses a bad name or an existing file; never overwrites.
    """
    check_name(name)
    exe = find_openssl()
    if exe is None:
        raise CertError("openssl was not found on PATH (macOS ships one at /usr/bin/openssl; "
                        "Ubuntu/WSL2: `sudo apt install openssl`)")
    dest = Path(dest_dir) if dest_dir is not None else paths.certs_dir()
    dest.mkdir(parents=True, exist_ok=True)
    key_path, cert_path = dest / f"{name}.key", dest / f"{name}.crt"
    for p in (key_path, cert_path):
        if os.path.lexists(p):
            raise CertError(f"{p.name} already exists in {dest}; refusing to overwrite it")
    # The key is read from stdout, so it never exists as a file that anyone else could open.
    key_pem = _run([exe, "ecparam", "-genkey", "-name", CURVE, "-noout"])
    if b"PRIVATE KEY" not in key_pem:
        raise CertError("openssl did not produce a private key")
    _write_new(key_path, key_pem, 0o600)
    try:
        cert_pem = _run([exe, "req", "-x509", "-new", "-sha256", "-key", str(key_path),
                         "-subj", f"/CN=hera-{name}", "-days", str(DAYS)])
        if b"BEGIN CERTIFICATE" not in cert_pem:
            raise CertError("openssl did not produce a certificate")
        _write_new(cert_path, cert_pem, 0o644)
    except BaseException:
        try:                              # leave no half pair behind; only the key is ours to remove
            key_path.unlink()             # (a failed _write_new removes its own file, never another's)
        except OSError:
            pass
        raise
    return key_path, cert_path


def fingerprint(cert_path: Path | str) -> str:
    """SHA-256 of the certificate's DER bytes, as 64 lower-case hex characters. Computed here, not by openssl."""
    text = Path(cert_path).read_text(encoding="ascii", errors="replace")
    m = _PEM.search(text)
    if m is None:
        raise CertError("no PEM certificate found in the file")
    try:
        der = base64.b64decode("".join(m.group(1).split()), validate=True)
    except (binascii.Error, ValueError) as e:
        raise CertError("the certificate body is not valid base64") from e
    if not der:
        raise CertError("the certificate is empty")
    return hashlib.sha256(der).hexdigest()
