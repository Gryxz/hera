"""Anthropic Messages API adapter (stateless).

The Destination URL is the full endpoint URL (e.g. https://.../v1/messages). The required
headers (`x-api-key`, `anthropic-version`, `content-type`) live in the Destination's headers,
loaded from local config; this module never sees a key.

Tested against a mock server only; it has not been exercised against the real service.
"""
from __future__ import annotations
import json
from typing import Sequence
from ..types import ModelReply, ToolCall, Usage
from . import normalise
from .base import BaseProvider, Message, args_text

_ALLOWED = ("temperature", "top_p", "stop_sequences", "tool_choice", "thinking", "parallel_tool_calls")


class AnthropicProvider(BaseProvider):
    DEFAULT_KIND = "anthropic"
    FAMILY = "anthropic_messages"

    def _build(self, messages: Sequence[Message], max_tokens: int, tools: Sequence,
               options: dict) -> bytes:
        system = [m.data.decode("utf-8") for m in messages if m.role == "system"]
        body: dict = {"model": self.model_id, "max_tokens": max_tokens,
                      "messages": self._wire_messages([m for m in messages if m.role != "system"])}
        if system:
            body["system"] = "\n\n".join(system)
        if tools:
            body["tools"] = list(tools)
        opts = {k: v for k, v in options.items() if k in _ALLOWED and v is not None}
        parallel = opts.pop("parallel_tool_calls", None)
        if parallel is False and tools:          # one tool call at most: a flag inside tool_choice
            choice = dict(opts.get("tool_choice") or {"type": "auto"})
            if choice.get("type") != "none":
                choice["disable_parallel_tool_use"] = True
            opts["tool_choice"] = choice
        body.update(opts)
        return json.dumps(body, ensure_ascii=False).encode("utf-8")

    @staticmethod
    def _wire_messages(messages: Sequence[Message]) -> list[dict]:
        out: list[dict] = []
        for m in messages:
            text = m.data.decode("utf-8")
            if m.role == "tool":
                block = {"type": "tool_result", "tool_use_id": m.tool_call_id, "content": text}
                last = out[-1] if out else None
                if last and last["role"] == "user" and isinstance(last["content"], list) \
                        and last["content"] and last["content"][-1].get("type") == "tool_result":
                    last["content"].append(block)       # results of one assistant turn share a message
                else:
                    out.append({"role": "user", "content": [block]})
            elif m.role == "assistant" and m.tool_calls:
                blocks = ([{"type": "text", "text": text}] if text else [])
                blocks += [{"type": "tool_use", "id": c.id, "name": c.name, "input": c.arguments}
                           for c in m.tool_calls]
                out.append({"role": "assistant", "content": blocks})
            else:
                out.append({"role": m.role, "content": text})
        return out

    def render_tools(self, specs: Sequence[dict]) -> list[dict]:
        return [{"name": t["name"], "description": t.get("description", ""),
                 "input_schema": t["parameters"]} for t in specs]

    def normalise_tool_calls(self, reply: ModelReply) -> tuple[ToolCall, ...]:
        return normalise.normalise_calls(self.dialect, reply)

    def _args_in_body(self, call: ToolCall, body_text: str) -> bool:
        # the arguments travel as a nested JSON object, so they appear unescaped
        return any(json.dumps(call.arguments, ensure_ascii=a) in body_text for a in (False, True))

    def _parse(self, body: bytes) -> ModelReply:
        return normalise.parse_anthropic(self.dialect, body)
