"""Conformance check of a live local model endpoint (`hera host check`).

It runs against the endpoint the model host supervises (or the configured external one) and goes
through the existing local path only: the model list is the host's own GET to 127.0.0.1, and every
generation is a request of the real local provider through the gateway's loopback destination, built
exactly as the agent builds it (HERA's tool format, the host's thinking-off shaping, the lease, the
context cap). Nothing here opens a socket or imports a network library.

Five items, each pass or fail, never guessed:
  models        the endpoint lists at least one model
  chat          a plain completion returns text
  tool_call     a request with a tool gets a well-formed call back, and the result sent back (assistant
                tool call + tool message, HERA's format) is accepted and answered
  max_tokens    a request that invites a long answer stops at max_tokens
  thinking_off  no reply anywhere in the run carries reasoning: no reasoning/reasoning_content/thinking
                field, no reasoning part and no <think> block in the content; the item's own probe
                must be answered

No reply text is printed or logged: only counts and field names.
"""
from __future__ import annotations

import json
from dataclasses import dataclass

from .modelhost import HostError, ModelHost
from .providers.base import INVALID_TOOL, Message, ProviderBlocked, ProviderError

REASONING_FIELDS = ("reasoning_content", "reasoning", "thinking", "reasoning_details")
REASONING_PART_TYPES = ("thinking", "reasoning", "reasoning_text", "redacted_thinking")
CHAT_PROMPT = b"Reply with the single word: ready"
ARITH_PROMPT = b"What is 17 times 23? Reply with the number only."
COUNT_PROMPT = b"Count from 1 to 200, one number per line."
TOOL_PROMPT = b"Call the function add with a=2 and b=3. Do not answer in text."
MAX_TOKENS_PROBE = 16
ADD_TOOL = {"name": "add", "description": "Add two integers.",
            "parameters": {"type": "object",
                           "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}},
                           "required": ["a", "b"]}}


@dataclass(frozen=True)
class CheckItem:
    name: str
    ok: bool
    detail: str

    def to_dict(self) -> dict:
        return {"name": self.name, "ok": self.ok, "detail": self.detail}


class _Tap:
    """Stands in for the provider's gateway for one run and keeps every raw reply, including those the
    provider then rejects (the provider parses replies down to text and tool calls; the thinking check
    needs the raw JSON)."""
    def __init__(self, gateway) -> None:
        self._gw = gateway
        self.raws: list[dict] = []

    def __getattr__(self, name):
        return getattr(self._gw, name)

    def send(self, *args, **kwargs):
        result = self._gw.send(*args, **kwargs)
        try:
            raw = json.loads(result.body)
        except (ValueError, TypeError, AttributeError):
            raw = None
        if isinstance(raw, dict) and raw.get("choices"):      # an error body is not a reply
            self.raws.append(raw)
        return result


def _msg(role: str, n: int, data: bytes, **kw) -> Message:
    return Message(role, f"hera:host-check:v1:{n}", data, **kw)


class _Run:
    def __init__(self, provider) -> None:
        self.provider = provider
        self.tap = _Tap(provider.gateway)
        self.raws = self.tap.raws
        self.n = 0

    def ask(self, messages, max_tokens: int, tools=()):
        """(reply, error). The tap keeps the raw reply JSON for the thinking check."""
        try:
            reply = self.provider.complete(messages, max_tokens=max_tokens, purpose="host-check",
                                           tools=tools)
        except ProviderBlocked as e:
            return None, f"the request was blocked: {e.reason}"
        except ProviderError as e:
            return None, "the provider failed" + (f" (HTTP {e.status})" if e.status else f": {e}")
        return reply, ""


def _first_message(raw: dict) -> dict:
    try:
        msg = raw["choices"][0]["message"]
        return msg if isinstance(msg, dict) else {}
    except (KeyError, IndexError, TypeError):
        return {}


def reasoning_findings(raws: list[dict]) -> list[str]:
    """Names of the reasoning markers found in the raw replies (never their content)."""
    found: set[str] = set()
    for raw in raws:
        msg = _first_message(raw)
        for f in REASONING_FIELDS:
            if msg.get(f):
                found.add(f)
        content = msg.get("content")
        if isinstance(content, list):          # list-of-parts form, which the provider also accepts
            texts = []
            for part in content:
                if isinstance(part, str):
                    texts.append(part)
                elif isinstance(part, dict):
                    if part.get("type") in REASONING_PART_TYPES:
                        found.add("reasoning part in content")
                    elif isinstance(part.get("text"), str):
                        texts.append(part["text"])
            content = "".join(texts)
        if isinstance(content, str) and ("<think>" in content.lower() or "</think>" in content.lower()):
            found.add("<think> in content")
    return sorted(found)


def _check_models(host: ModelHost, model_id: str) -> CheckItem:
    try:
        ids = host.fetch_models()
    except HostError as e:
        return CheckItem("models", False, str(e))
    if not ids:
        return CheckItem("models", False, "the endpoint lists no model")
    listed = "listed" if model_id in ids else "not listed under that name (some runtimes list a path or a cache)"
    return CheckItem("models", True, f"{len(ids)} model(s); the configured model id is {listed}")


def _check_chat(run: _Run) -> CheckItem:
    reply, err = run.ask([_msg("user", 1, CHAT_PROMPT)], 32)
    if reply is None:
        return CheckItem("chat", False, err)
    if not reply.text.strip():
        return CheckItem("chat", False, "the reply has no text")
    return CheckItem("chat", True, f"{len(reply.text)} characters, {reply.usage.output_tokens} output tokens")


def _check_tool_call(run: _Run) -> CheckItem:
    p = run.provider
    tools = p.render_tools([ADD_TOOL])
    user = _msg("user", 2, TOOL_PROMPT)
    reply, err = run.ask([user], 128, tools=tools)
    if reply is None:
        return CheckItem("tool_call", False, err)
    try:
        calls = p.normalise_tool_calls(reply)
    except Exception:
        return CheckItem("tool_call", False, "the tool calls in the reply could not be read")
    if not calls:
        return CheckItem("tool_call", False, "the model answered in text and made no tool call "
                         "(the runtime may need a tool-call parser or a tool-capable template)")
    call = calls[0]
    if call.name == INVALID_TOOL:
        return CheckItem("tool_call", False, "the tool call was malformed (bad name or arguments that are not JSON)")
    if call.name != "add" or not {"a", "b"} <= set(call.arguments):
        return CheckItem("tool_call", False, f"the call does not match the tool: name {call.name!r}, "
                         f"arguments {sorted(call.arguments)}")
    asked = _msg("assistant", 3, b"", tool_calls=calls)
    result = _msg("tool", 4, b"5", tool_call_id=call.id)
    reply2, err = run.ask([user, asked, result], 128, tools=tools)
    if reply2 is None:
        return CheckItem("tool_call", False, "the call was well formed but sending its result back failed: " + err)
    if not reply2.text.strip() and not reply2.tool_calls:
        return CheckItem("tool_call", False, "after the tool result the model returned nothing")
    return CheckItem("tool_call", True, "a well-formed call, and its result was accepted and answered")


def _check_max_tokens(run: _Run) -> CheckItem:
    reply, err = run.ask([_msg("user", 5, COUNT_PROMPT)], MAX_TOKENS_PROBE)
    if reply is None:
        return CheckItem("max_tokens", False, err)
    finish = ""
    if run.raws:
        try:
            finish = str(run.raws[-1]["choices"][0].get("finish_reason") or "")
        except (KeyError, IndexError, TypeError, AttributeError):
            pass
    if reply.usage_reported:
        n = reply.usage.output_tokens
        ok = n <= MAX_TOKENS_PROBE
        return CheckItem("max_tokens", ok, f"{n} output tokens for max_tokens {MAX_TOKENS_PROBE}"
                         + ("" if ok else " (the limit was ignored)"))
    ok = finish == "length"
    return CheckItem("max_tokens", ok, f"no usage reported; finish_reason {finish or 'missing'}")


def _check_thinking(run: _Run) -> CheckItem:
    reply, err = run.ask([_msg("user", 6, ARITH_PROMPT)], 64)
    found = reasoning_findings(run.raws)
    if found:
        return CheckItem("thinking_off", False, f"reasoning found in the replies ({', '.join(found)}): "
                         f"thinking is ON; HERA requires it off")
    if reply is None:                          # the reply this item asked for was not usable
        return CheckItem("thinking_off", False, err)
    return CheckItem("thinking_off", True, f"no reasoning in {len(run.raws)} reply(ies)")


def run_checks(host: ModelHost, provider) -> list[CheckItem]:
    """Run the five checks. Starts the host if needed (HostError if it cannot start: the caller reports
    that, it is not a conformance result). The provider must be the local provider attached to `host`."""
    with host.lease():                         # load it; leaving the block does not evict
        pass
    run = _Run(provider)
    original = provider.gateway
    provider.gateway = run.tap
    try:
        items = [_check_models(host, provider.model_id), _check_chat(run), _check_tool_call(run),
                 _check_max_tokens(run), _check_thinking(run)]
    finally:
        provider.gateway = original
    return items


def format_text(items: list[CheckItem], *, runtime: str, url: str) -> str:
    lines = [f"runtime: {runtime}", f"endpoint: {url}"]
    lines += [f"{'PASS' if i.ok else 'FAIL'}  {i.name:<13} {i.detail}" for i in items]
    lines.append(f"result: {sum(i.ok for i in items)} of {len(items)} passed")
    return "\n".join(lines)


def to_json(items: list[CheckItem], *, runtime: str, url: str) -> str:
    return json.dumps({"runtime": runtime, "endpoint": url, "passed": all(i.ok for i in items),
                       "checks": [i.to_dict() for i in items]}, indent=2, sort_keys=True)
