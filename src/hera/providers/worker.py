"""Tier 2 on the coordinator (docs/DHCA-v2.md D3 and section 6; unit W4.8): a worker that serves a
whole model is one more remote provider.

`tier2_destination` builds the gateway destination: worker-kind (`WorkerEndpoint`: mutual TLS, the
worker's pinned certificate, never local, never a loopback address), the URL of the worker program's
front door (`https://<worker>/v1/chat/completions`, the only path it forwards), a per-destination
total deadline of 300 to 600 s, and the tier 2 completion cap (2,000,000 bytes) on the reply. So the
gate treats it exactly like a cloud API: sensitive and unlabelled content is blocked, personal and
proprietary content needs a grant naming `tier2:<worker_id>`, and every call is one transmission log
row. The model server's own port is never a destination.

`WorkerProvider` is the OpenAI-compatible adapter on such a destination: non-streaming, bounded
`max_tokens`, and every call recorded in the cost ledger under its tier (price it at $0 for own
hardware). It also keeps the gateway's answer of its last call, so `WorkerPool` can tell a transport
error from a refusal.

`WorkerPool` routes one model's requests over several serve-mode workers with the pure policy
`dhca.policies.tier2_route` (R9 decision section 3). Before a request goes to the worker the router
picked, a ready poll (`probe_ready`: the existing DHCA `probe` message, as R9.4 does for tier 1) goes
to its DHCA endpoint over a separate destination `tier2-ready:<worker_id>` with a short total
deadline (`READY_TIMEOUT_S`, connect included). A sleeping worker that drops packets so costs at most
that long, not the 300-600 s generation deadline, and it is then cooled down like a transport error. This module imports no network library and
nothing from `hera.worker` (the worker program never runs here)."""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Callable, Mapping, Sequence
from urllib.parse import urlsplit

from ..dhca import policies as POL
from ..dhca import protocol as P
from ..privacy.gateway import Destination, Gateway, Segment, SendResult, WorkerEndpoint, worker_url_problem
from ..types import ModelReply
from .base import BaseProvider, Message, ProviderError
from .openai_compat import OpenAICompatProvider

TIER2_PATH = "/v1/chat/completions"
TIER2_TIMEOUT_MIN_S = 300.0
TIER2_TIMEOUT_MAX_S = 600.0
TIER2_DEFAULT_TIMEOUT_S = 600.0
TIER2_COMPLETION_CAP_BYTES = 2_000_000        # DHCA-v2 section 5 (W4.4a): enough for a tier 2 completion
TIER2_MAX_TOKENS = 65536                      # the worker program's own upper bound (serve_max_tokens)
DESTINATION_PREFIX = "tier2:"
READY_PREFIX = "tier2-ready:"
READY_TIMEOUT_S = 5.0                         # the ready poll's total deadline, connect included
READY_TIMEOUT_MAX_S = 10.0
FALLBACK_EVENT, BUSY_EVENT, COOLDOWN_EVENT = "tier2_fallback", "tier2_busy", "tier2_cooldown"
NOT_READY_EVENT = "tier2_not_ready"


def destination_name(worker_id: str) -> str:
    """The gateway destination (and grant destination) name of a worker's tier 2 front door."""
    return DESTINATION_PREFIX + worker_id


def tier2_url(endpoint_url: str) -> str:
    """The worker's front door on the same https origin as its DHCA endpoint: the path becomes
    `/v1/chat/completions`; query and fragment are dropped. ValueError for a URL a worker
    destination may not have (not https, loopback, no host)."""
    problem = worker_url_problem(endpoint_url)
    if problem:
        raise ValueError(f"worker url: {problem}")
    parts = urlsplit(endpoint_url)
    return f"https://{parts.netloc}{TIER2_PATH}"


def tier2_destination(worker_id: str, endpoint_url: str, *, fingerprint: str, client_cert: str,
                      client_key: str, timeout_s: float = TIER2_DEFAULT_TIMEOUT_S) -> Destination:
    """The worker-kind gateway destination for one worker's tier 2 front door (see module text)."""
    if (isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float))
            or not TIER2_TIMEOUT_MIN_S <= timeout_s <= TIER2_TIMEOUT_MAX_S):
        raise ValueError(f"tier 2 timeout_s must be from {TIER2_TIMEOUT_MIN_S:g} to {TIER2_TIMEOUT_MAX_S:g} s")
    return Destination(destination_name(worker_id), tier2_url(endpoint_url),
                       {"Content-Type": "application/json", "Accept": "application/json"},
                       worker=WorkerEndpoint(fingerprint=fingerprint, client_cert=client_cert,
                                             client_key=client_key, timeout_s=float(timeout_s),
                                             max_response_bytes=TIER2_COMPLETION_CAP_BYTES))


def ready_destination(worker_id: str, endpoint_url: str, *, fingerprint: str, client_cert: str,
                      client_key: str, timeout_s: float = READY_TIMEOUT_S) -> Destination:
    """The destination of the tier 2 ready poll: the worker's own DHCA endpoint (same URL and pin as
    in the `workers` table), a short total deadline and the codec's reply cap."""
    if (isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float))
            or not 0 < timeout_s <= READY_TIMEOUT_MAX_S):
        raise ValueError(f"ready poll timeout_s must be above 0 and at most {READY_TIMEOUT_MAX_S:g} s")
    problem = worker_url_problem(endpoint_url)
    if problem:
        raise ValueError(f"worker url: {problem}")
    return Destination(READY_PREFIX + worker_id, endpoint_url,
                       worker=WorkerEndpoint(fingerprint=fingerprint, client_cert=client_cert, client_key=client_key,
                                             timeout_s=float(timeout_s),
                                             max_response_bytes=P.REPLY_CAP_BYTES + 1))


def probe_ready(gateway: Gateway, worker_id: str) -> bool:
    """The ready poll: one DHCA `probe` (a public control message naming no artifact) to
    `tier2-ready:<worker_id>`. Ready only when the worker answers a probe reply for itself in serve
    mode. Every attempt is a transmission log row (purpose `dhca:probe`); any failure is "not ready"."""
    try:
        header = P.encode(P.ProbeRequest(worker_id=worker_id))
        control = P.label_control(gateway.labels, header, allowed_hashes=set())
        r = gateway.send(READY_PREFIX + worker_id, [Segment(control.artefact_id, header)],
                         purpose="dhca:probe", envelope=P.envelope)
        if not r.sent or r.status != 200:
            return False
        reply, _ = P.unframe(r.body)
    except Exception:
        return False
    return type(reply) is P.ProbeReply and reply.worker_id == worker_id and reply.mode == "serve"


class _SendTap:
    """The provider's gateway, plus the `SendResult` of the calling thread's last `send`."""

    def __init__(self, gateway: Gateway) -> None:
        self._gateway = gateway
        self._local = threading.local()

    def send(self, *args, **kwargs) -> SendResult:
        result = self._gateway.send(*args, **kwargs)
        self._local.result = result
        return result

    def reset(self) -> None:
        self._local.result = None

    @property
    def last(self) -> SendResult | None:
        return getattr(self._local, "result", None)

    def __getattr__(self, name):
        return getattr(self._gateway, name)


class WorkerProvider(OpenAICompatProvider):
    """A serve-mode worker as a remote OpenAI-compatible provider (non-streaming)."""

    def __init__(self, name: str, tier: str, model_id: str, gateway: Gateway, ledger, *, worker_id: str,
                 destination_name: str | None = None) -> None:
        super().__init__(name, tier, model_id, gateway, ledger, destination_name=destination_name)
        dest = gateway.destinations[self.destination_name]
        w = dest.worker
        if w is None or dest.local:
            raise ValueError("a tier 2 provider needs a worker-kind (remote, pinned) destination")
        if urlsplit(dest.url).path != TIER2_PATH:
            raise ValueError(f"a tier 2 destination's path must be {TIER2_PATH}")
        if not TIER2_TIMEOUT_MIN_S <= w.timeout_s <= TIER2_TIMEOUT_MAX_S:
            raise ValueError(f"tier 2 timeout_s must be from {TIER2_TIMEOUT_MIN_S:g} to {TIER2_TIMEOUT_MAX_S:g} s")
        if w.max_response_bytes > TIER2_COMPLETION_CAP_BYTES:
            raise ValueError("a tier 2 destination's response cap must not exceed the tier 2 completion cap")
        self.worker_id = worker_id
        self._tap = _SendTap(gateway)
        self.gateway = self._tap

    def complete(self, messages: Sequence[Message], *, max_tokens: int, task_id: str | None = None,
                 purpose: str = "implement", tools: Sequence = (), **options) -> ModelReply:
        if type(max_tokens) is not int or not 1 <= max_tokens <= TIER2_MAX_TOKENS:
            raise ProviderError(f"tier 2 max_tokens must be an integer from 1 to {TIER2_MAX_TOKENS}")
        if options.get("stream"):
            raise ProviderError("tier 2 is non-streaming")
        self._tap.reset()
        return super().complete(messages, max_tokens=max_tokens, task_id=task_id, purpose=purpose,
                                tools=tools, **options)

    def last_send(self) -> SendResult | None:
        """The gateway's answer to this thread's last call (None if nothing reached the gateway)."""
        return self._tap.last


class Tier2Busy(ProviderError):
    """No worker can take the request now and no local fallback is configured: `reason` is
    "all_busy" (every eligible worker is full) or "no_eligible_worker". Nothing is queued."""

    def __init__(self, reason: str) -> None:
        text = ("every tier 2 worker for this model is busy" if reason == POL.ALL_BUSY
                else "no tier 2 worker for this model is paired, ready and not cooling down")
        super().__init__(text, kind="overloaded")
        self.reason = reason


@dataclass
class _Member:
    provider: WorkerProvider
    models: tuple[str, ...]
    slots: int = 1
    in_flight: int = 0
    strikes: int = 0
    cooldown_until_ms: int = 0


def _monotonic_ms() -> int:
    return time.monotonic_ns() // 1_000_000


class WorkerPool:
    """One model over several serve-mode workers (`dhca.policies.tier2_route`).

    Eligible: paired (`paired(worker_id)`), ready (`ready(worker_id)`), the model in the models the
    coordinator knows the worker serves, not cooling down. The lowest in-flight per slot wins, tie
    broken by worker_id. A transport error or HTTP 503 cools that worker down (5 s, doubling on
    repeats) and the next one is tried. A privacy block or any other error is raised at once (a
    block is never turned into another destination). No eligible worker with a free slot: `Tier2Busy`,
    unless a `fallback` (a provider of tier `local`) is configured; then that provider answers, and the
    downgrade is logged twice: an `on_event` record and the ledger row's purpose
    (`<purpose>:tier2_fallback:<reason>`). It is never silent."""

    def __init__(self, model: str, members: Sequence[WorkerProvider], *,
                 serves: Mapping[str, Sequence[str]] | None = None, slots: Mapping[str, int] | None = None,
                 paired: Callable[[str], bool] = lambda _w: True, ready: Callable[[str], bool] = lambda _w: True,
                 ready_poll: Callable[[str], bool] | None = None,
                 fallback: BaseProvider | None = None, on_event: Callable[[dict], None] | None = None,
                 clock_ms: Callable[[], int] = _monotonic_ms) -> None:
        if not isinstance(model, str) or not model:
            raise ValueError("a tier 2 pool serves one named model")
        ids = [m.worker_id for m in members]
        if len(set(ids)) != len(ids):
            raise ValueError("a worker appears twice in the pool")
        if fallback is not None and fallback.tier != "local":
            raise ValueError("the tier 2 fallback must be a local provider (tier 'local')")
        tiers = {m.tier for m in members}
        if len(tiers) > 1:
            raise ValueError("the workers of one pool share one tier")
        self.tier = tiers.pop() if tiers else "worker"
        self.model = model
        self._members: dict[str, _Member] = {}
        for p in members:
            if not isinstance(p, WorkerProvider):
                raise ValueError("pool members are WorkerProvider instances")
            served = tuple((serves or {}).get(p.worker_id, (p.model_id,)))
            n = (slots or {}).get(p.worker_id, 1)
            if type(n) is not int or n < 1:
                raise ValueError("slots must be a positive integer")
            self._members[p.worker_id] = _Member(p, served, n)
        self._paired, self._ready, self._ready_poll = paired, ready, ready_poll
        self.fallback, self._on_event, self._clock = fallback, on_event, clock_ms
        self._lock = threading.Lock()
        self.events: list[dict] = []          # the same records `on_event` gets, newest last (bounded)

    def _event(self, record: dict) -> None:
        self.events.append(record)
        del self.events[:-200]
        if self._on_event is not None:
            self._on_event(dict(record))

    def _views(self) -> list[POL.ServeView]:
        out = []
        for wid, m in sorted(self._members.items()):
            try:
                paired, ready = bool(self._paired(wid)), bool(self._ready(wid))
            except Exception:
                paired = ready = False        # fail closed: an unreadable status is not eligible
            out.append(POL.ServeView(worker_id=wid, paired=paired, ready=ready, models=m.models,
                                     in_flight=m.in_flight, slots=m.slots, cooldown_until_ms=m.cooldown_until_ms))
        return out

    def complete(self, messages: Sequence[Message], *, max_tokens: int, task_id: str | None = None,
                 purpose: str = "implement", tools: Sequence = (), **options) -> ModelReply:
        for _ in range(len(self._members) + 1):
            with self._lock:
                route = POL.tier2_route(self._views(), self.model, self._clock(),
                                        local_fallback=self.fallback is not None)
                member = self._members.get(route.worker_id) if route.kind == POL.TIER2_WORKER else None
                if member is not None:
                    member.in_flight += 1
            if member is None:
                return self._no_worker(route, messages, max_tokens=max_tokens, task_id=task_id,
                                       purpose=purpose, tools=tools, **options)
            if self._ready_poll is not None and not self._polled_ready(route.worker_id):
                with self._lock:
                    member.in_flight -= 1
                self._cool(member, route.worker_id, NOT_READY_EVENT, None, task_id)
                continue
            try:
                reply = member.provider.complete(messages, max_tokens=max_tokens, task_id=task_id,
                                                 purpose=purpose, tools=tools, **options)
            except ProviderError as e:
                sent = member.provider.last_send()
                if not POL.tier2_should_cool(transport_error=bool(sent is not None and sent.transport_error),
                                             status=e.status):
                    raise
                self._cool(member, route.worker_id, COOLDOWN_EVENT, e.status, task_id)
                continue
            finally:
                with self._lock:
                    member.in_flight -= 1
            with self._lock:
                member.strikes = 0
            return reply
        return self._no_worker(POL.Tier2Route(POL.TIER2_UNAVAILABLE, None, POL.NO_ELIGIBLE), messages,
                               max_tokens=max_tokens, task_id=task_id, purpose=purpose, tools=tools, **options)

    def _polled_ready(self, worker_id: str) -> bool:
        try:
            return bool(self._ready_poll(worker_id))
        except Exception:
            return False                      # fail closed

    def _cool(self, member: _Member, worker_id: str, event: str, status, task_id) -> None:
        """5 s, doubling on repeats (`tier2_cooldown`); one event record."""
        with self._lock:
            member.cooldown_until_ms, member.strikes = POL.tier2_cooldown(member.strikes, self._clock())
            until, strikes = member.cooldown_until_ms, member.strikes
        self._event({"event": event, "worker_id": worker_id, "strikes": strikes, "until_ms": until,
                     "status": status, "task_id": task_id})

    def _no_worker(self, route: POL.Tier2Route, messages, *, max_tokens, task_id, purpose, tools, **options):
        if self.fallback is None:
            self._event({"event": BUSY_EVENT, "reason": route.reason, "model": self.model, "task_id": task_id})
            raise Tier2Busy(route.reason)
        self._event({"event": FALLBACK_EVENT, "reason": route.reason, "model": self.model,
                     "fallback": self.fallback.name, "task_id": task_id})
        return self.fallback.complete(messages, max_tokens=max_tokens, task_id=task_id,
                                      purpose=f"{purpose}:{FALLBACK_EVENT}:{route.reason}", tools=tools, **options)
