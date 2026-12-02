"""Tier 2 `serve` mode of the worker program (docs/DHCA-v2.md D3 and section 6; unit W4.8).

A worker in serve mode answers one more route on its mutual-TLS listener (`worker/server.py`):
`POST /v1/chat/completions`. This module decides what is forwarded and forwards it; it imports no
network library. The one request it makes goes through `hera.modelhost.loopback_post`, the
loopback helper that can name no host but 127.0.0.1, so the model server (llama-server, vLLM,
Ollama) binds 127.0.0.1 and no model-server port is ever exposed.

What is forwarded (`chat_subset`): the OpenAI chat-completions JSON subset HERA's own adapter sends,
re-encoded from the parsed values, never the received bytes. Any other top-level field is refused,
because a field this module does not know could choose another model, an adapter, a server-side tool
that reaches the network, or a stream (`lora`, `web_search_options`, `n_probs`, `stream: true`, ...).
Message content is plain text only (a content part list could carry an image URL); tools are
`function` tools only, and their parameter schemas may hold only local (`#...`) references; `model` must name the one model this worker serves, and every request is
checked against the worker's `models.lock` again (SEC.3: a model taken out of the lock stops being
served at once). `max_tokens` (or `max_completion_tokens`) is required and bounded, so every
generation is bounded and the forwarding timeout can be.

Sizes: a request over `MAX_SERVE_REQUEST_BYTES` is dropped unread by the listener; a reply over
`TIER2_COMPLETION_CAP_BYTES` (the tier 2 completion cap of DHCA-v2 section 5, the same 2,000,000 bytes
the coordinator's gateway reads for a worker-kind destination) is not forwarded. Non-streaming
only. Nothing here logs a request or a reply."""
from __future__ import annotations

import dataclasses
import json
import math
from pathlib import Path

from .. import modelhost, modelpolicy

SERVE_PATH = "/v1/chat/completions"
MAX_SERVE_REQUEST_BYTES = 2_000_000          # the gateway's max_payload_bytes default: it sends nothing larger
TIER2_COMPLETION_CAP_BYTES = 2_000_000       # DHCA-v2 section 5 (W4.4a): a tier 2 completion fits
MAX_ERROR_BODY_BYTES = 64 * 1024             # a model server's error reply is passed on only up to this
MAX_FORWARD_TIMEOUT_S = modelhost.MAX_LOOPBACK_POST_TIMEOUT_S      # 600 s
DEFAULT_FORWARD_TIMEOUT_S = 570.0            # below the coordinator's 600 s, so the worker answers first
MAX_TOKENS_LIMIT = 65536
DEFAULT_MAX_TOKENS = 8192
MAX_MESSAGES = 1024
MAX_TOOLS = 128
MAX_STOP = 4

_TOP_KEYS = frozenset({"model", "messages", "max_tokens", "max_completion_tokens", "stream", "store",
                       "temperature", "top_p", "stop", "seed", "tools", "tool_choice", "parallel_tool_calls",
                       "chat_template_kwargs", "reasoning_effort"})
_MESSAGE_KEYS = frozenset({"role", "content", "tool_calls", "tool_call_id", "name"})
_ROLES = frozenset({"system", "developer", "user", "assistant", "tool"})
_TOOL_KEYS = frozenset({"name", "description", "parameters", "strict"})
_TOOL_CHOICES = frozenset({"none", "auto", "required"})
_REASONING = frozenset({"none", "minimal", "low", "medium", "high"})
_TEMPLATE_KEYS = frozenset({"enable_thinking"})


class Refused(Exception):
    """A request this worker does not forward: an HTTP status and a fixed message (never content)."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status, self.message = status, message


def error_body(message: str) -> bytes:
    """An OpenAI-style error object with a fixed HERA message (the coordinator shows `message`)."""
    return json.dumps({"error": {"message": message, "type": "hera_worker"}},
                      separators=(",", ":")).encode("ascii")


# ================================================================ settings

@dataclasses.dataclass(frozen=True)
class ServeSettings:
    """The serve-mode keys of the worker config. `port`: the model server's port on 127.0.0.1.
    `model`: the name requests must use, the `name` of a `models.lock` entry. `model_path`: the
    absolute path of the model file or folder that server loads; it must pass SEC.3 against the
    lock at start (`check_served_model`). `lock`: the lock file ("" = `<HERA_HOME>/models.lock`)."""
    port: int
    model: str
    model_path: str
    lock: str = ""
    timeout_s: float = DEFAULT_FORWARD_TIMEOUT_S
    max_tokens: int = DEFAULT_MAX_TOKENS

    def __post_init__(self) -> None:
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise ValueError("serve_port must be the model server's port on 127.0.0.1 (1-65535)")
        if (not isinstance(self.model, str) or not self.model or len(self.model) > 255
                or any(c in self.model for c in "/\\\0") or not self.model.isprintable()):
            raise ValueError("serve_model must be the plain name of a models.lock entry")
        if not isinstance(self.model_path, str) or not self.model_path:
            raise ValueError("serve_model_path must be the absolute path of the served model")
        if not isinstance(self.lock, str):
            raise ValueError("models_lock must be a path or empty")
        t = self.timeout_s
        if isinstance(t, bool) or not isinstance(t, (int, float)) or not math.isfinite(t) \
                or not 0 < t <= MAX_FORWARD_TIMEOUT_S:
            raise ValueError(f"serve_timeout_s must be above 0 and at most {MAX_FORWARD_TIMEOUT_S:g} seconds")
        if type(self.max_tokens) is not int or not 1 <= self.max_tokens <= MAX_TOKENS_LIMIT:
            raise ValueError(f"serve_max_tokens must be an integer from 1 to {MAX_TOKENS_LIMIT}")

    @property
    def lock_path(self) -> Path | None:
        return Path(self.lock) if self.lock else None


def check_served_model(settings: ServeSettings) -> tuple[str, ...]:
    """SEC.3 on the worker: the served model file (or folder) passes `modelpolicy.check_model`
    against this worker's lock, and `settings.model` is the lock name of one of its digests.
    Returns those digests; `modelpolicy.ModelRefused` (a ValueError) otherwise."""
    _path, digests = modelpolicy.check_model(settings.model_path, file_only=False, lock=settings.lock_path)
    data = modelpolicy.load_lock(settings.lock_path) or {"models": {}}
    names = {data["models"][d]["name"] for d in digests if d in data["models"]}
    if settings.model not in names:
        raise modelpolicy.ModelRefused(f"serve_model {settings.model!r} is not the models.lock name of "
                                       "the file at serve_model_path")
    return digests


def still_locked(settings: ServeSettings, digests: tuple[str, ...]) -> bool:
    """Is `settings.model` still the lock name of a digest checked at start? Read per request."""
    try:
        data = modelpolicy.load_lock(settings.lock_path)
    except modelpolicy.ModelRefused:
        return False
    if data is None:
        return False
    return any(data["models"].get(d, {}).get("name") == settings.model for d in digests)


# ================================================================ the forwarded subset (pure)

def _no_duplicates(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise Refused(400, "duplicate key in the request")
        out[k] = v
    return out


def _no_constant(_text):
    raise Refused(400, "NaN and Infinity are not allowed")


def _is_number(v) -> bool:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return False
    try:
        return math.isfinite(v)
    except OverflowError:                 # a JSON int too large for a float
        return False


def _text(v, what: str) -> str:
    if not isinstance(v, str):
        raise Refused(400, f"{what} must be text")
    return v


def _message(m) -> dict:
    if not isinstance(m, dict) or not set(m) <= _MESSAGE_KEYS or m.get("role") not in _ROLES:
        raise Refused(400, "a message is not a plain chat message")
    role = m["role"]
    out: dict = {"role": role}
    if "name" in m:
        out["name"] = _text(m["name"], "a message name")
    calls = m.get("tool_calls")
    if calls is not None:
        if role != "assistant" or not isinstance(calls, list) or not calls or len(calls) > MAX_TOOLS:
            raise Refused(400, "tool_calls belong to an assistant message")
        out["tool_calls"] = [_tool_call(c) for c in calls]
    content = m.get("content")
    if content is None and not (role == "assistant" and calls):
        raise Refused(400, "message content must be text")
    if content is not None:
        out["content"] = _text(content, "message content")        # never a part list (an image URL)
    if role == "tool":
        out["tool_call_id"] = _text(m.get("tool_call_id"), "tool_call_id")
    elif "tool_call_id" in m:
        raise Refused(400, "tool_call_id belongs to a tool message")
    return out


def _tool_call(c) -> dict:
    if (not isinstance(c, dict) or set(c) != {"id", "type", "function"} or c["type"] != "function"
            or not isinstance(c["function"], dict) or set(c["function"]) != {"name", "arguments"}):
        raise Refused(400, "a tool call is not a function call")
    return {"id": _text(c["id"], "a tool call id"), "type": "function",
            "function": {"name": _text(c["function"]["name"], "a tool name"),
                         "arguments": _text(c["function"]["arguments"], "tool call arguments")}}


_REF_KEYS = frozenset({"$ref", "$dynamicRef", "$recursiveRef"})


def _local_refs_only(schema) -> None:
    """Refuse a schema reference that is not local (`#...`), at any depth: a remote `$ref` could
    make a schema-to-grammar step on the model server fetch a URL. Walked without recursion."""
    stack = [schema]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            for k, v in node.items():
                if k in _REF_KEYS and not (isinstance(v, str) and v.startswith("#")):
                    raise Refused(400, "tool parameters may only use local references (#...)")
                stack.append(v)
        elif isinstance(node, list):
            stack.extend(node)


def _tool(t) -> dict:
    if (not isinstance(t, dict) or set(t) != {"type", "function"} or t["type"] != "function"
            or not isinstance(t["function"], dict) or not set(t["function"]) <= _TOOL_KEYS):
        raise Refused(400, "only function tools are forwarded")          # no server-side tool reaches the network
    f = t["function"]
    out: dict = {"name": _text(f.get("name"), "a tool name")}
    if "description" in f:
        out["description"] = _text(f["description"], "a tool description")
    if "parameters" in f:
        if not isinstance(f["parameters"], dict):
            raise Refused(400, "tool parameters must be a JSON schema object")
        _local_refs_only(f["parameters"])
        out["parameters"] = f["parameters"]
    if "strict" in f:
        if not isinstance(f["strict"], bool):
            raise Refused(400, "tool strict must be true or false")
        out["strict"] = f["strict"]
    return {"type": "function", "function": out}


def chat_subset(body: bytes, *, model: str, max_tokens: int) -> bytes:
    """The body to forward: the request re-encoded from its allowed fields, `model` set to the
    served model and `stream` false. `Refused` (400; 403 for another model) for anything else."""
    try:
        obj = json.loads(body.decode("utf-8"), object_pairs_hook=_no_duplicates, parse_constant=_no_constant)
    except Refused:
        raise
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise Refused(400, "the request is not UTF-8 JSON") from None
    if not isinstance(obj, dict):
        raise Refused(400, "the request is not a JSON object")
    if not set(obj) <= _TOP_KEYS:
        raise Refused(400, "a request field is not forwarded on tier 2")
    if obj.get("model") != model:
        raise Refused(403, "this worker does not serve that model")
    if obj.get("stream", False) is not False:
        raise Refused(400, "tier 2 is non-streaming")
    if obj.get("store", False) is not False:
        raise Refused(400, "store must be false")
    out: dict = {"model": model}
    msgs = obj.get("messages")
    if not isinstance(msgs, list) or not 1 <= len(msgs) <= MAX_MESSAGES:
        raise Refused(400, f"messages must be a list of 1 to {MAX_MESSAGES} messages")
    out["messages"] = [_message(m) for m in msgs]
    limits = [k for k in ("max_tokens", "max_completion_tokens") if k in obj]
    if len(limits) != 1:
        raise Refused(400, "exactly one of max_tokens and max_completion_tokens is required")
    n = obj[limits[0]]
    if type(n) is not int or not 1 <= n <= max_tokens:
        raise Refused(400, f"{limits[0]} must be an integer from 1 to {max_tokens}")
    out[limits[0]] = n
    out["stream"] = False
    if "temperature" in obj:
        if not _is_number(obj["temperature"]) or not 0 <= obj["temperature"] <= 2:
            raise Refused(400, "temperature must be a number from 0 to 2")
        out["temperature"] = obj["temperature"]
    if "top_p" in obj:
        if not _is_number(obj["top_p"]) or not 0 <= obj["top_p"] <= 1:
            raise Refused(400, "top_p must be a number from 0 to 1")
        out["top_p"] = obj["top_p"]
    if "seed" in obj:
        if type(obj["seed"]) is not int:
            raise Refused(400, "seed must be an integer")
        out["seed"] = obj["seed"]
    if "stop" in obj:
        stop = obj["stop"]
        if isinstance(stop, str):
            out["stop"] = stop
        elif isinstance(stop, list) and len(stop) <= MAX_STOP and all(isinstance(s, str) for s in stop):
            out["stop"] = list(stop)
        else:
            raise Refused(400, f"stop must be text or a list of at most {MAX_STOP} texts")
    if "tools" in obj:
        tools = obj["tools"]
        if not isinstance(tools, list) or len(tools) > MAX_TOOLS:
            raise Refused(400, f"tools must be a list of at most {MAX_TOOLS} function tools")
        out["tools"] = [_tool(t) for t in tools]
    if "tool_choice" in obj:
        tc = obj["tool_choice"]
        if isinstance(tc, str) and tc in _TOOL_CHOICES:
            out["tool_choice"] = tc
        elif (isinstance(tc, dict) and set(tc) == {"type", "function"} and tc["type"] == "function"
              and isinstance(tc["function"], dict) and set(tc["function"]) == {"name"}):
            out["tool_choice"] = {"type": "function", "function": {"name": _text(tc["function"]["name"],
                                                                                  "a tool name")}}
        else:
            raise Refused(400, "tool_choice is not none, auto, required or one function")
    if "parallel_tool_calls" in obj:
        if not isinstance(obj["parallel_tool_calls"], bool):
            raise Refused(400, "parallel_tool_calls must be true or false")
        out["parallel_tool_calls"] = obj["parallel_tool_calls"]
    if "chat_template_kwargs" in obj:
        kw = obj["chat_template_kwargs"]
        if (not isinstance(kw, dict) or not set(kw) <= _TEMPLATE_KEYS
                or not all(isinstance(v, bool) for v in kw.values())):
            raise Refused(400, "chat_template_kwargs may only set enable_thinking")
        out["chat_template_kwargs"] = dict(kw)
    if "reasoning_effort" in obj:
        if obj["reasoning_effort"] not in _REASONING:
            raise Refused(400, "reasoning_effort is not a known level")
        out["reasoning_effort"] = obj["reasoning_effort"]
    try:
        return json.dumps(out, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except UnicodeEncodeError:                           # a lone surrogate escape ("\ud800") in the request
        raise Refused(400, "the request holds text that is not valid Unicode") from None


def _json_object(data: bytes):
    try:
        obj = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    return obj if isinstance(obj, dict) else None


# ================================================================ the forwarder

class Forwarder:
    """Serve mode: `handle(body) -> (http status, reply body)` for one chat request. Built once at
    start, which refuses (ValueError) unless the served model passes SEC.3 (`check_served_model`)."""

    def __init__(self, settings: ServeSettings) -> None:
        self.settings = settings
        self.digests = check_served_model(settings)
        self.forwarded = 0                       # requests sent on to 127.0.0.1 (tests)

    def handle(self, body: bytes) -> tuple[int, bytes]:
        s = self.settings
        try:
            out = chat_subset(body, model=s.model, max_tokens=s.max_tokens)
        except Refused as r:
            return r.status, error_body(r.message)
        if not still_locked(s, self.digests):
            return 403, error_body("the served model is no longer in this worker's models.lock")
        self.forwarded += 1
        try:
            status, data = modelhost.loopback_post(s.port, SERVE_PATH, out, timeout=s.timeout_s,
                                                   max_reply_bytes=TIER2_COMPLETION_CAP_BYTES)
        except modelhost.HostError:
            return 503, error_body("the model server on this worker did not answer")
        if len(data) > TIER2_COMPLETION_CAP_BYTES:
            return 502, error_body("the model server's reply is larger than the tier 2 cap")
        if status == 200:
            obj = _json_object(data)
            if obj is None or not isinstance(obj.get("choices"), list):
                return 502, error_body("the model server's reply is not a chat completion")
            return 200, data
        if status == 503:
            return 503, error_body("the model server on this worker is busy")
        if not 400 <= status <= 599:
            return 502, error_body("the model server answered with an unexpected status")
        if len(data) <= MAX_ERROR_BODY_BYTES and _json_object(data) is not None:
            return status, data
        return status, error_body("the model server refused the request")
