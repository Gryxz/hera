"""Build providers from the ``[providers.<name>]`` sections of hera.toml.

The API key is read from the environment variable named by ``key_env`` and goes only into the
Destination's headers (which are never logged and are hidden from ``repr``). A provider whose key
variable is missing is left out and the reason is reported; no message here ever contains a key
value.

Kind ``cli`` (DR-CLI-PROVIDERS, ticket P1): such an entry is checked statically by ``cli_problem``
and is always listed in ``absent`` in this version; nothing is registered on the gateway for it.

Tier 2 (unit W4.8): `build_tier2_pool` registers one worker-kind destination per serve-mode worker
(`providers/worker.py`) from the `workers` table, the same source as the DHCA destinations, and
returns a `WorkerPool` for one model."""
from __future__ import annotations

import dataclasses
import os
import re
import sqlite3
from typing import Callable, Mapping, Sequence
from urllib.parse import urlsplit

from .. import paths
from ..config import Config, ProviderSpec
from ..ledger import Ledger
from ..modelhost import LOOPBACK, HostSettings, ModelHost
from ..privacy.gateway import Destination, Gateway
from .anthropic import AnthropicProvider
from .base import BaseProvider
from .cli_state import valid_name as valid_cli_name
from .dialects import Dialect, default_dialect, get_dialect
from .grok import GROK_CHAT_URL, GrokProvider
from .openai_compat import OpenAICompatProvider
from .worker import (READY_PREFIX, READY_TIMEOUT_S, TIER2_DEFAULT_TIMEOUT_S, WorkerPool, WorkerProvider,
                     destination_name, probe_ready, ready_destination, tier2_destination)

_CREDENTIAL_HEADERS = frozenset({"authorization", "x-api-key", "api-key", "x-goog-api-key",
                                 "proxy-authorization", "cookie"})


HOST_ABSENT_KEY = "[local_model].command"


class ProviderSet(dict):
    """name -> provider, plus ``absent``: name -> reason a configured provider is not available, plus
    ``host``: the supervised local model host (or None) that local providers share."""
    def __init__(self) -> None:
        super().__init__()
        self.absent: dict[str, str] = {}
        self.host: ModelHost | None = None


def url_host(url: str) -> str:
    try:
        return urlsplit(url).hostname or ""
    except ValueError:
        return ""


def effective_url(spec: ProviderSpec) -> str:
    return spec.url or (GROK_CHAT_URL if spec.kind == "grok" else "")


def is_host_url(url: str, port: int) -> bool:
    """Is ``url`` exactly http://127.0.0.1:<port>/...? (scheme http, host literally 127.0.0.1, same port)"""
    try:
        parts = urlsplit(url)
        return (parts.scheme == "http" and parts.hostname == LOOPBACK and parts.port == port)
    except ValueError:
        return False


def host_attachments(config: Config) -> list[str]:
    """Names of the providers a supervised host would attach to: tier ``local``, kind
    ``openai_compat``, URL http://127.0.0.1:<[local_model].port>. Empty when no command is set."""
    settings = HostSettings.from_config(config)
    if not settings.command:
        return []
    return sorted(n for n, spec in config.providers.items()
                  if n != "local" and spec.tier == "local" and spec.kind == "openai_compat"
                  and is_host_url(effective_url(spec), settings.port))


def key_present(spec: ProviderSpec, env: Mapping[str, str]) -> bool | None:
    """True/False for a provider that needs a key, None for one that needs none (local)."""
    if spec.local or not spec.key_env:
        return None
    return bool(env.get(spec.key_env))


def dialect_of(spec: ProviderSpec) -> Dialect:
    """The dialect a provider entry names, else its adapter kind's default."""
    return get_dialect(spec.dialect) if spec.dialect else default_dialect(spec.kind)


def _headers(spec: ProviderSpec, env: Mapping[str, str]) -> dict:
    # a NAMED dialect supplies the non-secret headers its server needs unless the entry sets them;
    # without one, headers are exactly what the entry says (today's behaviour)
    named = dict(get_dialect(spec.dialect).required_headers) if spec.dialect else {}
    have = {k.lower() for k in spec.extra_headers}
    headers = {"content-type": "application/json",
               **{k: v for k, v in named.items() if k.lower() not in have}, **spec.extra_headers}
    key = env.get(spec.key_env, "") if spec.key_env else ""
    if key:
        if spec.kind == "anthropic":
            headers["x-api-key"] = key
        else:
            headers["Authorization"] = "Bearer " + key
    return headers


def _problem(spec: ProviderSpec, env: Mapping[str, str], tiers) -> str:
    """Why this provider cannot be built, or "" if it can. Never contains a key value."""
    if not effective_url(spec):
        return "no url configured"
    if not spec.model:
        return "no model id configured"
    if spec.tier not in tiers:
        return f"tier {spec.tier!r} has no price in the configuration"
    if {k.lower() for k in spec.extra_headers} & _CREDENTIAL_HEADERS:
        return "extra_headers must not carry credentials; use key_env"
    if not spec.local:
        if not spec.key_env:
            return "no key_env configured for a remote provider"
        if not env.get(spec.key_env):
            return f"environment variable {spec.key_env} is not set"
    return ""


# -- kind "cli" (DR-CLI-PROVIDERS 4.1, 4.5): static checks only -------------------------------------
# Role names the orchestrator picks providers by; a CLI provider never takes one of these roles.
RESERVED_ROLE_NAMES = ("default", "default_alt", "strong", "local")
# Vendor profiles this version knows: "" = enabled, else why it is disabled. The profiles themselves
# (argv, environment, host allow-list) come with ticket P5.
CLI_VENDORS = {
    "claude": "",
    "codex": "the Codex CLI is disabled: it has no verified configuration without tools (ticket P13)",
    "kimi": "the Kimi Code CLI is disabled: no native build and no stdin prompt path verified (ticket P12)",
}
CLI_MAX_CALLS_PER_HOUR = 90           # profile defaults (OD-5); the configuration may only lower them
CLI_MAX_CALLS_PER_DAY = 300
# DR-CLI-PROVIDERS 5.1, plus a first character that is a letter or digit, so a model id can never
# be read as an option on the CLI's constant argv
CLI_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")
CLI_NOT_BUILT = "kind 'cli' is not available in this version (the CLI provider is built from ticket P5 on)"


def cli_problem(name: str, spec: ProviderSpec, env: Mapping[str, str], tiers) -> str:
    """Why the ``cli`` provider ``name`` cannot be used, from the configuration and environment alone
    (nothing on disk is looked at, nothing is run), or "" when these checks pass. Never contains a
    value from the environment or a key."""
    if name in RESERVED_ROLE_NAMES:
        return (f"the name {name!r} is a reserved role name; a cli provider only serves as the fallback, "
                "so call it something else, e.g. 'fallback'")
    if not valid_cli_name(name):
        return ("a cli provider's name must be 1 to 32 lowercase letters, digits, '-' or '_', "
                "starting with a letter or digit")
    misplaced = [k for k, set_ in (("key_env", spec.key_env), ("url", spec.url),
                                   ("extra_headers", spec.extra_headers), ("local", spec.local),
                                   ("dialect", spec.dialect), ("send_store_false", spec.send_store_false)) if set_]
    if misplaced:
        return (f"{', '.join(misplaced)} must not be set on a cli provider: the CLI holds its own sign-in "
                "and is reached only through HERA's jail")
    if spec.vendor not in CLI_VENDORS:
        # the value itself is not repeated: a wrong value could be anything the owner pasted
        return f"no vendor or an unknown vendor configured; known: {', '.join(sorted(CLI_VENDORS))}"
    if CLI_VENDORS[spec.vendor]:
        return CLI_VENDORS[spec.vendor]
    if not spec.model:
        return "no model id configured"
    if not CLI_MODEL_RE.fullmatch(spec.model):
        return "the model id must be 1 to 64 letters, digits, '.', '_', ':' or '-', starting with a letter or digit"
    if spec.tier in ("local", "strong"):
        return f"a cli provider cannot have tier {spec.tier!r}; give it a tier with a non-zero API list price"
    price = tiers.get(spec.tier)
    if price is None:
        return f"tier {spec.tier!r} has no price in the configuration"
    if not (price.input > 0 and price.output > 0):
        return (f"tier {spec.tier!r} has a zero price; a cli provider needs the model's API list price "
                "as its shadow price")
    if spec.max_calls_per_hour is not None and spec.max_calls_per_hour > CLI_MAX_CALLS_PER_HOUR:
        return f"max_calls_per_hour may only lower the default of {CLI_MAX_CALLS_PER_HOUR}"
    if spec.max_calls_per_day is not None and spec.max_calls_per_day > CLI_MAX_CALLS_PER_DAY:
        return f"max_calls_per_day may only lower the default of {CLI_MAX_CALLS_PER_DAY}"
    if not spec.binary_sha256:
        return f"not approved yet; run `hera cli approve {name}`"
    if env.get("HERA_GATEWAY", "").strip().lower() == "rust":
        return "the CLI fallback is not available with HERA_GATEWAY=rust"
    return ""


# the upper bound modelhost accepts for max_context_tokens
_UNSET_CONTEXT_LIMIT = 10_000_000


def _local_settings(name: str, spec, attach, config: Config, settings: HostSettings):
    """[local_model] settings for a local provider with no host, but only when the user set
    max_context_tokens or enable_thinking: without them the request stays exactly as before.
    The context limit applies only when max_context_tokens itself was set (thinking alone must not
    impose the 12000-token default). With a command set, [local_model] describes the hosted model,
    so a local provider the host does not serve gets none of it."""
    raw = config.local_model
    if (name not in attach and spec.tier == "local" and not settings.command and isinstance(raw, dict)
            and {"max_context_tokens", "enable_thinking"} & set(raw)):
        if "max_context_tokens" not in raw:
            # the adapter (whose file is pinned) always checks the limit: give it the largest one
            # [local_model] accepts, so in effect the local server's own limit decides
            return dataclasses.replace(settings, max_context_tokens=_UNSET_CONTEXT_LIMIT)
        return settings
    return None


def build_providers(config: Config, gateway: Gateway, ledger: Ledger,
                    env: Mapping[str, str] = os.environ) -> ProviderSet:
    """Register a destination for every usable provider on ``gateway`` and construct the provider.
    Providers that cannot be built are listed in ``result.absent`` with a reason."""
    out = ProviderSet()
    settings = HostSettings.from_config(config)
    attach = set(host_attachments(config))
    if settings.command:
        out.host = ModelHost(settings, home=paths.hera_home())
        if not attach:
            out.absent[HOST_ABSENT_KEY] = (f"a command is set but no provider of tier 'local' points at "
                                           f"http://{LOOPBACK}:{settings.port}; the host would never be used")
    for name, spec in config.providers.items():
        if spec.kind == "cli":
            # never built in this version, so nothing is registered on the gateway (DR-CLI-PROVIDERS P1)
            out.absent[name] = cli_problem(name, spec, env, config.prices) or CLI_NOT_BUILT
            continue
        # "local" is the gateway's reserved name for "never leaves this process"; a provider called
        # that would be refused on every call, which looks like a privacy block. Say so up front.
        if name == "local":
            why = "the name 'local' is reserved; call the provider something else, e.g. 'local-llm'"
        elif name == "strong" and spec.tier != "strong":
            # refused outright, so it can neither take the strong role at default prices nor become default
            why = ("the provider named 'strong' takes the strong role (diagnosis, escalation) and must have "
                   "tier = \"strong\" so the strong-tier share cap and prices apply")
        else:
            why = _problem(spec, env, config.prices)
        if not why:
            try:
                # a local model may take minutes for one reply; a remote provider keeps the gateway's 60 s
                timeout = spec.timeout_s if spec.timeout_s is not None else (600 if spec.local else None)
                dest = Destination(name, effective_url(spec), _headers(spec, env), local=spec.local,
                                   timeout_s=timeout)
                gateway.add_destination(dest)
                args = (name, spec.tier, spec.model, gateway, ledger)
                dialect = get_dialect(spec.dialect) if spec.dialect else None
                if spec.kind == "anthropic":
                    out[name] = AnthropicProvider(*args, dialect=dialect)
                elif spec.kind == "grok":
                    out[name] = GrokProvider(*args, dialect=dialect)
                else:
                    out[name] = OpenAICompatProvider(*args, send_store_false=spec.send_store_false,
                                                     host=out.host if name in attach else None,
                                                     local_settings=_local_settings(name, spec, attach,
                                                                                    config, settings),
                                                     dialect=dialect)
            except ValueError as e:        # these messages come from our own checks and name no key
                gateway.destinations.pop(name, None)
                why = str(e)
        if why:
            out.absent[name] = why
    return out


def _paired(conn: sqlite3.Connection, worker_id: str, fingerprint: str) -> bool:
    """Still paired: the row is there, enabled, and holds the certificate pinned at build time."""
    row = conn.execute("SELECT enabled, cert_fingerprint FROM workers WHERE worker_id=?", (worker_id,)).fetchone()
    return row is not None and row[0] == 1 and row[1] == fingerprint


def build_tier2_pool(conn: sqlite3.Connection, gateway: Gateway, ledger: Ledger, *, model: str,
                     serves: Mapping[str, Sequence[str]], client_cert: str, client_key: str,
                     tier: str = "worker", timeout_s: float = TIER2_DEFAULT_TIMEOUT_S,
                     slots: Mapping[str, int] | None = None, ready: Callable[[str], bool] | None = None,
                     ready_poll: Callable[[str], bool] | None = None, ready_timeout_s: float = READY_TIMEOUT_S,
                     fallback: BaseProvider | None = None, on_event: Callable[[dict], None] | None = None,
                     clock_ms: Callable[[], int] | None = None) -> WorkerPool:
    """A tier 2 pool for `model` over the workers in `serves` (worker_id -> the models the owner
    says it serves; only workers listing `model` join). Each worker's URL and pinned certificate come
    from the `workers` table; its front door is registered on `gateway` as `tier2:<worker_id>`, a
    worker-kind, remote destination. `tier` must have a price (own hardware: $0). Workers that cannot
    be used are listed in `pool.absent` with a reason. The ready poll is real by default: the DHCA
    `probe` to `tier2-ready:<worker_id>` (`probe_ready`, `ready_timeout_s` total, connect included)
    just before each request; `ready_poll` replaces it, `ready` adds a static check (default yes).
    No production caller yet: the tier 2 wiring into routing is a later unit (W4.9)."""
    if tier == "local" or tier not in ledger.prices:
        raise ValueError(f"tier {tier!r}: a tier 2 worker needs a remote tier with a price (own hardware: $0)")
    members: list[WorkerProvider] = []
    pins: dict[str, str] = {}
    absent: dict[str, str] = {}
    for wid in sorted(serves):
        if model not in tuple(serves[wid]):
            continue
        row = conn.execute("SELECT endpoint_url, cert_fingerprint, enabled FROM workers WHERE worker_id=?",
                           (wid,)).fetchone()
        if row is None:
            absent[wid] = "not a paired worker (no row in workers)"
            continue
        name = destination_name(wid)
        try:
            gateway.add_destination(tier2_destination(wid, row[0], fingerprint=row[1], client_cert=client_cert,
                                                      client_key=client_key, timeout_s=timeout_s))
            gateway.add_destination(ready_destination(wid, row[0], fingerprint=row[1], client_cert=client_cert,
                                                      client_key=client_key, timeout_s=ready_timeout_s))
            members.append(WorkerProvider(name, tier, model, gateway, ledger, worker_id=wid))
            pins[wid] = row[1]
        except ValueError as e:          # our own checks; they name no key
            gateway.destinations.pop(name, None)
            gateway.destinations.pop(READY_PREFIX + wid, None)
            absent[wid] = str(e)
    pool = WorkerPool(model, members, serves={w: tuple(serves[w]) for w in pins}, slots=slots,
                      paired=lambda w: _paired(conn, w, pins[w]), ready=ready or (lambda _w: True),
                      ready_poll=ready_poll or (lambda w: probe_ready(gateway, w)),
                      fallback=fallback, on_event=on_event, **({"clock_ms": clock_ms} if clock_ms else {}))
    pool.absent = absent
    return pool
