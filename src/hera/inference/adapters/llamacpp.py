"""llama.cpp native ``score`` adapter (docs/INFERENCE.md sections 4-9, unit INF.3).

Choice-token probabilities over 2-26 options, from the supervised local model host only: every call goes
through ``ModelHost.n_probs_completion`` (127.0.0.1, under the host's lease), never through the gateway
and never to a remote destination. The adapter adds the job-spec framing:

1. options are shown in an order drawn by a keyed hash of the spec hash (``presented_order``), lettered
   A, B, C, ...; that order is recorded in the result and in the output JSON;
2. the first generated token's candidates are read in the four shapes ``probe.first_token_candidates``
   reads; a letter's mass is the sum over candidates whose stripped token equals it;
3. masses are renormalised over the option letters only (other tokens are ignored) and stored as integer
   parts per million, summing to exactly 1,000,000, in the caller's order;
4. no probabilities, a letter with no mass, a non-200 reply or a host failure: abstain, never guess.

Labels are never computed here: the injected recorder checks the parents and writes the output's label,
also on a cache hit. The caller indexes and labels the job-spec artifact (``artifact:<spec_hash>``)
before ``score``. The pure functions below read no clock and do no I/O.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
from fractions import Fraction
from typing import Callable, Mapping, Sequence

from .. import (InferenceRefused, InferResult, JobSpec, ScoreResult, cached_or_run, job_spec_hash,
                label_parents, provider_fingerprint)
from ...modelhost import FAILED, HostError, loopback_url

NAME = "llamacpp"
WORKLOADS = ("score",)
RUNTIME = "llama.cpp"
ORIGIN = "local:inference"
DESTINATION = "local"
N_PROBS = 20                       # section 9 step 2; raised to the option count when there are more options
PPM = 1_000_000
LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
INSTRUCTION = "Answer with one letter only. Answer:"


# -- pure functions (no clock, no I/O) ------------------------------------------------------------------
def presented_order(key: bytes, spec_hash: str, options: Sequence[str]) -> tuple[str, ...]:
    """Section 9 step 1: options sorted by HMAC-SHA256(key, spec_hash bytes + NUL + option)."""
    prefix = bytes.fromhex(spec_hash) + b"\0"
    return tuple(sorted(options, key=lambda o: hmac.new(key, prefix + o.encode("utf-8"), hashlib.sha256).digest()))


def render_prompt(text: str, order: Sequence[str]) -> str:
    """Section 9 step 2: the prompt, a newline, one ``<letter>) <option>`` line per option, the instruction."""
    lines = [f"{LETTERS[i]}) {o}" for i, o in enumerate(order)]
    return text + "\n" + "\n".join(lines) + "\n" + INSTRUCTION


def _finite(v) -> bool:
    try:
        return math.isfinite(v)
    except OverflowError:                 # a JSON int too large for a float
        return False


def _masses(items) -> list[tuple[str, float]] | None:
    """(token, probability) per candidate, or None if the list is not a candidate list. ``logprob`` is
    turned into a probability with exp; ``prob`` is taken as it is. Non-finite or negative → None."""
    if not isinstance(items, list) or not items:
        return None
    out = []
    for c in items:
        if not isinstance(c, dict):
            return None
        tok = c.get("token", c.get("tok_str"))
        if not isinstance(tok, str):
            return None
        if "logprob" in c:
            v = c["logprob"]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not _finite(v) or v > 0:
                return None
            p = math.exp(v)
        else:
            v = c.get("prob")
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not _finite(v) or not 0 <= v <= 1:
                return None
            p = float(v)
        out.append((tok, p))
    return out


def first_token_masses(obj) -> list[tuple[str, float]] | None:
    """The FIRST generated token's candidates with their probabilities, or None when the reply carries
    none. Same four shapes as ``probe.first_token_candidates``:
    choices[0].logprobs.content[0].top_logprobs[*], completion_probabilities[0].probs[*] (tok_str/prob),
    completion_probabilities[0].top_logprobs[*] and .top_probs[*] (also nested in choices[0])."""
    if not isinstance(obj, dict):
        return None
    try:
        got = _masses(obj["choices"][0]["logprobs"]["content"][0]["top_logprobs"])
        if got is not None:
            return got
    except (KeyError, IndexError, TypeError):
        pass
    probs = obj.get("completion_probabilities")
    if not isinstance(probs, list) or not probs or not isinstance(probs[0], dict):
        try:
            probs = obj["choices"][0]["completion_probabilities"]
        except (KeyError, IndexError, TypeError):
            return None
        if not isinstance(probs, list) or not probs or not isinstance(probs[0], dict):
            return None
    for key in ("probs", "top_logprobs", "top_probs"):
        got = _masses(probs[0].get(key))
        if got is not None:
            return got
    return None


def letter_masses(cands: Sequence[tuple[str, float]], n: int) -> list[float]:
    """Mass of each of the first ``n`` letters: sum of the candidates whose stripped token equals it."""
    want = {LETTERS[i]: i for i in range(n)}
    out = [0.0] * n
    for tok, p in cands:
        i = want.get(tok.strip())
        if i is not None:
            out[i] += p
    return out


def ppm_from_masses(masses: Sequence[float]) -> tuple[int, ...]:
    """Section 9 steps 4-5, exactly (rational arithmetic): renormalise over these masses only, floor to
    ppm, hand out the remainder by largest fractional part, ties by position (presented order)."""
    fr = [Fraction(m) for m in masses]
    total = sum(fr)
    if total <= 0 or any(m <= 0 for m in fr):
        raise ValueError("every option needs a positive mass")
    scaled = [m * PPM / total for m in fr]
    floors = [math.floor(s) for s in scaled]
    rest = PPM - sum(floors)
    by_fraction = sorted(range(len(scaled)), key=lambda i: (-(scaled[i] - floors[i]), i))
    for i in by_fraction[:rest]:
        floors[i] += 1
    return tuple(floors)


def score_reply(status: int, body: bytes, options: Sequence[str], order: Sequence[str]
                ) -> tuple[tuple[int, ...] | None, str]:
    """``(ppm in caller order, "")`` or ``(None, abstain reason)`` for one host reply."""
    if status != 200:
        return None, "http_error"
    try:
        obj = json.loads(body)
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None, "no_token_probs"
    cands = first_token_masses(obj)
    if cands is None:
        return None, "no_token_probs"
    masses = letter_masses(cands, len(order))
    if any(m <= 0 for m in masses):
        return None, "option_token_missing"
    presented = ppm_from_masses(masses)
    by_option = dict(zip(order, presented))
    return tuple(by_option[o] for o in options), ""


def score_json(options: Sequence[str], order: Sequence[str], ppm: Sequence[int] | None, reason: str) -> bytes:
    """Section 9 step 7: the canonical score JSON (the output artifact's bytes)."""
    obj = {"abstained": ppm is None, "options": list(options), "order": list(order),
           "ppm": list(ppm) if ppm is not None else None, "reason": reason}
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


# -- the adapter ----------------------------------------------------------------------------------------
class LlamaCppAdapter:
    """``score`` on the supervised local model host. ``models`` maps each ``provider:<name>`` model ref
    the host serves to its model id; ``key`` is the coordinator secret for the presented order."""
    name = NAME
    destination = DESTINATION

    def __init__(self, host, models: Mapping[str, str], *, store, recorder, cache,
                 clock: Callable[[], float], key: bytes) -> None:
        if not isinstance(key, (bytes, bytearray)) or not key:
            raise ValueError("key must be non-empty bytes")
        self.host = host
        self.models = dict(models)
        self.store, self.recorder, self.cache, self.clock = store, recorder, cache, clock
        self._key = bytes(key)

    def _fingerprint(self, model_id: str) -> str:
        """Host-config fingerprint for the cache entry name: kind, loopback URL, served model."""
        s = self.host.settings
        served = f"{model_id}@{s.model}" if s.model else model_id
        return provider_fingerprint(NAME, loopback_url(s.port), served)

    def health(self) -> dict:
        """No network call: the host is started lazily by the lease; only a failed host is unhealthy."""
        if getattr(self.host, "_state", None) == FAILED:
            return {"ok": False, "reason": "model host failed; run `hera host reset`"}
        return {"ok": True, "reason": ""}

    def capabilities(self) -> dict:
        return {"adapter": NAME, "destination": DESTINATION, "workloads": sorted(WORKLOADS),
                "models": sorted(self.models), "runtime": RUNTIME, "runtime_version": "", "slots": 1,
                "accel": None, "gpu_count": None, "mem_bytes": None, "healthy": self.health()["ok"]}

    def infer(self, spec: JobSpec, *, task_id: str | None = None) -> InferResult:
        raise InferenceRefused("not_supported", "the llamacpp adapter only scores")

    def _prompt_text(self, h: str) -> str:
        try:
            data = self.store.get(h)
        except Exception:
            raise InferenceRefused("input_missing", "the prompt artifact is missing or unreadable") from None
        if hashlib.sha256(data).hexdigest() != h:
            raise InferenceRefused("hash_mismatch", "the prompt does not match its hash")
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            raise InferenceRefused("bad_spec", "the prompt is not UTF-8 text") from None

    def score(self, spec: JobSpec, *, task_id: str | None = None) -> ScoreResult:
        if not isinstance(spec, JobSpec) or spec.workload != "score":
            raise InferenceRefused("not_supported", "the llamacpp adapter only scores")
        spec_hash = job_spec_hash(spec)                       # validates the whole spec (score is exact)
        model_id = self.models.get(spec.model_ref)
        if model_id is None:
            raise InferenceRefused("model_unavailable", "model_ref is not served by the local host")
        options = tuple(spec.params["options"])
        parents = label_parents(spec, spec_hash)
        cls = self.recorder.check_parents(parents)            # before any lookup, load or call
        order = presented_order(self._key, spec_hash, options)
        seen: dict = {}

        def run():
            text = self._prompt_text(spec.inputs[0])
            prompt = render_prompt(text, order)
            t0 = self.clock()
            try:
                status, body = self.host.n_probs_completion(
                    prompt, n_probs=max(N_PROBS, len(options)), max_tokens=1, model=model_id,
                    enable_thinking=False)
            except HostError:                                 # HostBusy, HostUnavailable, HostStartError
                ppm, reason = None, "host_unavailable"
            else:
                ppm, reason = score_reply(status, body, options, order)
            seen["wall_ms"] = round((self.clock() - t0) * 1000)
            h, label = self.recorder.record_output(score_json(options, order, ppm, reason),
                                                   label_inputs=parents, origin=ORIGIN)
            seen.update(label=label, ppm=ppm, reason=reason, order=order)
            return h, ppm is not None                         # an abstention is never cached

        c0 = self.clock()
        output, cached = cached_or_run(self.cache, cls, spec_hash, self._fingerprint(model_id),
                                       spec.determinism, run)
        if cached:
            # nothing ran; re-record so the label is raised if a parent got stricter
            data = self.store.get(output)
            h, label = self.recorder.record_output(data, label_inputs=parents, origin=ORIGIN)
            if h != output:
                raise InferenceRefused("hash_mismatch", "cached output does not match its hash")
            got = _parse_cached(data, options)
            ppm, reason, shown = got["ppm"], "", got["order"]
            wall_ms = round((self.clock() - c0) * 1000)
        else:
            label, ppm, reason, shown, wall_ms = (seen["label"], seen["ppm"], seen["reason"], seen["order"],
                                                  seen["wall_ms"])
        return ScoreResult(spec_hash=spec_hash, output=output, label=label, adapter=NAME, runtime_version="",
                           options=options, order=tuple(shown), ppm=ppm, abstained=ppm is None, reason=reason,
                           wall_ms=wall_ms, cached=cached)


def _parse_cached(data: bytes, options: tuple[str, ...]) -> dict:
    """A cached score JSON, checked against the spec (only non-abstained results are ever cached)."""
    try:
        obj = json.loads(data)
        ok = (isinstance(obj, dict) and obj.get("abstained") is False and tuple(obj["options"]) == options
              and sorted(obj["order"]) == sorted(options) and isinstance(obj["ppm"], list)
              and len(obj["ppm"]) == len(options) and sum(obj["ppm"]) == PPM
              and all(isinstance(p, int) and not isinstance(p, bool) and p >= 0 for p in obj["ppm"])
              and score_json(options, obj["order"], obj["ppm"], "") == bytes(data))
    except (ValueError, UnicodeDecodeError, KeyError, TypeError, RecursionError):
        ok = False
    if not ok:
        raise InferenceRefused("hash_mismatch", "cached output is not this spec's score")
    return {"ppm": tuple(obj["ppm"]), "order": tuple(obj["order"])}


def build(providers, *, store, recorder, cache, clock, key: bytes) -> list[LlamaCppAdapter]:
    """One adapter for ``providers.host`` (a ProviderSet's supervised host), if set, serving every
    provider attached to that host as ``provider:<name>``."""
    host = getattr(providers, "host", None)
    if host is None:
        return []
    models = {"provider:" + n: p.model_id for n, p in sorted(providers.items())
              if getattr(p, "host", None) is host and isinstance(getattr(p, "model_id", None), str)}
    return [LlamaCppAdapter(host, models, store=store, recorder=recorder, cache=cache, clock=clock, key=key)]
