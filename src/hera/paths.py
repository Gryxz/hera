"""All locations derive from HERA_HOME; no absolute paths anywhere else (DA-4)."""
from __future__ import annotations
import os
from pathlib import Path


def hera_home() -> Path:
    env = os.environ.get("HERA_HOME")
    return Path(env).expanduser() if env else Path.home() / ".hera"


def db_path() -> Path:
    return hera_home() / "state.sqlite"


def config_path() -> Path:
    return hera_home() / "hera.toml"


def policy_dir() -> Path:
    return hera_home() / "policy"


def checks_dir() -> Path:
    return hera_home() / "checks"


def work_dir() -> Path:
    return hera_home() / "work"


def artifacts_dir() -> Path:
    """Content-addressed artifact store root (docs/ARTIFACTS.md section 4)."""
    return hera_home() / "artifacts"


def certs_dir() -> Path:
    """This computer's DHCA client certificate and key (coordinator.crt, coordinator.key); the key
    must be readable by its owner only."""
    return hera_home() / "certs"


def dhca_staging_dir() -> Path:
    """Worker outputs downloaded by the DHCA dispatcher, one folder per job, until the result is accepted
    (then copied into the artifact store and indexed) or rejected (then deleted)."""
    return hera_home() / "dhca-staging"


def cli_dir() -> Path:
    """Vendor CLI providers (DR-CLI-PROVIDERS 7.1): ``cli/<name>/bin/`` holds HERA's approved copy of
    the binary and ``cli/<name>/store/`` the vendor's own sign-in, which HERA never opens. Not created
    by ``ensure_layout``: only the ``hera cli`` commands create it, with mode 0700."""
    return hera_home() / "cli"


def cli_state_path() -> Path:
    """The CLI providers' state file (cooldown, sign-in needed, non-conformant binary hashes); it holds
    no secret. See ``hera.providers.cli_state``."""
    return hera_home() / "state" / "cli-state.json"


def ensure_layout() -> Path:
    home = hera_home()
    for p in (home, policy_dir(), checks_dir(), artifacts_dir(), artifacts_dir() / "sha256",
              artifacts_dir() / "tmp", home / "logs", work_dir()):
        p.mkdir(parents=True, exist_ok=True)
    return home
