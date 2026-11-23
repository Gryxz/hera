"""OpenAI-compatible chat adapter (docs/INFERENCE.md sections 4-8, unit INF.2).

Wraps an existing ``OpenAICompatProvider`` and changes nothing in it: every request still goes through
``provider.complete`` and so through ``Gateway.send`` (gate, scanners, default-deny, ledger, transmission
log). The adapter adds only the job-spec framing: inputs are artifact ids read from the store, the output is
the reply text stored as a ``worker-output`` artifact, and the result is cached by job-spec hash.

Labels are never computed here: the injected recorder checks the parents and writes the output's label.
The caller indexes and labels the job-spec artifact itself (``artifact:<spec_hash>``) before ``infer``.
"""
from __future__ import annotations

import hashlib
from typing import Callable

from .. import (DEFAULT_MAX_OUTPUT_BYTES, InferenceRefused, InferResult, JobSpec, ScoreResult, cached_or_run,
                job_spec_hash, label_parents, provider_fingerprint)
from ...ledger import BudgetExceeded
from ...providers.base import Message, ProviderBlocked, ProviderError
from ...providers.openai_compat import OpenAICompatProvider

NAME = "openai"
WORKLOADS = ("chat",)
RUNTIME = "openai_compat"
ORIGIN = "local:inference"
PURPOSE = "inference:chat"


class OpenAIAdapter:
    """One adapter bound to one provider (and so one gateway destination)."""
    name = NAME

    def __init__(self, provider: OpenAICompatProvider, *, store, recorder, cache,
                 clock: Callable[[], float]) -> None:
        self.provider = provider
        self.store, self.recorder, self.cache, self.clock = store, recorder, cache, clock

    @property
    def destination(self) -> str:
        return self.provider.destination_name

    @property
    def model_ref(self) -> str:
        return "provider:" + self.provider.name

    def _fingerprint(self) -> str:
        """Provider-config fingerprint (kind, effective URL, model id) for the cache entry name."""
        dest = self.provider.gateway.destinations.get(self.provider.destination_name)
        return provider_fingerprint(RUNTIME, dest.url if dest is not None else "", self.provider.model_id)

    def health(self) -> dict:
        if self.provider.destination_name not in self.provider.gateway.destinations:
            return {"ok": False, "reason": "destination not registered"}
        return {"ok": True, "reason": ""}

    def capabilities(self) -> dict:
        return {"adapter": NAME, "destination": self.destination, "workloads": sorted(WORKLOADS),
                "models": [self.model_ref], "runtime": RUNTIME, "runtime_version": "", "slots": None,
                "accel": None, "gpu_count": None, "mem_bytes": None, "healthy": self.health()["ok"]}

    def score(self, spec: JobSpec, *, task_id: str | None = None) -> ScoreResult:
        raise InferenceRefused("not_supported", "score is not available on the openai adapter")

    def _load_messages(self, spec: JobSpec) -> list[Message]:
        roles = spec.params["roles"]
        messages = []
        for role, h in zip(roles, spec.inputs):
            try:
                data = self.store.get(h)
            except Exception:
                raise InferenceRefused("input_missing", "an input artifact is missing or unreadable") from None
            if hashlib.sha256(data).hexdigest() != h:
                raise InferenceRefused("hash_mismatch", "an input does not match its hash")
            try:
                data.decode("utf-8")
            except UnicodeDecodeError:
                raise InferenceRefused("bad_spec", "a chat input is not UTF-8 text") from None
            messages.append(Message(role, "artifact:" + h, data))
        return messages

    def infer(self, spec: JobSpec, *, task_id: str | None = None) -> InferResult:
        if spec.workload != "chat" or spec.determinism == "seeded":
            # the wrapped provider cannot forward a seed, so a seeded job would be cached as if it were one
            raise InferenceRefused("not_supported", "only chat jobs that are not seeded")
        if spec.model_ref != self.model_ref:
            raise InferenceRefused("model_unavailable", "model_ref is not this provider")
        spec_hash = job_spec_hash(spec)
        parents = label_parents(spec, spec_hash)
        cls = self.recorder.check_parents(parents)            # before any lookup, load or send
        max_out = spec.limits.get("max_output_bytes", DEFAULT_MAX_OUTPUT_BYTES)
        seen: dict = {}

        def run() -> str:
            messages = self._load_messages(spec)
            options = {}
            if "temperature_milli" in spec.params:
                options["temperature"] = spec.params["temperature_milli"] / 1000
            t0 = self.clock()
            try:
                reply = self.provider.complete(messages, max_tokens=spec.limits["max_tokens"],
                                               task_id=task_id, purpose=PURPOSE, **options)
            except ProviderBlocked as e:
                raise InferenceRefused("blocked", e.reason) from None
            except BudgetExceeded:
                raise InferenceRefused("limit_exceeded", "budget cap reached") from None
            except ProviderError as e:
                raise InferenceRefused("provider_error", f"{e.kind or 'error'} status={e.status}") from None
            seen["wall_ms"] = round((self.clock() - t0) * 1000)
            data = reply.text.encode("utf-8")
            if len(data) > max_out:
                raise InferenceRefused("limit_exceeded", "reply longer than max_output_bytes")
            h, label = self.recorder.record_output(data, label_inputs=parents, origin=ORIGIN)
            seen.update(label=label, reply=reply)
            return h

        c0 = self.clock()
        output, cached = cached_or_run(self.cache, cls, spec_hash, self._fingerprint(), spec.determinism, run)
        if cached:
            # nothing ran or was sent; re-record so the label is raised if a parent got stricter
            h, label = self.recorder.record_output(self.store.get(output), label_inputs=parents, origin=ORIGIN)
            if h != output:
                raise InferenceRefused("hash_mismatch", "cached output does not match its hash")
            wall_ms, reply = round((self.clock() - c0) * 1000), None
        else:
            label, wall_ms, reply = seen["label"], seen["wall_ms"], seen["reply"]
        return InferResult(
            spec_hash=spec_hash, workload="chat", output=output, label=label, adapter=NAME,
            destination=self.destination, runtime=RUNTIME, runtime_version="",
            input_tokens=reply.usage.input_tokens if reply else 0,
            output_tokens=reply.usage.output_tokens if reply else 0,
            usage_reported=bool(reply and reply.usage_reported), wall_ms=wall_ms, cached=cached)


def build(providers, *, store, recorder, cache, clock) -> list[OpenAIAdapter]:
    """One adapter per usable ``openai_compat`` provider (a mapping name -> provider, e.g. a ProviderSet)."""
    return [OpenAIAdapter(p, store=store, recorder=recorder, cache=cache, clock=clock)
            for _, p in sorted(providers.items())
            if isinstance(p, OpenAICompatProvider) and p.DEFAULT_KIND == RUNTIME]
