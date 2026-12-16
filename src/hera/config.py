from __future__ import annotations
import json
import tomllib
from dataclasses import asdict, dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class Budget:
    per_task_usd: float = 3.0
    per_day_usd: float = 4.0
    per_month_usd: float = 45.0
    month_reserve_fraction: float = 0.10
    strong_tier_max_share: float = 0.35

    def __post_init__(self) -> None:
        # Every comparison with NaN is false, so a NaN cap would silently switch that cap off (TOML
        # accepts `nan` and `inf`). Caps must be finite and non-negative; fractions within [0, 1].
        for name in ("per_task_usd", "per_day_usd", "per_month_usd"):
            _finite_non_negative(f"budget.{name}", getattr(self, name))
        for name in ("month_reserve_fraction", "strong_tier_max_share"):
            v = _finite_non_negative(f"budget.{name}", getattr(self, name))
            if v > 1:
                raise ValueError(f"budget.{name}: must be between 0 and 1")


@dataclass(frozen=True)
class TierPrice:          # USD per million tokens
    input: float
    output: float
    cache_read: float = 0.0
    cache_write: float = 0.0

    def __post_init__(self) -> None:
        for name in ("input", "output", "cache_read", "cache_write"):
            _finite_non_negative(f"price.{name}", getattr(self, name))


def _finite_non_negative(name: str, v) -> float:
    import math
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0:
        raise ValueError(f"{name}: must be a finite number of at least 0, got {v!r}")
    return float(v)


PROVIDER_KINDS = ("anthropic", "openai_compat", "grok", "cli")
# Settings of kind "cli" only (DR-CLI-PROVIDERS 4.4, 7.1, 8.3): the vendor profile, the sha256 of the
# approved binary copy (written by `hera cli approve`), and call caps that may only lower the profile's.
CLI_KEYS = ("vendor", "binary_sha256", "max_calls_per_hour", "max_calls_per_day")
_PROVIDER_KEYS = frozenset({"kind", "url", "model", "key_env", "tier", "extra_headers", "local",
                            "send_store_false", "dialect", "timeout_s", *CLI_KEYS})


@dataclass(frozen=True)
class ProviderSpec:
    """One ``[providers.<name>]`` section. The API key itself is never in the file: ``key_env``
    names the environment variable that holds it."""
    name: str
    kind: str
    url: str = ""
    model: str = ""
    key_env: str = ""
    tier: str = "default"
    extra_headers: dict = field(default_factory=dict, repr=False)
    local: bool = False
    send_store_false: bool = False
    dialect: str = ""            # "" = the adapter kind's default dialect (today's behaviour)
    timeout_s: float | None = None   # one request's total deadline; None = 600 s local, else the gateway's 60 s
    # kind "cli" only (DR-CLI-PROVIDERS); empty or None on every other kind
    vendor: str = ""                 # vendor profile name
    binary_sha256: str = ""          # pin of the approved copy; "" = not approved yet
    max_calls_per_hour: int | None = None   # None = the vendor profile's cap; a value may only lower it
    max_calls_per_day: int | None = None


_RECOVERY_KEYS = ("max_retries", "max_candidates_per_tier", "max_turns", "max_tokens")


@dataclass(frozen=True)
class RecoveryLimits:
    """Hard limits of the recovery ladder (``[recovery]`` in hera.toml); see docs/AGENT.md."""
    max_retries: int = 2               # retries of one candidate in the same conversation
    max_candidates_per_tier: int = 2   # fresh candidates per tier
    max_turns: int = 30                # model turns in one attempt
    max_tokens: int = 4096             # per model reply


@dataclass(frozen=True)
class Config:
    budget: Budget
    prices: dict[str, TierPrice]
    prices_as_of: str
    models: dict[str, str]
    local_model: dict
    providers: dict[str, ProviderSpec] = field(default_factory=dict)
    recovery: RecoveryLimits = field(default_factory=RecoveryLimits)


def _recovery(raw) -> RecoveryLimits:
    if not isinstance(raw, dict):
        raise ValueError("recovery: must be a table")
    unknown = set(raw) - set(_RECOVERY_KEYS)
    if unknown:
        raise ValueError(f"recovery: unknown setting(s): {', '.join(sorted(unknown))}")
    vals = {}
    for key in _RECOVERY_KEYS:
        if key in raw:
            v = raw[key]
            low = 0 if key == "max_retries" else 1
            if not isinstance(v, int) or isinstance(v, bool) or v < low:
                raise ValueError(f"recovery.{key}: must be an integer of at least {low}")
            vals[key] = v
    return RecoveryLimits(**vals)


def _provider_spec(name: str, raw) -> ProviderSpec:
    if not isinstance(raw, dict):
        raise ValueError(f"providers.{name}: must be a table")
    unknown = set(raw) - _PROVIDER_KEYS
    if unknown:
        raise ValueError(f"providers.{name}: unknown setting(s): {', '.join(sorted(unknown))}")
    kind = raw.get("kind")
    if kind not in PROVIDER_KINDS:
        raise ValueError(f"providers.{name}: kind must be one of {', '.join(PROVIDER_KINDS)}")
    headers = raw.get("extra_headers", {})
    if not isinstance(headers, dict) or not all(isinstance(k, str) and isinstance(v, str)
                                                for k, v in headers.items()):
        raise ValueError(f"providers.{name}: extra_headers must be a table of strings")
    for key in ("url", "model", "key_env", "tier"):
        if not isinstance(raw.get(key, ""), str):
            raise ValueError(f"providers.{name}: {key} must be a string")
    dialect = raw.get("dialect", "")
    if not isinstance(dialect, str):
        raise ValueError(f"providers.{name}: dialect must be a string")
    if dialect:
        from .providers.dialects import get_dialect      # lazy: providers import this module
        try:
            family = get_dialect(dialect).family
        except ValueError as e:
            raise ValueError(f"providers.{name}: {e}") from None
        if (family == "anthropic_messages") != (kind == "anthropic"):
            raise ValueError(f"providers.{name}: dialect {dialect!r} does not fit kind {kind!r}")
    timeout_s = raw.get("timeout_s")
    if timeout_s is not None:
        import math
        from .privacy.gateway import MAX_TIMEOUT_S         # lazy, like the dialect import above
        if (isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float))
                or not math.isfinite(timeout_s) or not 0 < timeout_s <= MAX_TIMEOUT_S):
            raise ValueError(f"providers.{name}: timeout_s must be a number of seconds above 0 "
                             f"and at most {MAX_TIMEOUT_S}")
        timeout_s = float(timeout_s)
    return ProviderSpec(name=name, kind=kind, url=raw.get("url", ""), model=raw.get("model", ""),
                        key_env=raw.get("key_env", ""), tier=raw.get("tier", "default"),
                        extra_headers=dict(headers), local=_flag(name, raw, "local"),
                        send_store_false=_flag(name, raw, "send_store_false"), dialect=dialect,
                        timeout_s=timeout_s, **_cli_settings(name, kind, raw))


def _cli_settings(name: str, kind: str, raw: dict) -> dict:
    """The kind-"cli" settings, checked for type and shape only. Whether the provider can be used
    (vendor profile, pin, tier, caps against the profile) is the registry's decision, reported as an
    absent reason so that one bad entry does not stop the others (DR-CLI-PROVIDERS 4.5)."""
    given = [k for k in CLI_KEYS if k in raw]
    if kind != "cli":
        if given:
            raise ValueError(f"providers.{name}: {', '.join(given)} only apply to kind = \"cli\"")
        return {}
    for key in ("vendor", "binary_sha256"):
        if not isinstance(raw.get(key, ""), str):
            raise ValueError(f"providers.{name}: {key} must be a string")
    sha = raw.get("binary_sha256", "")
    if sha and (len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha)):
        raise ValueError(f"providers.{name}: binary_sha256 must be 64 lowercase hexadecimal characters "
                         "(written by `hera cli approve`)")
    out: dict = {"vendor": raw.get("vendor", ""), "binary_sha256": sha}
    for key in ("max_calls_per_hour", "max_calls_per_day"):
        if key in raw:
            v = raw[key]
            if not isinstance(v, int) or isinstance(v, bool) or v < 1:
                raise ValueError(f"providers.{name}: {key} must be an integer of at least 1")
            out[key] = v
    return out


def _flag(name: str, raw: dict, key: str) -> bool:
    v = raw.get(key, False)
    if not isinstance(v, bool):
        raise ValueError(f"providers.{name}: {key} must be true or false (no quotes)")
    return v


def _plain(value, where: str) -> None:
    """Refuse a value the snapshot cannot serialise: only text, finite numbers, true/false, lists, tables."""
    import math
    if isinstance(value, dict):
        for k, v in value.items():
            _plain(v, f"{where}.{k}")
    elif isinstance(value, (list, tuple)):
        for v in value:
            _plain(v, where)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{where}: must be a finite number")
    elif not isinstance(value, (str, int, bool)):
        raise ValueError(f"{where}: dates and times must be written in quotes")


def load(path: Path) -> Config:
    raw = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    prices = raw.get("prices", {})
    tiers = {name: TierPrice(**vals) for name, vals in prices.get("tiers", {}).items()}
    if "local" not in tiers:
        tiers["local"] = TierPrice(0.0, 0.0)
    if not isinstance(prices.get("as_of", ""), str):
        raise ValueError("prices.as_of: must be text in quotes, for example \"2026-11-14\"")
    _plain(raw.get("models", {}), "models")
    local_model = raw.get("local_model", {})
    from .modelhost import HostSettings          # the one parser: a bad table fails here, at load time
    HostSettings.from_table(local_model)
    return Config(budget=Budget(**raw.get("budget", {})), prices=tiers,
                  prices_as_of=prices.get("as_of", ""), models=raw.get("models", {}),
                  local_model=local_model,
                  providers={n: _provider_spec(n, v) for n, v in raw.get("providers", {}).items()},
                  recovery=_recovery(raw.get("recovery", {})))


# -- snapshot for the artifact store (docs/ARTIFACTS.md W1.5) -------------------------------------
_SECRET_WORDS = frozenset({"key", "keys", "secret", "secrets", "token", "password", "passwd",
                           "credential", "credentials", "auth", "authorization", "apikey"})
_SECRET_SUFFIXES = ("apikey", "secret", "token", "password", "passwd")


def _secret_like(name: object) -> bool:
    low = str(name).lower()
    parts = low.replace("-", "_").replace(".", "_").split("_")
    return any(p in _SECRET_WORDS for p in parts) or low.endswith(_SECRET_SUFFIXES)


def _scrub(value):
    """Copy of ``value`` without any mapping entry whose name looks like a key, secret or token."""
    if isinstance(value, dict):
        return {str(k): _scrub(v) for k, v in value.items() if not _secret_like(k)}
    if isinstance(value, (list, tuple)):
        return [_scrub(v) for v in value]
    return value


def _public_url(url: str) -> str:
    """``url`` without userinfo, query or fragment (they can carry credentials)."""
    from urllib.parse import urlsplit, urlunsplit      # parsing only (allowed by the isolation test)
    try:
        u = urlsplit(url)
        host = u.netloc.rpartition("@")[2]
        return urlunsplit((u.scheme, host, u.path, "", ""))
    except ValueError:
        return ""


def snapshot_dict(cfg: Config) -> dict:
    """The effective configuration as plain data. It is built from the parsed ``Config`` only: it
    never reads the environment, leaves out ``key_env`` (the name of a variable) and header values,
    and drops any field named like a key, secret or token. Provider URLs are stored without
    userinfo, query or fragment."""
    providers = {}
    for name, p in sorted(cfg.providers.items()):
        providers[name] = {"kind": p.kind, "url": _public_url(p.url), "model": p.model, "tier": p.tier,
                           "local": p.local, "send_store_false": p.send_store_false,
                           "dialect": p.dialect, "timeout_s": p.timeout_s,
                           "extra_header_names": sorted(h for h in p.extra_headers if not _secret_like(h))}
        if p.kind == "cli":         # only for this kind, so every other snapshot keeps its exact bytes
            providers[name].update(vendor=p.vendor, binary_sha256=p.binary_sha256,
                                   max_calls_per_hour=p.max_calls_per_hour,
                                   max_calls_per_day=p.max_calls_per_day)
    return {"format": "hera-config/1",
            "budget": _scrub(asdict(cfg.budget)),
            "prices": {k: _scrub(asdict(v)) for k, v in sorted(cfg.prices.items())},
            "prices_as_of": cfg.prices_as_of,
            "models": _scrub(cfg.models),
            "local_model": _scrub(cfg.local_model),
            "providers": providers,
            "recovery": _scrub(asdict(cfg.recovery))}


def snapshot_bytes(cfg: Config) -> bytes:
    """Canonical serialisation: sorted keys, fixed separators, UTF-8, no trailing newline."""
    return json.dumps(snapshot_dict(cfg), sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode("utf-8")


def snapshot(conn, store, cfg: Config, *, repo_classes=()) -> str:
    """Store the configuration snapshot as an artifact of kind ``config`` and return its identifier.

    Label: ``public``, or the strictest class in ``repo_classes`` when the caller says the
    configuration refers to repositories of restricted classes (a ``Config`` holds no repository
    path itself; docs/ARTIFACTS.md is silent on config labels, so this follows the unit brief).
    Pinned as ``config-snapshot`` by ``rule:config``; calling again with equal content changes nothing."""
    from .artifacts import index
    from .types import RepoClass
    rank = {RepoClass.PUBLIC: 0, RepoClass.PERSONAL: 1, RepoClass.PROPRIETARY: 2, RepoClass.SENSITIVE: 3}
    label = RepoClass.PUBLIC
    for c in repo_classes:
        c = RepoClass(c)
        if rank[c] > rank[label]:
            label = c
    h = store.put(snapshot_bytes(cfg))
    index.record(conn, store, h, kind="config", label=label, origin="local:config")
    if not any(p[0] == "config-snapshot" for p in index.pins(conn, h)):
        index.pin(conn, h, "config-snapshot", actor="rule:config")
    return h
