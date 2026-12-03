"""State of the vendor-CLI providers (DR-CLI-PROVIDERS 6.6, 7.1, 8.4), kept in one JSON file at
``paths.cli_state_path()`` (``HERA_HOME/state/cli-state.json``).

What it holds, and nothing else: per provider name, a cooldown end after a usage limit, a "sign-in
needed" flag, the time of the last good call and the sign-in end date the owner was told; per binary
sha256, a non-conformant mark (with the tripwire kind) and the times of recent upload-cap trips.

It never holds a secret, a token, vendor text or task content: provider names and hashes are checked
against fixed patterns, a mark's kind comes from a fixed set, and every other value is a number,
a boolean or a date. A person may delete the file; doing so clears every cooldown and mark (doctor
and the registry also look for tripwire rows in the translog, section 6.6).

The file is never trusted blindly: a file that is not exactly this shape raises ``CliStateError``,
and the caller treats every CLI provider as absent until a person looks ("refuse rather than
degrade", section 3). Everything here is pure except ``load``, ``save`` and ``update``."""
from __future__ import annotations

import dataclasses
import json
import math
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .. import paths

FORMAT = "hera-cli-state/1"

# a provider name is a path component under paths.cli_dir(); keep it short and plain
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# tripwires that mark a binary hash (section 6.6); the vendor-token tripwire marks nothing
MARK_KINDS = frozenset({"tool_event", "tunnels", "refused_tunnels", "upload"})
UPLOAD_TRIPS_TO_MARK = 3
UPLOAD_TRIP_WINDOW_S = 24 * 3600


class CliStateError(ValueError):
    """The state file cannot be read as a CLI state; the message names no value from it."""


def valid_name(name: object) -> bool:
    return isinstance(name, str) and NAME_RE.fullmatch(name) is not None


def valid_sha256(sha: object) -> bool:
    return isinstance(sha, str) and SHA256_RE.fullmatch(sha) is not None


def _time(v: object) -> bool:
    if not isinstance(v, (int, float)) or isinstance(v, bool):
        return False
    try:
        return math.isfinite(v) and v >= 0
    except OverflowError:                # an int too large for a float is not a time
        return False


def _kind(kind: object) -> bool:
    return isinstance(kind, str) and kind in MARK_KINDS


@dataclass(frozen=True)
class ProviderState:
    cooldown_until: float = 0.0      # epoch seconds; 0 = no cooldown
    sign_in_needed: bool = False
    last_ok: float = 0.0             # epoch seconds of the last call that ended well; 0 = never
    sign_in_ends: str = ""           # "YYYY-MM-DD" or ""


@dataclass(frozen=True)
class CliState:
    providers: dict[str, ProviderState] = field(default_factory=dict)
    nonconformant: dict[str, str] = field(default_factory=dict)            # sha256 -> mark kind
    upload_trips: dict[str, tuple[float, ...]] = field(default_factory=dict)  # sha256 -> trip times


# -- checks ----------------------------------------------------------------------------------------
def _check_provider(name: object, ps: ProviderState) -> None:
    if not valid_name(name):
        raise CliStateError("a provider name in the CLI state is not a valid provider name")
    if not (_time(ps.cooldown_until) and _time(ps.last_ok) and isinstance(ps.sign_in_needed, bool)):
        raise CliStateError(f"CLI state for provider {name}: a time or flag has the wrong type")
    if not (ps.sign_in_ends == "" or (isinstance(ps.sign_in_ends, str) and DATE_RE.fullmatch(ps.sign_in_ends))):
        raise CliStateError(f"CLI state for provider {name}: sign_in_ends must be YYYY-MM-DD or empty")


def check(state: CliState) -> CliState:
    """``state`` itself, or ``CliStateError`` when any part is outside the allowed shape."""
    for name, ps in state.providers.items():
        if not isinstance(ps, ProviderState):
            raise CliStateError("CLI state: provider entries must be ProviderState")
        _check_provider(name, ps)
    for sha, kind in state.nonconformant.items():
        if not valid_sha256(sha) or not _kind(kind):
            raise CliStateError("CLI state: a non-conformant mark has a bad hash or kind")
    for sha, times in state.upload_trips.items():
        if not valid_sha256(sha) or not isinstance(times, tuple) or not all(_time(t) for t in times):
            raise CliStateError("CLI state: an upload trip entry has a bad hash or time")
    return state


# -- serialisation ---------------------------------------------------------------------------------
def to_json(state: CliState) -> bytes:
    check(state)
    doc = {"format": FORMAT,
           "providers": {n: dataclasses.asdict(ps) for n, ps in sorted(state.providers.items())},
           "nonconformant": dict(sorted(state.nonconformant.items())),
           "upload_trips": {s: list(t) for s, t in sorted(state.upload_trips.items())}}
    return json.dumps(doc, sort_keys=True, indent=1, allow_nan=False).encode("utf-8") + b"\n"


_PROVIDER_FIELDS = frozenset(f.name for f in dataclasses.fields(ProviderState))


def from_json(data: bytes) -> CliState:
    try:
        return _from_json(data)
    except CliStateError:
        raise
    except (RecursionError, TypeError, OverflowError, ValueError):
        # anything else a hostile or damaged file can provoke is still a refusal of the promised kind
        raise CliStateError("the CLI state file is not of the expected shape") from None


def _from_json(data: bytes) -> CliState:
    try:
        doc = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise CliStateError("the CLI state file is not valid JSON") from None
    if not isinstance(doc, dict) or doc.get("format") != FORMAT:
        raise CliStateError(f"the CLI state file is not of format {FORMAT}")
    if set(doc) != {"format", "providers", "nonconformant", "upload_trips"}:
        raise CliStateError("the CLI state file has missing or unknown sections")
    provs, marks, trips = doc["providers"], doc["nonconformant"], doc["upload_trips"]
    if not (isinstance(provs, dict) and isinstance(marks, dict) and isinstance(trips, dict)):
        raise CliStateError("the CLI state file's sections must be objects")
    providers = {}
    for name, raw in provs.items():
        if not isinstance(raw, dict) or not set(raw) <= _PROVIDER_FIELDS:
            raise CliStateError("the CLI state file has a provider entry of the wrong shape")
        providers[name] = ProviderState(**raw)
    for times in trips.values():
        if not isinstance(times, list):
            raise CliStateError("the CLI state file has an upload trip entry of the wrong shape")
    return check(CliState(providers=providers, nonconformant=dict(marks),
                          upload_trips={s: tuple(t) for s, t in trips.items()}))


# -- file ------------------------------------------------------------------------------------------
def load(path: Path | None = None) -> CliState:
    """The state in ``path`` (default ``paths.cli_state_path()``); an empty state when there is no file."""
    path = Path(path) if path is not None else paths.cli_state_path()
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return CliState()
    except OSError:
        raise CliStateError("the CLI state file cannot be read") from None
    return from_json(data)


def save(state: CliState, path: Path | None = None) -> None:
    """Write ``state`` atomically (a fresh temporary file, then a rename), file mode 0600. A folder
    it creates gets mode 0700; an existing folder keeps its mode. Two writers should go through
    ``update``, which holds the lock, or the later rename wins."""
    path = Path(path) if path is not None else paths.cli_state_path()
    data = to_json(state)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # a fresh name, created with O_EXCL and mode 0600: a planted file or link there is never followed
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{os.urandom(6).hex()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def update(change: Callable[[CliState], CliState], path: Path | None = None) -> CliState:
    """Load, apply ``change``, save, under an exclusive lock on a lock file beside the state, so two
    processes cannot lose each other's cooldown or mark. Returns the saved state."""
    import fcntl                       # POSIX only; imported here so this module loads everywhere
    path = Path(path) if path is not None else paths.cli_state_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path.with_name(path.name + ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        new = check(change(load(path)))
        save(new, path)
        return new
    finally:
        os.close(fd)                   # closing the descriptor releases the lock


# -- pure changes ----------------------------------------------------------------------------------
def _provider(state: CliState, name: str) -> ProviderState:
    if not valid_name(name):
        raise CliStateError("not a valid CLI provider name")
    return state.providers.get(name, ProviderState())


def _with_provider(state: CliState, name: str, ps: ProviderState) -> CliState:
    return dataclasses.replace(state, providers={**state.providers, name: ps})


def set_cooldown(state: CliState, name: str, until: float) -> CliState:
    """After a usage limit (section 8.4): no spawn for ``name`` before ``until``."""
    if not _time(until):
        raise CliStateError("a cooldown end must be a time")
    return _with_provider(state, name, dataclasses.replace(_provider(state, name), cooldown_until=float(until)))


def set_sign_in_needed(state: CliState, name: str, needed: bool = True) -> CliState:
    return _with_provider(state, name, dataclasses.replace(_provider(state, name), sign_in_needed=bool(needed)))


def set_sign_in_ends(state: CliState, name: str, date: str) -> CliState:
    if not (date == "" or (isinstance(date, str) and DATE_RE.fullmatch(date))):
        raise CliStateError("a sign-in end date must be YYYY-MM-DD or empty")
    return _with_provider(state, name, dataclasses.replace(_provider(state, name), sign_in_ends=date))


def record_ok(state: CliState, name: str, now: float) -> CliState:
    """A call that ended well: the time is kept; cooldown and sign-in flags are left as they are
    (they clear only through ``clear_after_check``)."""
    if not _time(now):
        raise CliStateError("a time is needed")
    return _with_provider(state, name, dataclasses.replace(_provider(state, name), last_ok=float(now)))


def mark_nonconformant(state: CliState, sha: str, kind: str) -> CliState:
    if not valid_sha256(sha) or not _kind(kind):
        raise CliStateError("a non-conformant mark needs a sha256 and a known tripwire kind")
    return dataclasses.replace(state, nonconformant={**state.nonconformant, sha: kind})


def record_upload_trip(state: CliState, sha: str, now: float) -> CliState:
    """One upload-cap trip for ``sha``. Trips older than 24 hours are dropped; the third trip within
    24 hours marks the hash non-conformant (section 6.6)."""
    if not valid_sha256(sha) or not _time(now):
        raise CliStateError("an upload trip needs a sha256 and a time")
    recent = tuple(t for t in state.upload_trips.get(sha, ()) if now - t < UPLOAD_TRIP_WINDOW_S) + (float(now),)
    state = dataclasses.replace(state, upload_trips={**state.upload_trips, sha: recent})
    if len(recent) >= UPLOAD_TRIPS_TO_MARK and sha not in state.nonconformant:
        state = mark_nonconformant(state, sha, "upload")
    return state


def clear_after_check(state: CliState, name: str, sha: str, now: float) -> CliState:
    """``hera cli check`` passed for ``name`` running ``sha``: clear its cooldown, its sign-in flag,
    the hash's mark and upload trips, and record the time as the last good call."""
    if not valid_sha256(sha) or not _time(now):
        raise CliStateError("a check needs a sha256 and a time")
    ps = dataclasses.replace(_provider(state, name), cooldown_until=0.0, sign_in_needed=False, last_ok=float(now))
    marks = {s: k for s, k in state.nonconformant.items() if s != sha}
    trips = {s: t for s, t in state.upload_trips.items() if s != sha}
    return dataclasses.replace(_with_provider(state, name, ps), nonconformant=marks, upload_trips=trips)


# -- query -----------------------------------------------------------------------------------------
def refusal(state: CliState, name: str, sha: str, now: float) -> str:
    """Why ``name`` running ``sha`` must not be spawned now, or "" when nothing in the state stops it.
    The reason names no secret and no vendor text."""
    if sha in state.nonconformant:
        return (f"binary {sha[:12]} is marked non-conformant ({state.nonconformant[sha]}); "
                f"run `hera cli check {name}` after looking at it")
    ps = state.providers.get(name)
    if ps is None:
        return ""
    if ps.sign_in_needed:
        return f"sign-in needed; run `hera cli login {name}`, then `hera cli check {name}`"
    if now < ps.cooldown_until:
        return f"usage limit reached; cooling down until {int(ps.cooldown_until)} (epoch seconds)"
    return ""
