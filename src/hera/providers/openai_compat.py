"""OpenAI-compatible chat-completions adapter (llama-server, a friend's endpoint, a pooled model,
or a vendor). Stateless: the full conversation is sent every call.

The Destination URL is the full endpoint URL (e.g. http://host:port/v1/chat/completions); any key
lives in the Destination's headers, never here.
"""
from __future__ import annotations
import json
from typing import Sequence
from ..modelhost import HostError
from ..types import ModelReply, ToolCall, Usage
from . import normalise
from .base import BaseProvider, Message, ProviderError, args_text

_ALLOWED = ("temperature", "top_p", "stop", "tool_choice", "chat_template_kwargs",
            "reasoning_effort", "max_completion_tokens", "parallel_tool_calls")


def estimate_prompt_tokens(body: bytes) -> int:
    """Prompt size in tokens, estimated as request bytes / 3 (code and JSON run near 3 bytes per
    token; over-counting is the safe side when the question is whether a prompt fits)."""
    return -(-len(body) // 3)


class OpenAICompatProvider(BaseProvider):
    """Chat completions. The ``dialect`` (see dialects.py) says how this server differs; without one
    the request is byte-identical to what this adapter sent before dialects existed."""
    def __init__(self, *args, send_store_false: bool = False, host=None, local_settings=None,
                 **kw) -> None:
        super().__init__(*args, **kw)
        self.send_store_false = send_store_false
        # a supervised local model host (hera.modelhost.ModelHost); only for the "local" tier
        self.host = host
        if host is not None and self.tier != "local":
            raise ValueError("a model host can only be attached to a provider of tier 'local'")
        # [local_model] settings (hera.modelhost.HostSettings) for a local provider with no host:
        # the context limit and the thinking default still apply; only for the "local" tier
        self.local_settings = local_settings
        if local_settings is not None and self.tier != "local":
            raise ValueError("local model settings can only be attached to a provider of tier 'local'")

    def complete(self, messages: Sequence[Message], *, max_tokens: int, task_id: str | None = None,
                 purpose: str = "implement", tools: Sequence = (), **options) -> ModelReply:
        """Without a host this is the shared flow. With one: take the lease (one local generation at
        a time), refuse a prompt that would not fit the context cap (nothing is sent, nothing is
        recorded; the prompt estimate plus max_tokens is what must fit), turn thinking off unless the caller chose, and report any host failure as
        ProviderError so the orchestrator's normal provider-error handling applies. Without a host
        but with ``local_settings``, the thinking default and the context limit still apply."""
        settings = self.host.settings if self.host is not None else self.local_settings
        if settings is None:
            return super().complete(messages, max_tokens=max_tokens, task_id=task_id, purpose=purpose,
                                    tools=tools, **options)
        if options.get("chat_template_kwargs") is None:
            options["chat_template_kwargs"] = {"enable_thinking": settings.enable_thinking}
        messages = list(messages)
        self._validate(messages)
        # the context holds the prompt AND the reply, so both count against the cap
        estimate = estimate_prompt_tokens(self._build(messages, max_tokens, tools, options)) + max_tokens
        if estimate > settings.max_context_tokens:                # cannot fit at any memory level
            raise ProviderError("the prompt plus max_tokens is larger than the local model's context limit",
                                kind="context_length")
        if self.host is None:
            return super().complete(messages, max_tokens=max_tokens, task_id=task_id, purpose=purpose,
                                    tools=tools, **options)
        try:
            with self.host.lease() as lease:
                if estimate > lease.context_cap:
                    raise ProviderError("the prompt plus max_tokens does not fit the local model's context cap "
                                        f"({lease.context_cap} tokens)", kind="context_length")
                return super().complete(messages, max_tokens=max_tokens, task_id=task_id,
                                        purpose=purpose, tools=tools, **options)
        except HostError as e:
            raise ProviderError(f"the local model host is not available: {e}") from None

    def _build(self, messages: Sequence[Message], max_tokens: int, tools: Sequence,
               options: dict) -> bytes:
        d = self.dialect
        opts = {k: v for k, v in options.items() if k in _ALLOWED and v is not None}
        for k in d.drop_options:
            opts.pop(k, None)
        if not d.tool_choice_values:
            opts.pop("tool_choice", None)
        parallel = opts.pop("parallel_tool_calls", None)
        if parallel is not None and d.parallel_tool_calls_param:
            opts[d.parallel_tool_calls_param] = parallel
        wire = [self._wire_message(m) for m in messages]
        if d.system_role != "system":
            for w in wire:
                if w["role"] == "system":
                    w["role"] = d.system_role
        body: dict = {"model": self.model_id, "messages": wire}
        if "max_completion_tokens" in opts:
            body["max_completion_tokens"] = opts.pop("max_completion_tokens")
        else:
            body[d.token_param_for(self.model_id)] = max_tokens
        body["stream"] = False
        if tools:
            body["tools"] = list(tools)
        if self.send_store_false:
            body["store"] = False
        body.update(json.loads(json.dumps(d.default_body)))
        body.update(opts)
        return json.dumps(body, ensure_ascii=False).encode("utf-8")

    @staticmethod
    def _wire_message(m: Message) -> dict:
        text = m.data.decode("utf-8")
        if m.role == "tool":
            return {"role": "tool", "tool_call_id": m.tool_call_id, "content": text}
        if m.role == "assistant" and m.tool_calls:
            return {"role": "assistant", "content": text,
                    "tool_calls": [{"id": c.id, "type": "function",
                                    "function": {"name": c.name, "arguments": args_text(c)}}
                                   for c in m.tool_calls]}
        return {"role": m.role, "content": text}

    def render_tools(self, specs: Sequence[dict]) -> list[dict]:
        return [{"type": "function",
                 "function": {"name": t["name"], "description": t.get("description", ""),
                              "parameters": t["parameters"]}} for t in specs]

    def normalise_tool_calls(self, reply: ModelReply) -> tuple[ToolCall, ...]:
        return normalise.normalise_calls(self.dialect, reply)

    def _parse(self, body: bytes) -> ModelReply:
        return normalise.parse_openai(self.dialect, body)
