"""``hera doctor``: a plain-language report on whether this machine can run HERA.

Offline by design: it reads local files and runs local programs (``git --version``, ``node --version``),
never opens a connection and never prints a key. Each check is OK, WARN (works, but look at this) or
FAIL (something HERA needs is missing); the exit code is 1 if any check FAILs. The matrix it refers to
is docs/COMPATIBILITY.md; what each line means and what to do is docs/TROUBLESHOOTING.md.

``hera doctor --report`` also writes a plain-text file for the owner to send when stuck. Everything in it
goes through ``redact``: the home directory becomes ``~``, the values of environment variables named like a
key, token, secret or password are never written, and anything shaped like an API key is hidden.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import platform
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import tomllib
import urllib.parse
from dataclasses import asdict, dataclass
from pathlib import Path

from . import __version__, compat, config, paths, sandbox
from .store import db

MIN_PYTHON = (3, 11)
MIN_GIT = (2, 28)          # what the tests exercise (`git init -b`); the code's own flags need 2.13
HARD_MIN_GIT = (2, 13)     # `rev-parse --absolute-git-dir`; below this HERA cannot work
OK, WARN, FAIL = "OK", "WARN", "FAIL"
GB = 1024 ** 3
DISK_WARN_GB, DISK_FAIL_GB = 20, 2   # local models are 5-10 GB each; artifacts grow over time
BWRAP_BLOCKED_FIX = (
    "Ubuntu 24.04+ blocks the sandbox by default. To allow it, an administrator can run "
    "`sudo sysctl -w kernel.apparmor_restrict_unprivileged_userns=0`; this weakens a system protection, so decide "
    "first (see docs/TROUBLESHOOTING.md). Debian: `sudo sysctl -w kernel.unprivileged_userns_clone=1`")
SETUP_FIX_MAC = "from the HERA folder, run `./scripts/setup-mac.sh` (it offers a `hera` shortcut)"
SETUP_FIX = ("from the HERA folder, run `./scripts/setup-linux.sh` (on Windows, use WSL2 and run it inside Ubuntu); "
             "by hand: `python3 -m venv .venv && . .venv/bin/activate && pip install -e .`")

# Rows of docs/COMPATIBILITY.md: how much of each is backed by a real run (CI) rather than reading code.
_ROW_NOTE = {
    "macOS Apple Silicon": "supported (macOS CI runner)",
    "macOS Intel": "supported-untested (same code as Apple Silicon, no Intel runner)",
    "Linux x86_64": "supported (Linux CI runner)",
    "Linux arm64": "supported-untested (same code as x86_64, no arm64 runner)",
    "WSL2": "supported-untested (never run on WSL2 by the authors)",
    "native Windows": "offline commands only: sandboxed runs are refused (simulated, never run on Windows)",
}


@dataclass(frozen=True)
class Check:
    id: str
    status: str
    summary: str
    fix: str | None = None


def _ver(t: tuple) -> str:
    return ".".join(str(x) for x in t)


# ---- the individual checks ---------------------------------------------------------------
def check_os(info: compat.PlatformInfo) -> Check:
    row = info.matrix_row
    arch = info.machine or "unknown CPU"
    if row is None:
        return Check("os", FAIL, f"{sys.platform} on {arch} is not a row of the support matrix",
                     "use macOS, Linux or WSL2 (see docs/COMPATIBILITY.md)")
    if row == "native Windows":
        return Check("os", WARN, f"{row}: {_ROW_NOTE[row]}", "run HERA inside WSL2: `wsl --install`, "
                     "then install HERA in the Linux shell, with repos and HERA_HOME on the Linux file system")
    return Check("os", OK, f"{row}: {_ROW_NOTE[row]}")


def check_python(info: compat.PlatformInfo) -> Check:
    v = info.python
    if v[:2] < MIN_PYTHON:
        return Check("python", FAIL, f"Python {_ver(v)}; HERA needs {_ver(MIN_PYTHON)} or newer (tomllib)",
                     "install Python 3.11 or 3.13 and recreate the virtual environment")
    return Check("python", OK, f"Python {_ver(v)}")


def _git_version() -> tuple[str | None, tuple[int, ...] | None]:
    exe = shutil.which("git")
    if exe is None:
        return None, None
    try:
        r = subprocess.run([exe, "--version"], capture_output=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return exe, None
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", r.stdout.decode("ascii", "replace"))
    return exe, (tuple(int(x or 0) for x in m.groups()) if m else None)


def check_git() -> Check:
    exe, ver = _git_version()
    if exe is None:
        return Check("git", FAIL, "git was not found on PATH",
                     "install git (macOS: `xcode-select --install`; Linux: run `./scripts/setup-linux.sh`, "
                     "or `sudo apt install git` on Debian/Ubuntu)")
    if ver is None:
        return Check("git", FAIL, "git is on PATH but `git --version` could not be read",
                     "reinstall git and check that `git --version` works")
    if ver[:2] < HARD_MIN_GIT:
        return Check("git", FAIL, f"git {_ver(ver)} is too old (HERA's git calls need {_ver(HARD_MIN_GIT)}+)",
                     "upgrade git to 2.28 or newer")
    if ver[:2] < MIN_GIT:
        return Check("git", WARN, f"git {_ver(ver)}: works in principle, but the tests need {_ver(MIN_GIT)}+",
                     "upgrade git to 2.28 or newer")
    return Check("git", OK, f"git {_ver(ver)}")


def check_sandbox(info: compat.PlatformInfo) -> Check:
    if info.os_family == "windows":
        return Check("sandbox", FAIL, "native Windows has no sandbox mechanism; `hera run`, `hera verify` and "
                     "check validation refuse to run", "run HERA inside WSL2: `wsl --install`, then use HERA there")
    mech = sandbox.detect_mechanism()
    if mech != "none":
        return Check("sandbox", OK, f"sandbox mechanism: {mech}")
    if info.os_family == "macos":
        return Check("sandbox", FAIL, "/usr/bin/sandbox-exec is missing or not executable, so there is no sandbox",
                     "use a standard macOS install (sandbox-exec ships with the system)")
    if info.os_family == "linux":
        if shutil.which("bwrap"):
            return Check("sandbox", FAIL, "bubblewrap is installed but cannot start (unprivileged user namespaces "
                         "are probably blocked, or this is a restricted container)",
                         BWRAP_BLOCKED_FIX)
        return Check("sandbox", FAIL, "no sandbox mechanism: bubblewrap (bwrap) is not installed",
                     "install bubblewrap: run `./scripts/setup-linux.sh`, or `sudo apt install bubblewrap` "
                     "(Fedora: `sudo dnf install bubblewrap`)")
    return Check("sandbox", FAIL, f"no sandbox mechanism exists for {sys.platform}", "use macOS, Linux or WSL2")


def check_node() -> Check:
    from .oracle import nodeenv
    fix = "install Node.js 22.6 or newer from nodejs.org (only needed for JavaScript/TypeScript checks)"
    path = nodeenv.find_node()
    if path is None:
        return Check("node", WARN, "Node.js not found (optional: only the node check adapter needs it)", fix)
    info = nodeenv.node_info(path)
    if info.version is None:
        return Check("node", WARN, "node is on PATH but did not report a version", fix)
    if not info.usable:
        return Check("node", WARN, f"Node.js {_ver(info.version)} is too old for node checks "
                     f"(needs {_ver(nodeenv.MIN_NODE)[:-2]}+)", fix)
    ts = "TypeScript type stripping works" if info.ts_flags is not None else "no TypeScript type stripping"
    return Check("node", OK, f"Node.js {_ver(info.version)} ({ts})")


def check_pytest() -> Check:
    """pytest importable in HERA's own Python: native pytest checks (the default adapter) run with it. Runs nothing."""
    import importlib.util
    if importlib.util.find_spec("pytest") is None:
        return Check("pytest", WARN, f"pytest is not importable in HERA's Python ({sys.executable}); "
                     "native pytest checks (the default adapter) cannot run",
                     f"{sys.executable} -m pip install 'pytest>=8'")
    try:
        import pytest
        ver = getattr(pytest, "__version__", "unknown version")
    except Exception:  # noqa: BLE001 - found but broken: say so, never crash doctor
        return Check("pytest", WARN, f"pytest is installed in HERA's Python ({sys.executable}) but failed to import",
                     f"{sys.executable} -m pip install --force-reinstall 'pytest>=8'")
    return Check("pytest", OK, f"pytest {ver}")


def check_openssl() -> Check:
    """The ``openssl`` program (OpenSSL or macOS's LibreSSL) can make the ECDSA P-256 key pairing needs. No network."""
    from . import certs
    fix = ("install openssl (macOS has one at /usr/bin/openssl; Ubuntu or WSL2: `sudo apt install openssl`); "
           "only needed to pair a second machine")
    exe = certs.find_openssl()
    if exe is None:
        return Check("openssl", WARN, "openssl not found (optional: only needed to pair a second machine)", fix)
    flavour, text = certs.openssl_version(exe)
    if text is None:
        return Check("openssl", WARN, f"openssl is on PATH ({exe}) but did not report a version",
                     "reinstall openssl and check that `openssl version` works")
    import tempfile
    try:
        with tempfile.TemporaryDirectory(prefix="hera-openssl-") as d:
            key = os.path.join(d, "probe.key")
            r = subprocess.run([exe, "ecparam", "-genkey", "-name", certs.CURVE, "-noout", "-out", key],
                               capture_output=True, timeout=30)
            ok = r.returncode == 0 and os.path.isfile(key) and b"PRIVATE KEY" in open(key, "rb").read()
    except (OSError, subprocess.SubprocessError):
        ok = False
    if not ok:
        return Check("openssl", WARN, f"{text} cannot make an ECDSA P-256 key",
                     "install a newer openssl (macOS: use /usr/bin/openssl; Ubuntu or WSL2: `sudo apt install openssl`)")
    return Check("openssl", OK, f"{text} ({flavour}) can make an ECDSA P-256 key")


def check_proxy() -> Check:
    """HERA's gateway never uses ambient proxy settings. Say so when they are set, so a proxy-only
    network shows up here and not only as a 'transport error' on the first remote send."""
    from .privacy.gateway import PROXY_ENV
    ambient = [k for k in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")
               if os.environ.get(k, "").strip()]
    proxy = os.environ.get(PROXY_ENV, "").strip()
    try:
        scheme = urllib.parse.urlsplit(proxy).scheme.lower() if proxy else ""
    except ValueError:
        scheme = ""
    if proxy and scheme not in ("http", "https"):
        return Check("proxy", WARN, f"{PROXY_ENV} is set but is not an http:// or https:// URL, so HERA ignores "
                     "it and remote providers connect directly",
                     f"write it as a URL, for example `export {PROXY_ENV}=http://host:port`")
    if proxy and scheme == "https":
        return Check("proxy", WARN, f"{PROXY_ENV} is an https:// proxy URL, which HERA does not support: "
                     "remote providers will not be reached",
                     f"write the proxy as http://host:port (the connection to the provider inside it is "
                     f"still encrypted), for example `export {PROXY_ENV}=http://host:port`")
    if proxy:
        return Check("proxy", OK, f"{PROXY_ENV} is set: remote https providers go through that proxy; "
                     "local models never do")
    if ambient:
        return Check("proxy", WARN, f"{', '.join(ambient)} is set, but HERA ignores ambient proxy settings, "
                     "so remote providers connect directly",
                     f"if this network only allows egress through the proxy, set {PROXY_ENV} to the same URL")
    return Check("proxy", OK, "no proxy configured (HERA connects directly)")


def check_gateway() -> Check:
    """Which transport the privacy gateway uses (DR-RUST-2 section 4.5): the ``hera-gateway`` child
    (``transport: rust``) or the Python one (``transport: python``). Under ``HERA_GATEWAY=auto`` a
    missing binary is fine; a binary that is there but cannot be used is worth a look, because sends
    then fall back to Python. Under ``HERA_GATEWAY=rust`` an unusable child refuses every send. May start
    the child to ask its version; opens no connection."""
    from .privacy import native
    build_fix = ("build it from the HERA folder with `cd rust && cargo build --release --locked -p hera-gateway` "
                 "and set HERA_GATEWAY_BIN to rust/target/release/hera-gateway")
    info = native.describe()
    mode, binary = info["mode"], _tilde(info["binary"])
    why = info.get("reason", "").replace(info["binary"], binary)
    rebuild = ("rebuild it without `--features test-seams`: that build is for tests only"
               if native.TEST_SEAMS in why else build_fix)
    if info["transport"] == "rust":
        summary = f"transport: rust (hera-gateway {info['version']}, HERA_GATEWAY={mode})"
        if "proxy" not in info:
            return Check("gateway", OK, summary)
        return Check("gateway", WARN if mode == "rust" else OK,
                     f"{summary}; with {native.PROXY_ENV} set, {info['proxy']}",
                     "set HERA_GATEWAY=auto or HERA_GATEWAY=python")
    if mode == "python":
        return Check("gateway", OK, "transport: python (HERA_GATEWAY=python)")
    if mode not in native.MODES:
        return Check("gateway", FAIL, f"transport: rust, refusing every send: HERA_GATEWAY={mode[:40]!r} "
                     "is not auto, rust or python", "set HERA_GATEWAY to auto, rust or python")
    if mode == "rust":
        return Check("gateway", FAIL, f"transport: rust, but the hera-gateway child cannot be used, so every "
                     f"send is refused: {why}", f"{rebuild}, or set HERA_GATEWAY=auto")
    if not os.path.isfile(info["binary"]):
        return Check("gateway", OK, "transport: python (no hera-gateway binary; it is optional for now)")
    return Check("gateway", WARN, f"transport: python, because hera-gateway at {binary} cannot be used: "
                 f"{why}", rebuild)


def check_filesystem(label: str, directory: Path, info: compat.PlatformInfo) -> Check:
    mount = compat.is_windows_mount(directory, info.is_wsl2)
    if mount:
        return Check(f"fs:{label}", WARN, f"{label} ({directory}) is on a Windows drive mounted in WSL2: slow, "
                     "no real permissions, case-insensitive", "move it onto the Linux file system "
                     "(for example under your home directory, ~/...) and point HERA_HOME or cd there")
    cs = compat.probe_case_sensitive(directory)
    if cs is None:
        return Check(f"fs:{label}", WARN, f"{label} ({directory}): could not test case-sensitivity "
                     "(no write access)", "check that you may write to that directory")
    if not cs:
        if info.os_family == "macos":                      # the macOS default: nothing for the owner to do
            return Check(f"fs:{label}", OK, f"{label} is on a case-insensitive file system (the macOS default; "
                         "HERA compares names case-folded)")
        fix = "put repositories and HERA_HOME on a case-sensitive file system (the Linux file system)"
        return Check(f"fs:{label}", WARN, f"{label} ({directory}) is on a case-insensitive file system", fix)
    return Check(f"fs:{label}", OK, f"{label} is on a case-sensitive file system")


CORRUPT_FIX = ("do NOT delete state.sqlite, do NOT run `hera init` over it and do not open or edit it with other "
               "tools: it holds HERA's spend and transmission records. Stop HERA, copy the whole HERA home "
               "folder somewhere safe, run `hera doctor --report` and send the report file")
_LAYOUT = ("policy", "checks", "artifacts", "logs", "work")     # what `hera init` (paths.ensure_layout) makes


def _integrity(conn: sqlite3.Connection) -> str | None:
    """None if ``PRAGMA integrity_check`` says ok, else its first message (it reads, never writes)."""
    rows = conn.execute("PRAGMA integrity_check").fetchall()
    first = str(rows[0][0]) if rows else "no answer"
    return None if first == "ok" else first[:200]


def check_home() -> Check:
    home = paths.hera_home()
    if not home.exists():
        return Check("home", WARN, f"HERA's home folder {home} does not exist yet (`hera init` has not been run)",
                     "run `hera init`")
    if not home.is_dir():
        return Check("home", FAIL, f"{home} is a file, but HERA needs a folder there",
                     f"rename or move that file (for example `mv {home} {home}.old`), then run `hera init`")
    if not os.access(home, os.W_OK | os.X_OK):
        return Check("home", FAIL, f"HERA cannot write to its home folder {home}",
                     f"give it back to your user: `sudo chown -R \"$(whoami)\" {home}`")
    missing = [n for n in _LAYOUT if not (home / n).is_dir()]
    if missing:
        return Check("home", WARN, f"`hera init` has not finished in {home} (missing: {', '.join(missing)})",
                     "run `hera init` (it only adds what is missing)")
    return Check("home", OK, f"HERA home {home} is set up")


def check_store() -> Check:
    p = paths.db_path()
    if not p.exists():
        return Check("store", WARN, f"no state store at {p}", "run `hera init`")
    try:
        c = sqlite3.connect(p.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            v = c.execute("PRAGMA user_version").fetchone()[0]
            integrity = None if v > db.SCHEMA_VERSION else _integrity(c)
        finally:
            c.close()
    except (sqlite3.Error, OSError, ValueError) as e:
        return Check("store", FAIL, f"the state store at {p} could not be read ({type(e).__name__})",
                     "check the file's permissions, or restore it from a backup")
    if v > db.SCHEMA_VERSION:
        return Check("store", FAIL, f"state store is schema {v}; this build understands {db.SCHEMA_VERSION}",
                     "update HERA to the version that wrote the store (do not edit the store)")
    if integrity is not None:
        return Check("store", FAIL, f"the state store at {p} is damaged (SQLite integrity check: {integrity})",
                     CORRUPT_FIX)
    if v < db.SCHEMA_VERSION:
        return Check("store", WARN, f"state store is schema {v}; this build is {db.SCHEMA_VERSION} and "
                     "migrates it on the next command", "run `hera status` (it migrates the store)")
    return Check("store", OK, f"state store schema {v} matches this build")


LABELS_FIX = "run `hera init`: it labels them (a backfill; nothing else changes)"


def _unlabelled(c: sqlite3.Connection) -> tuple[int, int]:
    """(receipts, hidden checks) without the sensitive never-leaving label that `hera init` writes
    (`verify.mint_receipt_labels`, `checkstore.mint_hidden_check_labels`): no label row, a looser
    class, or a stale content hash. Counts only; reads, never writes."""
    from .oracle.checkstore import HIDDEN_CHECK_LABEL_PREFIX
    from .oracle.verify import RECEIPT_LABEL_PREFIX
    hidden = c.execute(
        "SELECT COUNT(*) FROM checks k LEFT JOIN labels l ON l.artefact_id = ? || k.checkset_hash || ':' || k.id "
        "WHERE k.visibility = 'hidden' AND k.checkset_hash IS NOT NULL AND k.id IS NOT NULL "
        "AND (l.artefact_id IS NULL OR l.repo_class IS NOT 'sensitive' OR l.content_hash IS NOT k.sha256)",
        (HIDDEN_CHECK_LABEL_PREFIX,)).fetchone()[0]
    receipts = 0
    for text, cls, old in c.execute(
            "SELECT r.receipt_json, l.repo_class, l.content_hash FROM receipts r "
            "LEFT JOIN labels l ON l.artefact_id = ? || r.id WHERE r.id IS NOT NULL", (RECEIPT_LABEL_PREFIX,)):
        data = text.encode("utf-8") if isinstance(text, str) else bytes(text or b"")
        if cls != "sensitive" or old != hashlib.sha256(data).hexdigest():
            receipts += 1
    return receipts, hidden


def check_labels() -> Check:
    """Receipts and hidden checks recorded before they were labelled never-leaving (W4.5c): a count,
    and the command that backfills them. Never names a receipt or a check."""
    p = paths.db_path()
    if not p.exists():
        return Check("labels", OK, "no state store yet, so nothing to label")
    try:
        c = sqlite3.connect(p.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            v = c.execute("PRAGMA user_version").fetchone()[0]
            counted = None if v > db.SCHEMA_VERSION else _unlabelled(c)
        finally:
            c.close()
    except (sqlite3.Error, OSError, ValueError) as e:
        return Check("labels", WARN, f"could not count unlabelled receipts or hidden checks ({type(e).__name__})",
                     "see the `store` line")
    if counted is None:
        return Check("labels", WARN, "could not count unlabelled receipts or hidden checks (the store is newer "
                     "than this build)", "see the `store` line")
    receipts, hidden = counted
    if receipts or hidden:
        return Check("labels", WARN, f"{receipts} receipt{'s' if receipts != 1 else ''} and {hidden} hidden "
                     f"check{'s' if hidden != 1 else ''} are not yet labelled never-leaving", LABELS_FIX)
    return Check("labels", OK, "every receipt and hidden check is labelled never-leaving")


CONFIG_FIX = ("fix hera.toml at that place (compare with config/hera.example.toml); `hera host status` prints "
              "the full reason")
_CONFIG_KEY = re.compile(r"^([A-Za-z0-9_.\-]{1,80}): ")
_TOML_AT = re.compile(r"\(at line (\d+), column (\d+)\)$")


def _config_error_where(e: Exception) -> str:
    """Where hera.toml went wrong, never what it says: the line and column of a TOML syntax error, or the
    key path HERA's own messages start with. The rest of a message can quote a value, so it is never shown."""
    if isinstance(e, tomllib.TOMLDecodeError):             # first: it is also a ValueError
        line, col = getattr(e, "lineno", None), getattr(e, "colno", None)   # Python 3.14+
        if line is None:                                   # older: only the "(at line N, column M)" ending
            m = _TOML_AT.search(str(e))
            line, col = (m.group(1), m.group(2)) if m else (None, None)
        return f"TOMLDecodeError at line {line}, column {col}" if line is not None else "TOMLDecodeError"
    m = _CONFIG_KEY.match(str(e)) if isinstance(e, ValueError) else None
    return f"{type(e).__name__} in {m.group(1)}" if m else type(e).__name__


def check_provider() -> Check:
    cfg_path = paths.config_path()
    fix = f"copy config/hera.example.toml to {cfg_path}, fill in [providers.<name>], export the key variable"
    if not cfg_path.exists():
        return Check("provider", WARN, f"no hera.toml at {cfg_path}, so no provider is configured "
                     "(offline commands still work)", fix)
    try:
        cfg = config.load(cfg_path)
    except Exception as e:                                  # parse problem: say where, never the content
        return Check("provider", FAIL, f"hera.toml could not be read ({_config_error_where(e)})", CONFIG_FIX)
    ready, missing = [], []
    for name, spec in sorted(cfg.providers.items()):
        (ready if spec.local or (spec.key_env and os.environ.get(spec.key_env)) else missing).append(name)
    if ready:
        return Check("provider", OK, "providers ready: " + ", ".join(ready)
                     + ("; key not set for: " + ", ".join(missing) if missing else ""))
    if missing:
        names = ", ".join(f"{n} (${cfg.providers[n].key_env or '?'})" for n in missing)
        envs = sorted({cfg.providers[n].key_env for n in missing if cfg.providers[n].key_env})
        unnamed = [n for n in missing if not cfg.providers[n].key_env]
        steps = []
        if envs:
            steps.append("in the Terminal window you run HERA from, type "
                         + " and ".join(f"`export {e}=<your key>`" for e in envs))
        if unnamed:
            steps.append("in hera.toml, give " + ", ".join(f"[providers.{n}]" for n in unnamed)
                         + " a key_env = \"NAME_OF_THE_VARIABLE\" (the variable's name, never the key)")
        return Check("provider", WARN, f"providers configured but no key set: {names}",
                     "; ".join(steps) + ". Never paste a key into a chat, an email or any file "
                     "(never put keys in files); the report from `hera doctor --report` never contains it")
    return Check("provider", WARN, "hera.toml has no [providers.<name>] section", fix)


# ---- machine probes (small, local, replaced by the tests) ----------------------------------
def _sysctl(name: str) -> str | None:
    """``sysctl -n <name>`` (macOS), stripped; None if the name does not exist or sysctl cannot run."""
    exe = "/usr/sbin/sysctl" if os.path.exists("/usr/sbin/sysctl") else shutil.which("sysctl")
    if exe is None:
        return None
    try:
        r = subprocess.run([exe, "-n", name], capture_output=True, timeout=5, env={"LC_ALL": "C"})
    except (OSError, subprocess.SubprocessError):
        return None
    out = r.stdout.decode("ascii", "replace").strip()
    return out if r.returncode == 0 and out else None


def _read_meminfo() -> str | None:
    try:
        with open("/proc/meminfo", encoding="ascii", errors="replace") as fh:
            return fh.read()
    except OSError:
        return None


def _total_memory_bytes(os_family: str) -> int | None:
    if os_family == "macos":
        v = _sysctl("hw.memsize")
        return int(v) if v and v.isdigit() else None
    if os_family == "linux":
        m = re.search(r"^MemTotal:\s+(\d+)\s*kB", _read_meminfo() or "", re.MULTILINE)
        return int(m.group(1)) * 1024 if m else None
    return None


def _free_bytes(directory: Path) -> int | None:
    """Free space on the file system that holds ``directory`` (its nearest existing parent)."""
    d = Path(os.path.abspath(directory))
    while not d.exists() and d.parent != d:
        d = d.parent
    try:
        return shutil.disk_usage(d).free
    except OSError:
        return None


def _in_venv() -> bool:
    return sys.prefix != sys.base_prefix


def _which_hera() -> str | None:
    return shutil.which("hera")


# ---- the machine checks --------------------------------------------------------------------
def check_arch(info: compat.PlatformInfo) -> Check:
    m = (info.machine or "unknown").lower()
    if info.os_family != "macos":
        return Check("arch", OK, f"Python runs natively on this {info.machine or 'unknown'} CPU")
    translated = _sysctl("sysctl.proc_translated") == "1"
    arm_host = _sysctl("hw.optional.arm64") == "1"
    if translated or (m in ("x86_64", "amd64", "i386") and arm_host):
        return Check("arch", FAIL, "this is an Apple Silicon Mac, but Python is running under Rosetta as an "
                     "Intel program, so MLX and the local model cannot run",
                     "quit Terminal; in Finder open Applications > Utilities, select Terminal, choose File > Get "
                     "Info and untick \"Open using Rosetta\"; open Terminal again and check that `uname -m` "
                     "prints arm64; install an arm64 Python 3.11 or newer with `brew install python@3.12` (the Apple "
                     "Silicon Homebrew in /opt/homebrew) or the macOS installer from python.org; then "
                     + SETUP_FIX_MAC)
    if m in ("arm64", "aarch64"):
        return Check("arch", OK, "Python runs natively on Apple Silicon (arm64): MLX and local models can run")
    return Check("arch", OK, f"Intel Mac ({info.machine}): HERA runs; MLX local models need Apple Silicon")


# The marker the setup scripts put on the `hera` alias line they add; it must match MARK in
# scripts/setup-mac.sh and scripts/setup-linux.sh.
SETUP_MARK = "# added by HERA setup"
SHELL_RC_FILES = (".zshrc", ".bash_profile", ".bashrc")


def _alias_target(line: str) -> str | None:
    """The real path a setup-written `alias hera="'<path>'"` line points at (symlinks resolved), or None.
    The scripts write the folder as the shell spelled it (`pwd`), which may go through a symlink."""
    m = re.match(r"""\s*alias\s+hera=\"'(.*)'\"\s""", line)
    if not m:
        return None
    path = m.group(1).replace("'\\''", "'")                  # setup-linux.sh's '\'' escape for a quote
    path = re.sub(r'\\([\\"$`])', r"\1", path)              # setup-mac.sh's backslash escapes
    return os.path.realpath(path)


def _shortcut_rc(bindir: Path) -> Path | None:
    """The shell startup file holding the setup scripts' `hera` alias to this environment's `hera`, or None.
    Reads only those files' lines; an alias is invisible to a Python subprocess (shutil.which)."""
    spelled, target = str(bindir / "hera"), os.path.realpath(bindir / "hera")
    for name in SHELL_RC_FILES:
        rc = Path(os.path.expanduser("~")) / name
        try:
            with open(rc, encoding="utf-8", errors="replace") as fh:
                if any(SETUP_MARK in line and not line.lstrip().startswith("#")
                       and (spelled in line or _alias_target(line) == target) for line in fh):
                    return rc
        except OSError:
            continue
    return None


def check_install(info: compat.PlatformInfo) -> Check:
    fix = SETUP_FIX_MAC if info.os_family == "macos" else SETUP_FIX
    if not _in_venv():
        return Check("install", WARN, f"HERA is running from a shared Python ({sys.prefix}), not from its own "
                     "virtual environment, so other programs can break it", fix)
    exe = _which_hera()
    bindir = Path(sys.prefix) / ("Scripts" if info.os_family == "windows" else "bin")
    if info.os_family != "windows":
        fix = f"{fix}, or link it once: `mkdir -p ~/.local/bin && ln -sf {_tilde(bindir / 'hera')} ~/.local/bin/hera`"
    fix = (f"{fix}, or use the full path `{_tilde(bindir / 'hera')}`; last option, turn the environment on in "
           f"this window with `. {_tilde(bindir / 'activate')}` (needed in every new window)")
    if exe is None:
        rc = _shortcut_rc(bindir)
        if rc is not None:                                 # an alias: shutil.which cannot see it, the shell can
            return Check("install", OK, f"running from its own environment ({sys.prefix}); the `hera` shortcut "
                         f"is in {_tilde(rc)} (it works in Terminal windows opened after it was added)")
        return Check("install", WARN, "HERA is installed, but the `hera` command is not found in this window "
                     "(`hera: command not found`)", fix)
    try:
        inside = os.path.commonpath([os.path.realpath(exe), os.path.realpath(sys.prefix)]) \
            == os.path.realpath(sys.prefix)
    except ValueError:                                     # different drives (Windows)
        inside = False
    if not inside:
        return Check("install", WARN, f"the `hera` command in this window ({exe}) is a different copy of HERA "
                     f"from the one running now ({sys.prefix})",
                     "use one copy: " + fix)
    return Check("install", OK, f"running from its own environment ({sys.prefix}); `hera` points there")


def _tilde(path) -> str:
    """``path`` with the home directory shown as ``~`` (shorter to read and to copy)."""
    text = str(path)
    for h in _home_strings():
        if text == h or text.startswith(h + os.sep):
            return "~" + text[len(h):]
    return text


def check_disk() -> Check:
    home = paths.hera_home()
    free = _free_bytes(home)
    if free is None:
        return Check("disk", WARN, f"could not tell how much disk space is free where HERA keeps its files ({home})",
                     "check free space in Finder (Apple menu > About This Mac > More Info > Storage) or `df -h`")
    gb = free / GB
    where = f"{gb:.1f} GB free on the disk that holds {home}"
    clean = ("free up space: empty the Trash, remove large downloads, and see what HERA could remove with "
             "`hera artifact gc` (add `--apply` to remove it)")
    if gb < DISK_FAIL_GB:
        return Check("disk", FAIL, f"only {where}: HERA's database and runs can fail when the disk fills up", clean)
    if gb < DISK_WARN_GB:
        return Check("disk", WARN, f"{where}; under {DISK_WARN_GB} GB leaves little room for local models "
                     "(5-10 GB each) and HERA's artifacts", clean)
    return Check("disk", OK, where)


def _model_fit(gb: float) -> str:
    """A rough rule: at 4-bit a model needs about 0.6 GB per billion parameters plus room for the system."""
    for limit, text in ((8, "only small models (about 1-3B parameters at 4-bit)"),
                        (16, "models up to about 4B parameters at 4-bit"),
                        (24, "models up to about 8-9B parameters at 4-bit (like the default Qwen 9B 4-bit)"),
                        (48, "models up to about 14B parameters at 4-bit"),
                        (96, "models up to about 32B parameters at 4-bit")):
        if gb < limit - 0.5:
            return text
    return "models up to about 70B parameters at 4-bit"


def check_memory(info: compat.PlatformInfo) -> Check:
    total = _total_memory_bytes(info.os_family)
    if total is None:
        return Check("memory", OK, "could not read the total memory (only matters for local models)")
    gb = total / GB
    return Check("memory", OK, f"{gb:.0f} GB of memory: fits {_model_fit(gb)}")


def _exe_found(exe: str) -> str | None:
    """The path ``exe`` runs as, or None: a name is looked up on PATH, a path must be an executable file."""
    if os.sep in exe or (os.altsep and os.altsep in exe) or exe.startswith("~"):
        p = os.path.expanduser(exe)
        return p if os.path.isfile(p) and os.access(p, os.X_OK) else None
    return shutil.which(exe)


def _model_refusal(model: str, file_only: bool) -> str:
    """Why the host would refuse ``model`` at start (modelpolicy.check_model, which render_launch runs), or
    "" when it would not. Cheap: it checks the path, the folder's contents and models.lock by format and
    size, but does not hash the weights (several GB); the host checks every digest when it starts."""
    from . import modelpolicy
    try:
        path = modelpolicy.resolve_model_path(model)
        if path.is_dir():
            if file_only:
                raise modelpolicy.ModelRefused(f"{path.name}: is a folder; this runtime takes one local model file")
            files = modelpolicy._weight_files(path)
        else:
            files = [path]
        data = modelpolicy.load_lock()
        if data is None:
            raise modelpolicy.ModelRefused(f"there is no {modelpolicy.LOCK_NAME} in HERA_HOME, so no model may "
                                           "be loaded")
        listed = {(e["format"], e["size"]) for e in data["models"].values()}
        for f in files:
            if (modelpolicy._suffix_format(f), f.stat().st_size) not in listed:
                raise modelpolicy.ModelRefused(f"{f.name}: is not listed in {modelpolicy.LOCK_NAME}")
    except modelpolicy.ModelRefused as e:
        return str(e)
    except OSError as e:
        return f"the model cannot be read ({type(e).__name__})"
    return ""


MODEL_FIX = ("download the model as normal files into a folder of its own (`hf download <repo id> --local-dir "
             "~/models/<name>`), run `hera model add ~/models/<name>`, then set model = \"<absolute path of that "
             "folder or file>\" under [local_model] in hera.toml")


def _install_hint(port_id: str) -> str:
    if port_id == "mlx":                                  # an absolute path: works from any folder
        return (f"install MLX into HERA's environment: `. {_tilde(Path(sys.prefix) / 'bin' / 'activate')} && "
                "pip install mlx-lm` (then `mlx_lm.server` is on PATH in that window)")
    return _INSTALL_HINT.get(port_id, "install it")


_INSTALL_HINT = {"llama.cpp": "install llama.cpp (Mac: `brew install llama.cpp`), or set "
                              "[local_model.runtimes.\"llama.cpp\"] executable = \"<path of llama-server>\"",
                 "ollama": "install Ollama (Mac: `brew install ollama`)",
                 "vllm": "install vLLM into HERA's environment: `pip install vllm` (Linux with an NVIDIA GPU)"}


def check_local_model(info: compat.PlatformInfo) -> Check:
    """Is the configured local model host startable: does its program exist, is the model there? It never
    starts the host and never opens a port; `hera host check` does the real test."""
    from . import modelhost, runtimes
    optional = "no local model is set up (optional: needed only for local models; see docs/MODELHOST.md)"
    how = ("optional: to use one, add runtime = \"mlx\" and model = \"<absolute path of the MLX model folder>\" "
           "(added with `hera model add`) under [local_model] in hera.toml (docs/MODELHOST.md, \"First real runs\")")
    cfg_path = paths.config_path()
    cfg = None
    if not cfg_path.exists():
        settings = modelhost.HostSettings()
    else:
        try:
            cfg = config.load(cfg_path)
            settings = modelhost.HostSettings.from_config(cfg)
        except Exception as e:                              # never print the file's content
            return Check("local_model", FAIL, f"hera.toml could not be read ({_config_error_where(e)}), so the "
                         "local model settings are unknown", CONFIG_FIX)
    if not settings.command:
        # A provider marked local = true talks to a server the user starts (mlx_lm.server, LM Studio,
        # Ollama...), so HERA does not need to start one itself.
        own = [(n, p) for n, p in sorted((cfg.providers if cfg else {}).items()) if p.local]
        if own:
            name, p = own[0]
            return Check("local_model", OK, f"provider {name} uses a local server you start yourself "
                         f"({config._public_url(p.url)}); no [local_model] host needed")
        # Worth a look on Apple Silicon, where the local MLX model is part of the plan; elsewhere just a note.
        return Check("local_model", WARN if info.is_apple_silicon else OK, optional,
                     how if info.is_apple_silicon else None)
    if settings.runtime == runtimes.EXTERNAL:
        return _unattached(cfg, settings) or Check("local_model", OK, f"runtime external: HERA uses a server you start yourself on port "
                     f"{settings.port}; `hera host check` tests it")
    if settings.runtime == runtimes.AUTO:                 # the same choice `hera host start` makes (read only)
        rec = runtimes.probe_record()
        sel = runtimes.select_ports(rec, runtimes.ModelSpec(settings.model, settings.model_format,
                                                            settings.model_thinks))
        if sel.pick is None:
            if rec.runtimes is None:
                return Check("local_model", WARN, "runtime = \"auto\": could not tell which runtimes are installed "
                             "(the runtime probe failed)", "see `hera host runtimes`")
            first = next((v.port_id for v in sel.ranked if v.status == "not_installed"), None)
            return Check("local_model", FAIL, f"runtime = \"auto\" would pick nothing: {sel.why}",
                         _install_hint(first) if first else "no runtime here is compatible; see `hera host runtimes`")
        return _unattached(cfg, settings) or Check(
            "local_model", OK, f"runtime auto picks {runtimes.BY_ID[sel.pick].display_name} "
            "(not started; `hera host check` tests it)")
    if settings.runtime:
        port = runtimes.BY_ID[settings.runtime]
        override = dict(settings.runtime_overrides).get(port.id, runtimes.PortOverride())
        exe = override.executable or port.argv[0]
        if _exe_found(exe) is None:
            return Check("local_model", FAIL, f"[local_model] uses {port.display_name}, but its program "
                         f"`{os.path.basename(exe)}` was not found", _install_hint(port.id))
        if port.needs_model_argument:                     # the same policy the host applies at start
            refused = _model_refusal(settings.model, port.model_is_local_file)
            if refused:
                return Check("local_model", FAIL, f"the host will refuse the model: {refused}", MODEL_FIX)
        return _unattached(cfg, settings) or Check(
            "local_model", OK, f"{port.display_name} is installed and its model is listed in models.lock "
            "(not started; `hera host check` tests it)")
    exe = settings.command[0]
    if _exe_found(exe) is None:
        return Check("local_model", FAIL, f"[local_model] command starts `{exe}`, which was not found",
                     "install that program, or correct `command = [...]` under [local_model] in hera.toml")
    args = list(settings.command)
    pairs = list(zip(args, args[1:]))
    pairs += [tuple(a.split("=", 1)) for a in args[1:] if a.startswith(("--model=", "-m="))]
    for flag, value in pairs:
        if flag in ("-m", "--model") and value.startswith(("/", "~", ".")) \
                and not Path(os.path.expanduser(value)).exists():
            return Check("local_model", FAIL, f"the model file {value} named in [local_model] command was not "
                         "found", "put the model file there, or correct the path in `command = [...]`")
    return _unattached(cfg, settings) or Check(
        "local_model", OK, f"the local model program {os.path.basename(exe)} is installed "
        "(not started; `hera host check` tests it)")


def _unattached(cfg, settings) -> Check | None:
    """WARN when no provider would use the host (`hera host check` then refuses); None when one does. Reads
    the configuration only."""
    from .providers import registry
    if cfg is None or registry.host_attachments(cfg):
        return None
    port = settings.port
    seen = sorted({url_origin(registry.effective_url(p)) for n, p in cfg.providers.items()
                   if p.tier == "local" and registry.effective_url(p)})
    return Check("local_model", WARN, f"the [local_model] host is on port {port}, but no provider of tier 'local' "
                 f"(kind openai_compat) points at http://127.0.0.1:{port}"
                 + (f" (local providers point at: {', '.join(seen)})" if seen else ""),
                 f"set `port = N` under [local_model] to the port your provider uses, or point a provider of "
                 f"tier 'local' at http://127.0.0.1:{port}/v1/chat/completions")


# ---- running and rendering -----------------------------------------------------------------
GROUPS = ((FAIL, "Needs fixing"), (WARN, "Worth a look"), (OK, "Good"))


def collect() -> list[Check]:
    info = compat.platform_info()
    return [check_os(info), check_arch(info), check_python(info), check_install(info), check_git(),
            check_sandbox(info), check_node(), check_pytest(), check_openssl(), check_proxy(), check_gateway(),
            check_filesystem("HERA_HOME", paths.hera_home(), info),
            check_filesystem("current directory", Path.cwd(), info),
            check_home(), check_store(), check_labels(), check_disk(), check_memory(info),
            check_provider(), check_local_model(info)]


def counts(checks: list[Check]) -> dict[str, int]:
    return {s: sum(c.status == s for c in checks) for s in (FAIL, WARN, OK)}


def verdict(checks: list[Check]) -> str:
    n = counts(checks)
    if n[FAIL]:
        return f"{n[FAIL]} thing{'s' if n[FAIL] > 1 else ''} to fix - start with the first one"
    return "HERA is ready" + (f" ({n[WARN]} worth a look)" if n[WARN] else "")


def render(checks: list[Check]) -> str:
    lines: list[str] = []
    for status, title in GROUPS:
        group = [c for c in checks if c.status == status]
        if not group:
            continue
        if lines:
            lines.append("")
        lines.append(f"{title} ({len(group)})")
        for c in group:
            lines.append(f"  {c.status:<5} {c.id:<22} {c.summary}")
            if c.fix and c.status != OK:
                lines.append(f"        fix: {c.fix}")
    n = counts(checks)
    lines.append("")
    lines.append(f"{'NOT READY' if n[FAIL] else 'ready'}: {n[FAIL]} FAIL, {n[WARN]} WARN "
                 "(offline commands need only Python and git; `hera run` and `hera verify` also need a sandbox)")
    lines.append(verdict(checks))
    return "\n".join(lines)


# ---- the report file (`hera doctor --report`) ----------------------------------------------
REPORT_NAME = "hera-doctor-report.txt"
# Only the supervisor's structured event log (small facts: ports, exit codes, reasons). modelhost.log is the
# model server's raw output and can hold prompt or code text, so it is never put in the report.
LOG_FILES = ("modelhost.jsonl",)
LOG_LINES = 20
HIDDEN = "[hidden]"
_SECRET_ENV = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH", re.IGNORECASE)
_KEY_SHAPES = re.compile(
    r"sk-[A-Za-z0-9_\-]{8,}|xai-[A-Za-z0-9_\-]{12,}|gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,}"
    r"|xox[abposr]-[A-Za-z0-9\-]{10,}|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_\-]{30,}|hf_[A-Za-z0-9]{16,}"
    r"|(?i:bearer)\s+[A-Za-z0-9._~+/\-]{8,}=*"
    r"|(?i:basic)\s+(?=[A-Za-z0-9+/]*[0-9+/=])[A-Za-z0-9+/]{8,}={0,2}")
_AUTH_HEADER = re.compile(r"(?i)\b((?:proxy-)?authorization|x-api-key|api-key)(\s*[:=]\s*)[^\r\n]*")
_URL = re.compile(r"\b([A-Za-z][A-Za-z0-9+.\-]*)://([^\s\"'<>`;,|]*)")
_USERINFO = re.compile(r"://[^/\s@]+@")
_LONG_TOKEN = re.compile(r"[A-Za-z0-9_\-+=]{32,}")
# `name = value`, `name: value`, `"name": "value"`, `--name=value`: the value is hidden when the name is
# secret-like by config's own rule (so `max_context_tokens` stays, `api_key` and `x-api-key` do not)
_ASSIGN = re.compile(r"([A-Za-z0-9_.\-]+)([\"']?\s*[=:]\s*[\"']?)([^\s&\"',;<>`]+)")


def _home_strings() -> list[str]:
    out = set()
    for h in (os.path.expanduser("~"), os.environ.get("HOME", "")):
        for v in (h, os.path.realpath(h) if h else ""):
            if v and len(v.rstrip(os.sep)) > 1:
                out.add(v.rstrip(os.sep))
    return sorted(out, key=len, reverse=True)


def url_origin(url: str) -> str:
    """Only ``scheme://host[:port]`` of a URL: user, password, path, query and fragment are dropped (a URL
    can carry credentials and path tokens)."""
    try:
        u = urllib.parse.urlsplit(url)
        host = u.hostname or ""
        port = f":{u.port}" if u.port else ""
    except ValueError:
        return HIDDEN
    if ":" in host:                                       # IPv6 literal
        host = f"[{host}]"
    return f"{u.scheme}://{host}{port}" if u.scheme else HIDDEN


def _entropy(token: str) -> float:
    n = len(token)
    return -sum(c / n * math.log2(c / n) for c in (token.count(ch) for ch in set(token)))


def _high_entropy(m: re.Match) -> str:
    t = m.group(0)
    digits, letters = sum(ch.isdigit() for ch in t), sum(ch.isalpha() for ch in t)
    return HIDDEN if digits >= 4 and letters >= 4 and _entropy(t) >= 3.5 else t


def redact(text: str, environ=None) -> str:
    """The report's one filter. Hidden: values of environment variables named like a key, token, secret or
    password; credentials in URLs (every URL is cut to scheme://host[:port]); Authorization and API-key
    headers; key-shaped strings; ``name = value`` pairs whose name is secret-like; long random-looking
    tokens. The home directory becomes ``~``."""
    environ = os.environ if environ is None else environ
    for name, value in environ.items():
        if _SECRET_ENV.search(name) and value and len(value) >= 6:
            text = text.replace(value, HIDDEN)
    text = _USERINFO.sub("://", text)
    text = _URL.sub(lambda m: url_origin(m.group(0)), text)
    text = _AUTH_HEADER.sub(lambda m: m.group(1) + m.group(2) + HIDDEN, text)
    text = _KEY_SHAPES.sub(HIDDEN, text)
    text = _LONG_TOKEN.sub(_high_entropy, text)
    text = _ASSIGN.sub(lambda m: m.group(1) + m.group(2) + HIDDEN if config._secret_like(m.group(1))
                       else m.group(0), text)
    for h in _home_strings():
        text = text.replace(h, "~")
    return text


def default_report_path() -> Path:
    desktop = Path.home() / "Desktop"
    if compat.os_family() == "macos" and desktop.is_dir():
        return desktop / REPORT_NAME
    return Path.cwd() / REPORT_NAME


def _git_commit() -> str:
    root = Path(__file__).resolve().parents[2]
    exe = shutil.which("git")
    if exe is None or not (root / ".git").exists():
        return "not a git checkout"
    try:
        r = subprocess.run([exe, "-C", str(root), "rev-parse", "--short", "HEAD"], capture_output=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return "unknown (git did not answer)"
    out = r.stdout.decode("ascii", "replace").strip()
    return out if r.returncode == 0 and out else "unknown (git rev-parse failed)"


def _store_schema() -> str:
    p = paths.db_path()
    if not p.exists():
        return f"no state store yet (this build: {db.SCHEMA_VERSION})"
    try:
        c = sqlite3.connect(p.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            v = c.execute("PRAGMA user_version").fetchone()[0]
        finally:
            c.close()
    except (sqlite3.Error, OSError, ValueError) as e:
        return f"unreadable ({type(e).__name__})"
    return f"{v} (this build: {db.SCHEMA_VERSION})"


def _hide_secret_args(args) -> list:
    """A command line with the value after any key/token/secret/password flag hidden."""
    out, hide = [], False
    for a in args:
        a = str(a)
        out.append(HIDDEN if hide else a)
        hide = bool(_SECRET_ENV.search(a)) and a.startswith("-") and "=" not in a
    return out


def _settings_lines() -> list[str]:
    cfg_path = paths.config_path()
    if not cfg_path.exists():
        return ["no hera.toml"]
    try:
        cfg = config.load(cfg_path)
        snap = config.snapshot_dict(cfg)                     # drops header values and key-named fields
    except Exception as e:
        return [f"hera.toml could not be read ({_config_error_where(e)})"]
    lm = dict(snap["local_model"])
    if "command" in lm:
        lm["command"] = _hide_secret_args(lm["command"])
    for rt in (lm.get("runtimes") or {}).values():
        if isinstance(rt, dict) and "extra_args" in rt:
            rt["extra_args"] = _hide_secret_args(rt["extra_args"])
    lines = ["[local_model] " + json.dumps(lm, sort_keys=True), "[models] " + json.dumps(snap["models"], sort_keys=True)]
    for name, p in snap["providers"].items():
        env = cfg.providers[name].key_env
        state = (f"key variable {env} is {'set' if os.environ.get(env) else 'NOT set'} (value never written)"
                 if env else "no key variable")
        lines.append(f"[providers.{name}] kind {p['kind']}, url {url_origin(p['url']) if p['url'] else '(empty)'}, model {p['model'] or '(empty)'}, "
                     f"tier {p['tier']}, local {p['local']}; {state}")
    return lines


def _log_tail(path: Path, n: int = LOG_LINES) -> list[str] | None:
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - 64 * 1024))
            data = fh.read()
    except OSError:
        return None
    return [ln[:500] for ln in data.decode("utf-8", "replace").splitlines()[-n:]]


def _path_summary() -> str:
    """How many PATH entries there are and whether the two that matter are on it; never the entries."""
    entries = [e for e in os.environ.get("PATH", "").split(os.pathsep) if e]
    norm = {os.path.normcase(os.path.realpath(e)) for e in entries}

    def on(d) -> str:
        return "yes" if os.path.normcase(os.path.realpath(d)) in norm else "no"
    venv_bin = (Path(sys.prefix) / "bin") if _in_venv() else Path(__file__).resolve().parents[2] / ".venv" / "bin"
    return (f"{len(entries)} entries; HERA's .venv/bin on it: {on(venv_bin)}; "
            f"/opt/homebrew/bin on it: {on('/opt/homebrew/bin')}")


def build_report(checks: list[Check]) -> str:
    info = compat.platform_info()
    mac = platform.mac_ver()[0] if info.os_family == "macos" else ""
    env_lines = [f"{k}={v}" for k, v in sorted(os.environ.items())
                 if (k.startswith("HERA_") or k in ("VIRTUAL_ENV", "SHELL", "HOMEBREW_PREFIX"))
                 and not _SECRET_ENV.search(k)]
    parts = ["HERA doctor report (send this file; it contains no keys)",
             "written: " + time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()),
             "", "== This machine ==",
             f"HERA version: {__version__}",
             f"HERA commit: {_git_commit()}",
             f"HERA code at: {Path(__file__).resolve().parent}",
             f"OS: {('macOS ' + mac + ' ') if mac else ''}{platform.platform()}",
             f"CPU: {info.machine} (matrix row: {info.matrix_row})",
             f"Python: {platform.python_version()} at {sys.executable} (own environment: {'yes' if _in_venv() else 'no'})",
             f"HERA home: {paths.hera_home()}",
             f"state store schema: {_store_schema()}",
             "environment: " + ("; ".join(env_lines) if env_lines else "(nothing HERA-related)"),
             "PATH: " + _path_summary(),
             "", "== hera doctor ==", render(checks),
             "", "== Settings from hera.toml (keys, secrets and header values left out) =="]
    parts += _settings_lines()
    for name in LOG_FILES:
        tail = _log_tail(paths.hera_home() / "logs" / name)
        if tail is None:
            continue
        parts += ["", f"== Log {name} (last {LOG_LINES} lines) =="] + (tail or ["(empty)"])
    return redact("\n".join(parts)) + "\n"


def write_report(checks: list[Check], target: str | None = None) -> Path:
    path = Path(os.path.expanduser(target)) if target else default_report_path()
    if path.is_dir():
        path = path / REPORT_NAME
    path.write_text(build_report(checks), encoding="utf-8", errors="backslashreplace")
    return path


def run(as_json: bool = False, report: str | None = None) -> int:
    """``report``: None for no report file, "" for the default place, else the file (or folder) to write."""
    checks = collect()
    failed = any(c.status == FAIL for c in checks)
    written, report_error = None, None
    if report is not None:
        try:
            written = write_report(checks, report or None)
        except OSError as e:
            report_error = f"could not write the report ({type(e).__name__}: {e.strerror or e})"
    if as_json:
        info = compat.platform_info()
        print(json.dumps({"ok": not failed, "matrix_row": info.matrix_row,
                          "platform": {"os_family": info.os_family, "machine": info.machine,
                                       "is_wsl2": info.is_wsl2, "is_apple_silicon": info.is_apple_silicon,
                                       "python": list(info.python)},
                          "checks": [asdict(c) for c in checks],
                          "counts": counts(checks), "verdict": verdict(checks),
                          "report": None if written is None else str(written)}, indent=2, sort_keys=True))
    else:
        print(render(checks))
    note = sys.stderr if as_json else sys.stdout
    if written is not None:
        print(f"\nreport written to {written}\nsend this file; it contains no keys", file=note)
    if report_error:
        print(f"error: {report_error}; try another place: `hera doctor --report <folder>`", file=sys.stderr)
        return 1
    return 1 if failed else 0
