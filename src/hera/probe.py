"""`hera probe api <dest>` and `hera probe local` (E0): one real call each, to see the wire.

Both send a fixed public string written here, never anything from a repository, and print the
reply's SHAPE (keys and value types, `providers.dialects.shape_of`) and counts, never a body.

- api: one call to a configured remote provider through ``provider.complete``, so through the
  gateway (transmission log) and the ledger (caps checked before the send, a cost row after). No key
  in the environment: refused before anything is built or sent, naming ``key_env``.
- local: one chat completion on the supervised local model host through
  ``ModelHost.n_probs_completion`` (127.0.0.1 only), asking for the top candidates of the first
  token. ``option_tokens_present`` says whether every option token of the fixed question is among
  them. A reply without token probabilities is reported as unusable for scoring; nothing is guessed
  from the reply text.

Nothing in this module opens a connection or reads a clock.
"""
from __future__ import annotations

import json
from typing import Mapping

from .ledger import BudgetExceeded
from .privacy.labels import label_builtin
from .providers.base import Message, ProviderBlocked, ProviderError
from .providers.dialects import shape_of

API_PROMPT = b"Reply with the single word: ready"
API_ARTEFACT_ID = "hera:probe:api:v1"
API_MAX_TOKENS = 16
API_PURPOSE = "probe"

LOCAL_PROMPT = "Answer with one letter only. Which of these is a colour? A) red B) seven. Answer:"
LOCAL_OPTIONS = ("A", "B")
LOCAL_N_PROBS = 10

UNUSABLE = "unusable for score"


# ---- api -------------------------------------------------------------------------------------------------
def key_problem(name: str, spec, env: Mapping[str, str]) -> str:
    """Why `hera probe api <name>` must not even start, or "". Never contains a key value."""
    if spec.local or spec.tier == "local":
        return f"provider {name!r} is local; use `hera probe local`"
    if not spec.key_env:
        return f"provider {name!r} has no key_env configured; nothing was sent"
    if not env.get(spec.key_env):
        return f"environment variable {spec.key_env} (key_env of provider {name!r}) is not set; nothing was sent"
    return ""


class _Tap:
    """Stands in for the provider's gateway for one call and keeps the raw SendResult (only its
    shape is reported)."""
    def __init__(self, gateway) -> None:
        self._gw = gateway
        self.last = None

    def __getattr__(self, name):
        return getattr(self._gw, name)

    def send(self, *args, **kwargs):
        self.last = self._gw.send(*args, **kwargs)
        return self.last


def api_probe(provider, labels) -> dict:
    """One call of the fixed public prompt through ``provider.complete``. Returns the report dict;
    ``ok`` is False with ``error`` when the call was refused (cap, block) or failed."""
    label_builtin(labels, artefact_id=API_ARTEFACT_ID, data=API_PROMPT)
    tap = _Tap(provider.gateway)
    original, provider.gateway = provider.gateway, tap
    out: dict = {"ok": False, "destination": provider.name, "response_shape": "", "sent": False}
    try:
        reply = provider.complete([Message("user", API_ARTEFACT_ID, API_PROMPT)], max_tokens=API_MAX_TOKENS,
                                  purpose=API_PURPOSE)
    except BudgetExceeded as e:
        out["error"] = f"refused: {e.cap} cap would be exceeded; nothing was sent"
        return out
    except ProviderBlocked as e:
        out["error"] = f"blocked by the gateway: {e.reason}"
        return out
    except ProviderError as e:
        out["error"] = "provider failed" + (f" (HTTP {e.status})" if e.status else f": {e}")
        out["kind"] = e.kind or ""
        out["response_shape"] = e.shape or (shape_of(tap.last.body) if tap.last is not None else "")
        out["sent"] = bool(tap.last is not None and tap.last.sent)
        # a transport error after the request may have left: it may have been received (and billed);
        # the ledger already holds the estimate, the report says so too
        out["may_have_arrived"] = bool(tap.last is not None and tap.last.may_have_arrived)
        return out
    finally:
        provider.gateway = original
    u = reply.usage
    out.update(ok=True, sent=True, response_shape=shape_of(tap.last.body), http_status=tap.last.status,
               usage_reported=reply.usage_reported, input_tokens=u.input_tokens, output_tokens=u.output_tokens,
               end_reason=reply.end_reason or "", reasoning_seen=reply.reasoning_seen,
               reply_has_text=bool(reply.text.strip()))
    return out


# ---- local -----------------------------------------------------------------------------------------------
def _tokens(items) -> list[str] | None:
    """Token strings of a candidate list whose entries carry a numeric probability; None if the list
    is not one."""
    if not isinstance(items, list) or not items:
        return None
    out = []
    for c in items:
        if not isinstance(c, dict):
            return None
        tok = c.get("token", c.get("tok_str"))
        p = c.get("logprob", c.get("prob"))
        if not isinstance(tok, str) or isinstance(p, bool) or not isinstance(p, (int, float)):
            return None
        out.append(tok)
    return out


def first_token_candidates(obj) -> list[str] | None:
    """The candidate tokens the server reported for the FIRST generated token, or None when the reply
    carries no token probabilities. Shapes read (all documented llama.cpp / OpenAI forms):
    choices[0].logprobs.content[0].top_logprobs[*].token, completion_probabilities[0].probs[*].tok_str,
    completion_probabilities[0].top_logprobs[*].token and .top_probs[*].token."""
    if not isinstance(obj, dict):
        return None
    try:
        content = obj["choices"][0]["logprobs"]["content"]
        got = _tokens(content[0]["top_logprobs"])
        if got is not None:
            return got
    except (KeyError, IndexError, TypeError):
        pass
    probs = obj.get("completion_probabilities")
    if not isinstance(probs, list) or not probs or not isinstance(probs[0], dict):
        try:                                           # some servers nest it in the choice
            probs = obj["choices"][0]["completion_probabilities"]
        except (KeyError, IndexError, TypeError):
            return None
        if not isinstance(probs, list) or not probs or not isinstance(probs[0], dict):
            return None
    for key in ("probs", "top_logprobs", "top_probs"):
        got = _tokens(probs[0].get(key))
        if got is not None:
            return got
    return None


def local_result(status: int, body: bytes, options=LOCAL_OPTIONS) -> dict:
    """The local probe's report from one reply (pure). ``ok``: HTTP 200 and a JSON object.
    ``option_tokens_present``: every option is among the first token's candidates (whitespace
    stripped). Without probabilities it is False and the report says the server is unusable."""
    try:
        obj = json.loads(body)
    except (ValueError, UnicodeDecodeError, RecursionError):
        obj = None
    ok = status == 200 and isinstance(obj, dict)
    out = {"ok": ok, "http_status": status, "response_shape": shape_of(body), "option_tokens_present": False,
           "usable_for_score": False, "options": list(options)}
    if not ok:
        out["note"] = f"no usable reply (HTTP {status}); {UNUSABLE}"
        return out
    cands = first_token_candidates(obj)
    if cands is None:
        out["candidates_reported"] = 0
        out["note"] = ("the reply carries no token probabilities (n_probs / top_logprobs not honoured): "
                       f"{UNUSABLE}; nothing is guessed from the reply text")
        return out
    seen = {c.strip() for c in cands}
    missing = [o for o in options if o not in seen]
    out["candidates_reported"] = len(cands)
    if missing:
        out["note"] = (f"token probabilities present but option token(s) {', '.join(missing)} not among the "
                       f"{len(cands)} candidates: {UNUSABLE}")
        return out
    out["option_tokens_present"] = True
    # usable only if the scorer itself would score this reply (valid probabilities, every option > 0)
    from .inference.adapters.llamacpp import score_reply
    _, reason = score_reply(status, body, list(options), list(options))
    if reason:
        out["note"] = f"the option tokens are present but the scorer would abstain ({reason}): {UNUSABLE}"
        return out
    out.update(usable_for_score=True, note="every option token is among the first token's candidates")
    return out


def local_probe(host, *, model: str = "") -> dict:
    """One n_probs completion of the fixed question on the supervised host (HostError propagates)."""
    status, body = host.n_probs_completion(LOCAL_PROMPT, n_probs=LOCAL_N_PROBS, max_tokens=1, model=model)
    return local_result(status, body)
