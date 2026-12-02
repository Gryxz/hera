"""Shared provider flow. Adapters build and parse JSON bytes only; every request goes through
`Gateway.send`, so this package imports no network library.

Order of one call: build body -> consistency check -> budget check (nothing sent if it fails)
-> gateway -> status check -> parse -> ledger record. A transport failure after which the request
may have arrived records the pre-call estimate (`:transport_error:estimated`) before raising.
"""
from __future__ import annotations
import json
import math
import re
from dataclasses import dataclass
from typing import Sequence
from ..config import TierPrice
from ..ledger import Ledger
from ..privacy.gateway import TOOL_TIMEOUT, Gateway, Segment
from ..types import ModelReply, ToolCall, Usage
from .dialects import Dialect, classify_http, default_dialect, shape_of

_ID_OK = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
INVALID_TOOL = "__invalid__"
CALLS_SUFFIX = "#calls"
_RAW_CAP = 4000


@dataclass(frozen=True)
class Message:
    """One chat message. `artefact_id` must name a labelled artefact whose content is `data`
    (for a local destination the label is not required).

    ``tool_call_id`` is set on role "tool" messages (the result of one tool call).
    ``tool_calls`` (tuple of ToolCall) is set on role "assistant" messages that asked for tools; the
    calls are HERA's rendering of what the model sent and travel as a second labelled artefact,
    ``calls_artefact_id(message)``, whose content is ``render_calls_artefact(message.tool_calls)``."""
    role: str
    artefact_id: str
    data: bytes
    tool_call_id: str = ""
    tool_calls: tuple = ()


def calls_artefact_id(m: Message) -> str:
    return m.artefact_id + CALLS_SUFFIX


def args_text(call: ToolCall) -> str:
    """The exact JSON text of a call's arguments as every adapter encodes it."""
    return json.dumps(call.arguments, ensure_ascii=False)


def _string_leaves(obj, out: list[str]) -> None:
    if isinstance(obj, str):
        out.append(obj)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            _string_leaves(k, out)
            _string_leaves(v, out)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            _string_leaves(v, out)


def spec_strings(data: bytes) -> list[str]:
    """Every string of a toolspec segment (one neutral spec, or a list of them): the name, the
    description and every key and string inside the parameters. The top-level keys themselves are
    left out, since each wire format renames them ("parameters" is "input_schema" for Anthropic).
    ValueError if the bytes are not such a spec."""
    obj = json.loads(data.decode("utf-8"))
    specs = obj if isinstance(obj, list) else [obj]
    out: list[str] = []
    for spec in specs:
        if not isinstance(spec, dict) or not isinstance(spec.get("name"), str):
            raise ValueError("not a tool spec")
        for v in spec.values():
            _string_leaves(v, out)
    return out


def render_calls_artefact(calls: Sequence[ToolCall]) -> bytes:
    """Content of the labelled artefact that stands for an assistant message's tool calls: one JSON
    line per call (what the wire carries), then every string inside the arguments as raw text, so
    scanners see line starts and quotes exactly as written rather than JSON-escaped."""
    lines = [json.dumps({"id": c.id, "name": c.name, "arguments": c.arguments}, ensure_ascii=False)
             for c in calls]
    leaves: list[str] = []
    for c in calls:
        _string_leaves(c.arguments, leaves)
    return "\n".join(lines + leaves).encode("utf-8")


_LONE_SURROGATE = re.compile("[\ud800-\udfff]")


def scrub_surrogates(obj):
    """Replace every lone UTF-16 surrogate (JSON lets one through as an escape; UTF-8 and sqlite
    refuse it) with U+FFFD, in strings, dict keys and values, lists and tuples."""
    if isinstance(obj, str):
        return _LONE_SURROGATE.sub("\ufffd", obj)
    if isinstance(obj, dict):
        return {scrub_surrogates(k): scrub_surrogates(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return type(obj)(scrub_surrogates(v) for v in obj)
    return obj


def make_tool_call(index: int, call_id, name, arguments, seen: set[str]) -> ToolCall:
    """Normalise one call. Odd ids become ``call_<n>``; unparseable arguments or an odd name become
    a ToolCall named "__invalid__" whose arguments hold the raw text (capped)."""
    cid = call_id if isinstance(call_id, str) and _ID_OK.fullmatch(call_id) and call_id not in seen \
        else f"call_{index}"
    n = 0
    while cid in seen:                                   # bounded: the id never grows past 64 characters
        n += 1
        cid = f"call_{index}_{n}"
    seen.add(cid)
    if not (isinstance(name, str) and _ID_OK.fullmatch(name)) or name == INVALID_TOOL:
        raw = arguments if isinstance(arguments, str) else json.dumps(arguments, default=str)
        return ToolCall(cid, INVALID_TOOL, {"raw": str(raw)[:_RAW_CAP]})
    if isinstance(arguments, str):
        if not arguments.strip():
            parsed = {}
        else:
            try:
                parsed = scrub_surrogates(json.loads(arguments))
            except (ValueError, RecursionError):
                return ToolCall(cid, INVALID_TOOL, {"raw": scrub_surrogates(arguments[:_RAW_CAP])})
    else:
        parsed = scrub_surrogates(arguments)
    if not isinstance(parsed, dict):
        return ToolCall(cid, INVALID_TOOL, {"raw": json.dumps(parsed, default=str)[:_RAW_CAP]})
    return ToolCall(cid, name, parsed)


class ProviderBlocked(Exception):
    """The gateway refused to send (or could not). Carries the gateway's fixed reason only."""
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class ProviderError(Exception):
    """HTTP error status, malformed JSON or missing fields. Never carries payload text.

    ``kind`` is a short fixed word from ``dialects.ERROR_KINDS`` ("" when not classified);
    ``shape`` is the reply's structure with keys and value types only (never a value), for
    `hera providers check`. Neither is ever part of the message."""
    def __init__(self, message: str, status: int | None = None, *, kind: str = "",
                 shape: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.kind = kind
        self.shape = shape


class ReplyRejected(ProviderError):
    """A reply that arrived but cannot be used. ``had_reply`` says a model run happened (so it was
    probably billed): ``complete`` then records ``usage`` if the reply reported it, else the
    pre-call estimate. Raised by normalisation before the ledger row, or after it for a reply that
    parsed but is unusable (refusal, filtered, truncated); the row is always written first."""
    def __init__(self, message: str, status: int | None = None, *, kind: str, shape: str = "",
                 usage: Usage | None = None, usage_reported: bool = False,
                 had_reply: bool = False) -> None:
        super().__init__(message, status, kind=kind, shape=shape)
        self.usage = usage or Usage()
        self.usage_reported = usage_reported
        self.had_reply = had_reply


_UNUSABLE = {"refusal": "the provider refused the request",
             "content_filter": "the provider's content filter stopped the reply",
             "error": "the provider ended the reply with an error"}


def unusable_kind(reply: ModelReply) -> str:
    """Why a parsed reply cannot be acted on ("" if it can). Called after the ledger row."""
    if reply.end_reason in _UNUSABLE:
        return "provider_error" if reply.end_reason == "error" else reply.end_reason
    if reply.end_reason == "length" and not reply.text.strip() and not reply.tool_calls:
        return "truncated"            # the limit was spent (often on hidden thinking) before any answer
    return ""


def estimate_usd(price: TierPrice, payload_bytes: int, max_tokens: int) -> float:
    """Pre-call estimate used for the cap check. Code and JSON tokenise at roughly 3 bytes per
    token, not the 4 typical of prose, so 3 is used: over-estimating stops a call early, while
    under-estimating lets a cap be overshot by one call."""
    return (payload_bytes / 3 * price.input + max_tokens * price.output) / 1e6


def _error_message(body: bytes) -> str:
    try:
        obj = json.loads(body)
    except Exception:
        return ""
    if not isinstance(obj, dict):
        return ""
    err = obj.get("error")
    msg = err.get("message") if isinstance(err, dict) else obj.get("message")
    return msg[:200] if isinstance(msg, str) else ""


def _body_contains(body_text: str, text: str) -> bool:
    return any(json.dumps(text, ensure_ascii=a)[1:-1] in body_text for a in (False, True))


class BaseProvider:
    DEFAULT_KIND = "openai_compat"       # which default dialect applies when none is named

    def __init__(self, name: str, tier: str, model_id: str, gateway: Gateway, ledger: Ledger, *,
                 destination_name: str | None = None, dialect: Dialect | None = None) -> None:
        self.name, self.tier, self.model_id = name, tier, model_id
        self.dialect = dialect or default_dialect(self.DEFAULT_KIND)
        self._check_family()
        self.gateway, self.ledger = gateway, ledger
        self.destination_name = destination_name or name
        dest = gateway.destinations.get(self.destination_name)
        if dest is None:
            raise ValueError(f"unknown destination {self.destination_name!r}")
        # the "local" tier is free and exempt from caps, so it must really be this machine
        if (tier == "local") != bool(dest.local):
            raise ValueError("tier 'local' and a loopback destination must go together")

    FAMILY = "openai_chat"

    def _check_family(self) -> None:
        if self.dialect.family != self.FAMILY:
            raise ValueError(f"dialect {self.dialect.name!r} speaks {self.dialect.family}, "
                             f"not {self.FAMILY}")

    # -- subclass hooks
    def _build(self, messages: Sequence[Message], max_tokens: int, tools: Sequence,
               options: dict) -> bytes:
        raise NotImplementedError

    def _parse(self, body: bytes) -> ModelReply:
        raise NotImplementedError

    def render_tools(self, specs: Sequence[dict]) -> list[dict]:
        """Neutral specs {"name","description","parameters"} -> this provider's ``tools`` shape."""
        raise NotImplementedError

    def normalise_tool_calls(self, reply: ModelReply) -> tuple[ToolCall, ...]:
        """The reply's tool calls as ToolCall objects (see ``make_tool_call``)."""
        raise NotImplementedError

    def _args_in_body(self, call: ToolCall, body_text: str) -> bool:
        """Is the call's argument text JSON-encoded in the request body? Default: the arguments
        travel as a JSON *string* (OpenAI style), so they appear escaped."""
        return _body_contains(body_text, args_text(call))

    # -- shared flow
    def complete(self, messages: Sequence[Message], *, max_tokens: int, task_id: str | None = None,
                 purpose: str = "implement", tools: Sequence = (), extra_segments: Sequence[Segment] = (),
                 **options) -> ModelReply:
        """``extra_segments`` are labelled segments that reach the body through ``tools``, not as
        messages: the tool specs once a tool pack is offered (``toolspec:<hash>``, docs/TOOLS.md
        section 9). They go to the gateway after the messages' segments, and every string of each
        must be in the body. None given: the request is exactly what it was before."""
        messages = list(messages)
        extra = list(extra_segments)
        self._validate(messages)
        body = self._build(messages, max_tokens, tools, options)
        self._check_body(messages, body, extra)
        price = self.ledger.prices[self.tier]
        estimate = estimate_usd(price, len(body), max_tokens)
        # hold the estimate against the caps while the call is in flight (atomic across
        # processes); every path below either records the call against the hold or releases it
        held = self.ledger.reserve(task_id=task_id, tier=self.tier, estimate_usd=estimate)
        try:
            segments: list[Segment] = []
            for m in messages:
                segments.append(Segment(m.artefact_id, m.data))
                if m.tool_calls:
                    segments.append(Segment(calls_artefact_id(m), render_calls_artefact(m.tool_calls)))
            segments.extend(extra)
            result = self.gateway.send(self.destination_name, segments,
                                       purpose=purpose, task_id=task_id, envelope=lambda segs: body)
            if not result.sent and result.transport_error:
                # allowed by the gateway but unanswered: a provider failure (it may have been received,
                # and possibly billed, by the provider), never a privacy block
                if result.may_have_arrived and self.tier != "local":
                    # a request that left may have been billed in full: record the pre-call estimate so
                    # the caps see it (conservative: input at 3 bytes per token plus max_tokens of output)
                    self.ledger.record(
                        tier=self.tier,
                        usage=Usage(input_tokens=math.ceil(len(body) / 3), output_tokens=max_tokens),
                        task_id=task_id, purpose=f"{purpose}:transport_error:estimated",
                        destination=self.destination_name, model_id=self.model_id,
                        reservation_id=held)
                    held = None
                # a passed deadline is named so a caller can tell it from a dropped connection
                raise ProviderError(f"the provider could not be reached ({result.reason})",
                                    kind="timeout" if result.reason == TOOL_TIMEOUT else "")
            if not result.sent:
                raise ProviderBlocked(result.reason)
            if result.status is None or not 200 <= result.status < 300:
                detail = _error_message(result.body)
                raise ProviderError(f"provider returned HTTP {result.status}" +
                                    (f": {detail}" if detail else ""), status=result.status,
                                    kind=classify_http(self.dialect, result.status, result.body),
                                    shape=shape_of(result.body))
            try:
                reply = self._parse(result.body)
            except Exception as e:
                rej = e if isinstance(e, ReplyRejected) else None
                usage, suffix = Usage(), "unparsed"
                if rej is not None and rej.had_reply:
                    # a model run happened: record what it reported, else the pre-call estimate
                    # (conservative: a full max_tokens of output), never a free call
                    if rej.usage_reported:
                        usage, suffix = rej.usage, f"rejected:{rej.kind}"
                    elif self.tier != "local":
                        usage = Usage(input_tokens=math.ceil(len(body) / 3), output_tokens=max_tokens)
                        suffix = f"rejected:{rej.kind}:estimated"
                self.ledger.record(tier=self.tier, usage=usage, task_id=task_id,
                                   purpose=f"{purpose}:{suffix}", destination=self.destination_name,
                                   model_id=self.model_id, reservation_id=held)
                held = None
                if rej is not None:
                    rej.status = result.status
                    raise
                if isinstance(e, ProviderError):
                    raise
                raise ProviderError("malformed provider response", status=result.status,
                                    kind="malformed", shape=shape_of(result.body)) from None
            if not reply.usage_reported and self.tier != "local":
                # never record a paid call as free: fall back to a size-based estimate and say so;
                # hidden reasoning is not in the text, so when it was seen assume the whole limit.
                # Tool-call arguments are output too, and sizes use the same 3 bytes per token as
                # the pre-call estimate, so a large tool call is never billed as almost free
                generated = len(reply.text.encode("utf-8", "replace"))
                if reply.tool_calls:
                    generated += len(json.dumps(list(reply.tool_calls), ensure_ascii=False,
                                                default=str).encode("utf-8", "replace"))
                out = max_tokens if reply.reasoning_seen else min(max_tokens, max(1, math.ceil(generated / 3)))
                reply.usage = Usage(input_tokens=math.ceil(len(body) / 3), output_tokens=out)
                purpose = f"{purpose}:estimated"
            self.ledger.record(tier=self.tier, usage=reply.usage, task_id=task_id, purpose=purpose,
                               destination=self.destination_name,
                               model_id=reply.model_id or self.model_id, reservation_id=held)
            held = None
        except BaseException:
            # nothing was recorded against the hold (blocked, unanswered, non-2xx, or an error
            # before any record): drop it. A crash before this runs leaves the row, which the
            # dead-pid sweep later charges as an estimated call (fail closed)
            if held is not None:
                self.ledger.release(held)
            raise
        bad = unusable_kind(reply)
        if bad:
            raise ReplyRejected(_UNUSABLE.get(reply.end_reason, "the reply was cut off before any answer"),
                                status=result.status, kind=bad, shape=shape_of(result.body),
                                usage=reply.usage, usage_reported=reply.usage_reported, had_reply=True)
        return reply

    @staticmethod
    def _validate(messages: Sequence[Message]) -> None:
        for m in messages:
            if m.tool_calls and m.role != "assistant":
                raise ProviderError("tool calls on a message that is not from the assistant")
            if m.role == "tool" and not _ID_OK.fullmatch(m.tool_call_id or ""):
                raise ProviderError("tool message without a valid tool call id")
            if m.role != "tool" and m.tool_call_id:
                raise ProviderError("tool call id on a message that is not a tool result")

    def _check_body(self, messages: Sequence[Message], body: bytes,
                    extra_segments: Sequence[Segment] = ()) -> None:
        try:
            text = body.decode("utf-8")
            ok = True
            for m in messages:
                ok = ok and _body_contains(text, m.data.decode("utf-8"))
                if m.tool_call_id:
                    ok = ok and _body_contains(text, m.tool_call_id)
                for c in m.tool_calls:
                    ok = ok and (_body_contains(text, c.id) and _body_contains(text, c.name)
                                 and self._args_in_body(c, text))
            for seg in extra_segments:
                ok = ok and all(_body_contains(text, x) for x in spec_strings(seg.data))
        except (UnicodeError, ValueError):
            ok = False
        if not ok:
            raise ProviderError("request body does not match inspected segments")
