"""Dialects: how one family of servers speaks, as data.

An adapter (``OpenAICompatProvider``, ``AnthropicProvider``) knows the *shape* of a wire format. A
``Dialect`` records the small differences between servers that share a shape: the name of the output
limit parameter, which options a server rejects, where reasoning text appears, how finish reasons
are spelled, how usage is reported, which HTTP statuses mean what.

Rules for this file:
- Nothing here touches the network or imports another HERA module (config imports it lazily).
- Every dialect was written from the vendor's documentation on the date in ``checked`` (see
  docs/PROVIDERS.md); a field the documentation did not confirm is named in ``unverified``.
  Only mlx_lm has been exercised against the real service (see ``exercised``); every other dialect has not.
- Where a field is unverified the dialect is tolerant (accepts every spelling seen in the wild) and
  the request side stays as it was before dialects existed.
- The default dialect of each adapter kind produces byte-identical requests to the code before
  dialects existed (tests/test_dialects.py compares them).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit

# HERA's own end reasons. Everything a server says is mapped onto one of these.
END_REASONS = ("stop", "length", "tool_calls", "content_filter", "refusal", "error", "unknown")

# Error kinds (``ProviderError.kind``); a short fixed vocabulary, never provider text.
ERROR_KINDS = ("rate_limit", "overloaded", "auth", "billing", "context_length", "invalid_request",
               "timeout", "server", "http_error", "not_json", "empty_body", "html_body",
               "error_body", "no_reply", "malformed", "refusal", "content_filter", "provider_error",
               "truncated")

# Spellings of finish/stop reasons seen in vendor documentation, lower-cased. A dialect may add to it.
COMMON_FINISH = {
    "stop": "stop", "eos": "stop", "end_turn": "stop", "stop_sequence": "stop", "end": "stop",
    "length": "length", "max_tokens": "length", "model_length": "length",
    "model_context_window_exceeded": "length",
    "tool_calls": "tool_calls", "tool_use": "tool_calls", "function_call": "tool_calls",
    "tool": "tool_calls",
    "content_filter": "content_filter", "safety": "content_filter", "recitation": "content_filter",
    "blocklist": "content_filter", "prohibited_content": "content_filter", "spii": "content_filter",
    "refusal": "refusal",
    "error": "error", "insufficient_system_resource": "error", "aborted": "error",
}


@dataclass(frozen=True)
class Dialect:
    name: str
    family: str                       # "openai_chat" or "anthropic_messages": which adapter shape
    summary: str = ""
    source_url: str = ""              # official documentation the record was written from
    checked: str = ""                 # date the documentation was read (ISO), "" if never
    unverified: tuple = ()            # fields the documentation did not confirm
    quirks: tuple = ()                # short plain-language notes
    exercised: str = ""               # the one real run against the service, if any ("" = never)

    # ---- request side -------------------------------------------------------------------------
    token_param: str = "max_tokens"             # name of the output limit parameter
    completion_param_models: str = ""           # regex: model ids that need max_completion_tokens
    system_role: str = "system"                 # role name sent for HERA's system messages
    tool_choice_values: tuple = ("auto", "none", "required", "named")   # () = the server rejects it
    parallel_tool_calls_param: str = ""         # body key that switches parallel calls ("" = none)
    drop_options: tuple = ()                    # options the server rejects (dropped, never sent)
    default_body: dict = field(default_factory=dict)   # fields always added (named dialects only)
    thinking_off: dict = field(default_factory=dict)   # documented way to turn thinking off (info)
    thinking_exclude: dict = field(default_factory=dict)  # documented way to leave it out (info)
    required_headers: dict = field(default_factory=dict)  # non-secret headers the server needs

    # ---- reply side ---------------------------------------------------------------------------
    arguments_form: str = "json_string"         # as documented: json_string | object | either
    tool_call_ids: str = "present"              # present | may_be_missing
    reasoning_fields: tuple = ()                # message keys that carry reasoning text
    think_tags: tuple = ()                      # tag names stripped from the start of content
    finish_map: dict = field(default_factory=dict)      # vendor value (lower case) -> end reason
    input_field: str = "prompt_tokens"
    output_field: str = "completion_tokens"
    cached_fields: tuple = ("prompt_tokens_details.cached_tokens",)   # first present one is used
    cache_write_field: str = ""
    reasoning_fields_usage: tuple = ("completion_tokens_details.reasoning_tokens",)
    reasoning_in_completion: str = "unverified"  # "yes" | "no" | "unverified" (billing: see normalise)
    rate_limit_statuses: tuple = (429,)
    overload_statuses: tuple = (503,)
    auth_statuses: tuple = (401, 403)
    billing_statuses: tuple = (402,)
    context_statuses: tuple = (400, 413, 422)
    error_shape: str = "{error:{message,type,param,code}}"

    def token_param_for(self, model_id: str) -> str:
        if self.completion_param_models and re.match(self.completion_param_models, model_id or ""):
            return "max_completion_tokens"
        return self.token_param

    def end_reason(self, raw) -> str:
        if not isinstance(raw, str) or not raw:
            return ""
        key = raw.strip().lower()
        return self.finish_map.get(key) or COMMON_FINISH.get(key, "unknown")


_BEARER = ("Authorization: Bearer <key>",)
_CHECKED = "2026-11-18"


def _d(**kw) -> Dialect:
    return Dialect(checked=kw.pop("checked", _CHECKED), **kw)


OPENAI_GENERIC = _d(
    name="openai_generic", family="openai_chat",
    summary="Default for kind openai_compat: exactly the behaviour before dialects existed. Sends "
            "max_tokens, accepts every reply spelling listed here.",
    source_url="(none: this is HERA's historical behaviour, not a vendor)", checked="",
    unverified=("everything: not tied to a vendor",),
    think_tags=("think", "thinking", "thought"),
    reasoning_fields=("reasoning_content", "reasoning", "reasoning_details"),
    quirks=("A real OpenAI reasoning model rejects max_tokens; name dialect = \"openai\" for that.",))

OPENAI = _d(
    name="openai", family="openai_chat",
    summary="OpenAI chat completions.",
    source_url="https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create "
               "and https://developers.openai.com/api/docs/guides/error-codes",
    unverified=("tool_choice values beyond none/auto", "finish_reason full list",
                "error body shape and context_length_exceeded code", "required headers (Bearer assumed)",
                "whether completion_tokens includes reasoning_tokens",
                "whether the system role is rejected by newer models (developer replaces it)",
                "message.refusal semantics", "content as a list of parts in replies"),
    token_param="max_completion_tokens", parallel_tool_calls_param="parallel_tool_calls",
    tool_choice_values=("auto", "none", "required", "named"),
    reasoning_fields=("reasoning_content", "reasoning"),
    rate_limit_statuses=(429,), overload_statuses=(503,), auth_statuses=(401, 403),
    quirks=("max_tokens is deprecated and not compatible with o-series models: max_completion_tokens "
            "is sent.",
            "developer messages replace system messages for o1 and newer; system is still sent "
            "because rejection was not confirmed.",
            "429 can mean a rate limit or an exhausted quota (error.type insufficient_quota); "
            "retrying a quota error does not help.",
            "message.refusal carries a refusal; HERA treats it as a typed refusal error."))

ANTHROPIC = _d(
    name="anthropic", family="anthropic_messages",
    summary="Anthropic Messages API.",
    source_url="https://platform.claude.com/docs/en/api/messages, .../api/errors, .../api/versioning",
    unverified=("max_tokens is required (not in the page excerpt)", "x-api-key and content-type "
                "header names (not on the pages read)", "tool_use input is always an object",
                "whether anthropic-version 2023-06-01 is still accepted (listed as a prior version)"),
    token_param="max_tokens", system_role="system", parallel_tool_calls_param="disable_parallel_tool_use",
    tool_choice_values=("auto", "any", "tool", "none"),
    required_headers={"anthropic-version": "2023-06-01"},
    reasoning_fields=("thinking", "redacted_thinking"),
    input_field="input_tokens", output_field="output_tokens", cached_fields=("cache_read_input_tokens",),
    cache_write_field="cache_creation_input_tokens", reasoning_fields_usage=(),
    reasoning_in_completion="yes",
    finish_map={"end_turn": "stop", "max_tokens": "length", "stop_sequence": "stop",
                "tool_use": "tool_calls", "pause_turn": "unknown", "refusal": "refusal",
                "model_context_window_exceeded": "length"},
    rate_limit_statuses=(429,), overload_statuses=(529,), auth_statuses=(401, 403), billing_statuses=(402,),
    context_statuses=(400, 413), error_shape="{type:error,error:{type,message},request_id}",
    quirks=("anthropic-version 2026-10-21 (newest listed) removes temperature, top_p and top_k: a "
            "request that sends any returns 400. HERA sends none by default; keep the pinned 2023-06-01 "
            "until the newer version is tested.",
            "Thinking tokens are part of output_tokens and count toward max_tokens.",
            "Thinking blocks are dropped by HERA; with extended thinking on and tools in use the API "
            "expects them back, so HERA does not turn thinking on.",
            "529 means overloaded; 413 is request_too_large; 429 can be a spend cap (no retry-after).",
            "stop_reason model_context_window_exceeded and max_tokens are both 'length'."))

GROK = _d(
    name="grok", family="openai_chat",
    summary="xAI Grok chat completions (documented as the legacy API next to Responses).",
    source_url="https://docs.x.ai/docs/guides/reasoning, .../guides/function-calling, .../api-reference",
    unverified=("max_tokens versus max_completion_tokens (page does not say)",
                "reasoning_content on non-streamed chat completions", "finish_reason values",
                "error body shape and statuses", "tool call ids on chat completions",
                "whether reasoning_tokens are inside completion_tokens"),
    token_param="max_completion_tokens", parallel_tool_calls_param="parallel_tool_calls",
    drop_options=("stop",), reasoning_fields=("reasoning_content",),
    quirks=("Reasoning cannot be disabled; stop, presence_penalty and frequency_penalty return an "
            "error on reasoning models (stop is dropped).",
            "Reasoning tokens are billed as output; HERA adds them when the total does not already "
            "include them.",
            "parallel_tool_calls is the parameter (not parallel_function_calling); true by default."))

OPENROUTER = _d(
    name="openrouter", family="openai_chat",
    summary="OpenRouter (an aggregator: the real model and its quirks sit behind it).",
    source_url="https://openrouter.ai/docs/api-reference/overview, .../api-reference/errors, "
               ".../guides/best-practices/reasoning-tokens",
    unverified=("parallel_tool_calls support", "max_tokens versus max_completion_tokens",
                "exact top-level error envelope", "context length error wording"),
    reasoning_fields=("reasoning", "reasoning_details", "reasoning_content"),
    thinking_exclude={"reasoning": {"exclude": True}},
    thinking_off={"reasoning": {"effort": "none"}},
    reasoning_in_completion="yes",
    finish_map={"error": "error"},
    required_headers={}, rate_limit_statuses=(429,), overload_statuses=(502, 503),
    billing_statuses=(402,), context_statuses=(400, 413),
    error_shape="{error:{code,message,metadata}}",
    quirks=("A 200 reply can carry a top-level error object and no choices: HERA treats it as an "
            "error, not a reply.",
            "finish_reason is normalised to tool_calls, stop, length, content_filter or error; "
            "native_finish_reason holds the provider's own.",
            "A reasoning model that spends its whole max_tokens returns 200 with finish_reason "
            "length and EMPTY content.",
            "reasoning tokens count in completion_tokens and are billed even when excluded from the "
            "reply.",
            "Optional headers HTTP-Referer and X-Title identify the app; not required."))

GEMINI = _d(
    name="gemini", family="openai_chat",
    summary="Google Gemini API, OpenAI-compatible endpoint (documented as beta).",
    source_url="https://ai.google.dev/gemini-api/docs/openai, .../docs/troubleshooting",
    unverified=("max_tokens versus max_completion_tokens", "parallel tool calls", "tool_choice values "
                "beyond auto", "tool call ids present", "finish_reason values", "usage field names "
                "and thought-token accounting", "error body shape on the compatible endpoint",
                "thought tags in content", "developer role"),
    tool_call_ids="may_be_missing", tool_choice_values=("auto",),
    think_tags=("thought", "think", "thinking"),
    reasoning_fields=("reasoning_content", "reasoning", "thoughts"),
    thinking_off={"reasoning_effort": "none"},
    overload_statuses=(503,), auth_statuses=(401, 403), context_statuses=(400,),
    error_shape="unverified (native shape is {error:{code,message,status}})",
    quirks=("The page calls support beta and its own examples contradict each other.",
            "reasoning_effort none works only on 2.5 models; reasoning cannot be turned off on 2.5 Pro "
            "or the 3 family; reasoning_effort and thinking_config cannot be combined.",
            "Gemini 3.x and some 2.5 models think by default: tokens are spent even when no thought "
            "text comes back.",
            "Tolerant: ids may be missing, thoughts may appear in tags, completion_tokens may exclude "
            "thought tokens (HERA adds them when the total says so)."))

DEEPSEEK = _d(
    name="deepseek", family="openai_chat",
    summary="DeepSeek API (chat completions on api.deepseek.com).",
    source_url="https://api-docs.deepseek.com/api/create-chat-completion, .../guides/thinking_mode, "
               ".../quick_start/error_codes",
    unverified=("parallel tool calls (no parameter listed)", "error response body shape",
                "whether errors can arrive with status 200", "system-role restrictions in thinking mode"),
    reasoning_fields=("reasoning_content",),
    default_body={"thinking": {"type": "disabled"}},
    thinking_off={"thinking": {"type": "disabled"}},
    tool_choice_values=("auto", "none", "required", "named"),
    cached_fields=("prompt_tokens_details.cached_tokens", "prompt_cache_hit_tokens"),
    reasoning_in_completion="unverified",
    finish_map={"insufficient_system_resource": "error", "aborted": "error"},
    rate_limit_statuses=(429,), overload_statuses=(503,), billing_statuses=(402,),
    auth_statuses=(401,), context_statuses=(400, 422),
    quirks=("Thinking is ON by default and, with tools, every earlier reasoning_content must be sent "
            "back or the API returns 400. HERA never sends reasoning back, so this dialect sends "
            "thinking = disabled.",
            "In thinking mode tool_choice required and named functions are rejected.",
            "Tool arguments may be invalid JSON or outside the schema (the docs say so): HERA turns "
            "bad arguments into an invalid call, never executes them.",
            "prompt_tokens is the sum of prompt_cache_hit_tokens and prompt_cache_miss_tokens.",
            "finish_reason insufficient_system_resource and aborted are server-side failures.",
            "402 means no balance; 422 means invalid parameters."))

MISTRAL = _d(
    name="mistral", family="openai_chat",
    summary="Mistral La Plateforme chat completions.",
    source_url="https://docs.mistral.ai/api/endpoint/chat, .../capabilities/reasoning/, "
               ".../capabilities/function_calling/",
    unverified=("finish_reason values", "usage field names", "error body shape",
                "tool call id length/charset rules (one 9-character example only)",
                "whether the tool message must carry a name", "whether HTTP errors use the OpenAI shape"),
    parallel_tool_calls_param="parallel_tool_calls", tool_choice_values=("auto", "none", "any", "required", "named"),
    reasoning_fields=("thinking",),
    thinking_off={"reasoning_effort": "none"},
    finish_map={"model_length": "length"},
    quirks=("With reasoning on, message.content is a LIST of chunks (type thinking and type text), "
            "not a string; HERA keeps only text chunks.",
            "reasoning_effort none gives a plain string on Small and Medium; some models have no "
            "plain-string mode.",
            "Tool call ids in the docs are 9 alphanumeric characters; an id HERA renames "
            "(call_0) may not satisfy that rule: unverified.",
            "tool_choice accepts any and required to force a call."))

GROQ = _d(
    name="groq", family="openai_chat",
    summary="Groq cloud, OpenAI-compatible.",
    source_url="https://console.groq.com/docs/openai, .../docs/reasoning, .../docs/errors, "
               ".../docs/api-reference",
    unverified=("finish_reason values", "tool_use_failed and failed_generation error bodies",
                "error body beyond {error:{message,type}}", "cached and reasoning usage detail "
                "(absent from the documented chat usage object)"),
    token_param="max_completion_tokens", parallel_tool_calls_param="parallel_tool_calls",
    reasoning_fields=("reasoning",), think_tags=("think",),
    thinking_exclude={"include_reasoning": False}, thinking_off={"reasoning_effort": "none"},
    cached_fields=(), reasoning_fields_usage=(),
    rate_limit_statuses=(429, 498), overload_statuses=(502, 503), context_statuses=(400, 413),
    auth_statuses=(401, 403), error_shape="{error:{message,type}}",
    quirks=("logprobs, logit_bias, top_logprobs and messages[].name return 400; n must be 1.",
            "reasoning_format raw puts <think> tags in content (the documented default on most reasoning "
            "models) and returns 400 together with tool calling or JSON mode: parsed or hidden is "
            "needed. include_reasoning cannot be combined with reasoning_format; GPT-OSS models take "
            "include_reasoning only.",
            "max_tokens is deprecated in favour of max_completion_tokens; the default limit is 1024.",
            "HTTP 498 means the flex tier is at capacity (rate-limit-like); 424 a dependent request "
            "failed; 500 is not charged."))

TOGETHER = _d(
    name="together", family="openai_chat",
    summary="Together AI chat completions.",
    source_url="https://docs.together.ai/reference/chat-completions-1",
    unverified=("parallel tool calls", "tool_choice string values beyond auto", "cached token field",
                "HTTP status meanings", "base URL (the page names two hosts)"),
    reasoning_fields=("reasoning", "reasoning_content"), think_tags=("think",),
    thinking_off={"reasoning": {"enabled": False}},
    finish_map={"eos": "stop"}, cached_fields=(), reasoning_fields_usage=(),
    context_statuses=(400, 413), error_shape="{error:{message,type,param,code}}",
    quirks=("finish_reason eos means a normal stop.",
            "context_length_exceeded_behavior is truncate or error (default error).",
            "Messages carry both reasoning and reasoning_content (nullable strings)."))

LLAMACPP = _d(
    name="llamacpp", family="openai_chat",
    summary="llama.cpp llama-server on this machine or LAN.",
    source_url="https://raw.githubusercontent.com/ggml-org/llama.cpp/master/tools/server/README.md, "
               ".../docs/function-calling.md",
    unverified=("max_tokens versus n_predict mapping on the chat endpoint", "tool_choice support",
                "finish_reason values (the docs example shows \"tool\")", "error body shape",
                "tool call ids (the docs example has none)"),
    tool_call_ids="may_be_missing", tool_choice_values=(), parallel_tool_calls_param="parallel_tool_calls",
    reasoning_fields=("reasoning_content",), think_tags=("think", "thinking"),
    thinking_off={"chat_template_kwargs": {"enable_thinking": False}},
    thinking_exclude={"reasoning_format": "deepseek"},
    arguments_form="either", reasoning_in_completion="unverified",
    quirks=("Tool calling needs the server started with --jinja and a tool-aware chat template; "
            "otherwise tools are ignored or answered in plain text.",
            "reasoning_format none leaves thoughts in content, deepseek moves them to "
            "reasoning_content, deepseek-legacy keeps <think> tags AND fills reasoning_content.",
            "parallel_tool_calls works only on some templates and is off by default.",
            "Tool call ids may be missing: HERA numbers them."))

OLLAMA = _d(
    name="ollama", family="openai_chat",
    summary="Ollama, OpenAI-compatible endpoint on port 11434 (/v1).",
    source_url="https://docs.ollama.com/api/openai-compatibility, https://docs.ollama.com/capabilities/tool-calling",
    unverified=("response object shape on /v1/chat/completions", "tool call ids and argument type on "
                "the compatible endpoint (the native API returns objects and no ids)",
                "usage field names", "finish_reason values", "error body shape"),
    tool_call_ids="may_be_missing", tool_choice_values=(), arguments_form="either",
    reasoning_fields=("reasoning", "thinking", "reasoning_content"), think_tags=("think",),
    thinking_off={"reasoning_effort": "none"},
    quirks=("tool_choice, n, logit_bias and user are not supported: HERA drops tool_choice.",
            "The native API returns tool arguments as an OBJECT (not a JSON string) and no call ids; "
            "HERA accepts both.",
            "reasoning_effort none cannot switch thinking off on gpt-oss style models."))

VLLM = _d(
    name="vllm", family="openai_chat",
    summary="vLLM OpenAI-compatible server.",
    source_url="https://docs.vllm.ai/en/latest/serving/openai_compatible_server.html, "
               ".../features/reasoning_outputs.html",
    unverified=("tool calling flags and tool_choice support (the tool page body could not be read)",
                "max_tokens versus max_completion_tokens", "parallel_tool_calls",
                "chat_template_kwargs enable_thinking", "finish_reason and usage detail",
                "error body shape", "API key header name"),
    reasoning_fields=("reasoning_content", "reasoning"), think_tags=("think",),
    thinking_off={"chat_template_kwargs": {"enable_thinking": False}},
    tool_choice_values=("auto", "none", "required", "named"), tool_call_ids="may_be_missing",
    quirks=("The page read was old: it listed tools and tool_choice as unsupported and said reasoning "
            "output does not combine with tool calling. Treat tool calling as untested.",
            "Reasoning text appears in reasoning_content only when the server runs a reasoning parser; "
            "otherwise <think> tags stay in content (HERA strips them).",
            "Extra sampling and guided-decoding fields are vLLM extensions, not sent."))

MLX_LM = _d(
    name="mlx_lm", family="openai_chat",
    summary="mlx_lm.server on a Mac.",
    exercised="2026-11-24: providers check --full 5/5 and the toy pilot, Qwen3.5-9B-OptiQ-4bit on a 16 GB M1 Pro",
    source_url="https://raw.githubusercontent.com/ml-explore/mlx-lm/main/mlx_lm/SERVER.md",
    unverified=("tools and tool_choice (not listed in the page)", "tool call format", "thinking handling",
                "error body shape", "authentication (page says none)", "chat_template_kwargs"),
    tool_call_ids="may_be_missing", think_tags=("think",), cached_fields=(), reasoning_fields_usage=(),
    finish_map={"stop": "stop", "length": "length"},
    quirks=("max_tokens defaults to 512 when absent (HERA always sends it).",
            "finish_reason is stop or length only.",
            "The documented request fields do not include tools: a model may answer in plain text "
            "(HERA then nudges), or ignore the field."))

BUILTIN: dict = {d.name: d for d in (
    OPENAI_GENERIC, OPENAI, ANTHROPIC, GROK, OPENROUTER, GEMINI, DEEPSEEK, MISTRAL, GROQ, TOGETHER,
    LLAMACPP, OLLAMA, VLLM, MLX_LM)}

# The dialect an adapter kind uses when hera.toml names none: today's behaviour, byte for byte.
DEFAULT_FOR_KIND = {"openai_compat": "openai_generic", "anthropic": "anthropic", "grok": "grok"}

_HOST_SUGGESTIONS = (("api.openai.com", "openai"), ("api.anthropic.com", "anthropic"),
                     ("api.x.ai", "grok"), ("openrouter.ai", "openrouter"),
                     ("generativelanguage.googleapis.com", "gemini"), ("api.deepseek.com", "deepseek"),
                     ("api.mistral.ai", "mistral"), ("api.groq.com", "groq"),
                     ("api.together.ai", "together"), ("api.together.xyz", "together"),
                     ("ollama.com", "ollama"))


def get_dialect(name: str) -> Dialect:
    try:
        return BUILTIN[name]
    except KeyError:
        raise ValueError(f"unknown dialect {name!r}; known: {', '.join(sorted(BUILTIN))}") from None


def default_dialect(kind: str) -> Dialect:
    return BUILTIN[DEFAULT_FOR_KIND[kind]]


def suggest_dialect(url: str) -> str:
    """A dialect NAME suggested by the URL host, or "". Used only to print a hint; it never selects."""
    try:
        parts = urlsplit(url)
        host, port = (parts.hostname or "").lower(), parts.port
    except ValueError:
        return ""
    for suffix, name in _HOST_SUGGESTIONS:
        if host == suffix or host.endswith("." + suffix):
            return name
    if port == 11434:
        return "ollama"
    return ""


# ---- error bodies: classification and shape (pure; no content ever leaves these functions) -----------
_CONTEXT_RE = re.compile(r"context[_ ]length|context window|maximum context|too many tokens|"
                         r"prompt is too long|exceeds? the (?:model|context)|request_too_large|"
                         r"input is too long|reduce the length", re.I)
_SAFE_KEY = re.compile(r"[A-Za-z0-9_.\-]{1,40}")
_SHAPE_CAP = 600


def _err_fields(body: bytes) -> tuple[str, str]:
    """(type-and-code text, message text) of an error body, lower case; ('', '') if unreadable."""
    import json
    try:
        obj = json.loads(body)
    except Exception:
        return "", ""
    if isinstance(obj, list) and obj:
        obj = obj[0]
    if not isinstance(obj, dict):
        return "", ""
    err = obj.get("error", obj)
    if not isinstance(err, dict):
        return (str(err)[:100].lower() if isinstance(err, str) else ""), ""
    ids = " ".join(str(err.get(k, "")) for k in ("type", "code", "status") if err.get(k) is not None)
    msg = err.get("message")
    return ids.lower(), (msg.lower()[:400] if isinstance(msg, str) else "")


def classify_http(dialect: Dialect, status, body: bytes = b"") -> str:
    """The kind of an error answer, from the status and the error body's type/code/message. Order
    matters: a quota error is not a rate limit (retrying it never helps), a context error is not a
    generic 400."""
    ids, msg = _err_fields(body)
    if not isinstance(status, int):
        return "http_error"
    if status in dialect.context_statuses and (_CONTEXT_RE.search(ids) or _CONTEXT_RE.search(msg)):
        return "context_length"
    if status == 413:
        return "context_length"
    if status in dialect.billing_statuses or "insufficient_quota" in ids or "billing" in ids \
            or "credit_balance" in ids or "spend_limit" in ids:
        return "billing"
    if status in dialect.rate_limit_statuses or "rate_limit" in ids or "resource_exhausted" in ids:
        return "rate_limit"
    if status in dialect.overload_statuses or status == 529 or "overloaded" in ids or "unavailable" in ids:
        return "overloaded"
    if status in (408, 504) or "timeout" in ids:
        return "timeout"
    if status in dialect.auth_statuses or "authentication" in ids or "permission" in ids:
        return "auth"
    if 400 <= status < 500:
        return "invalid_request"
    if status >= 500:
        return "server"
    return "http_error"


def _shape(obj, depth: int) -> str:
    if depth <= 0:
        return "..."
    if isinstance(obj, dict):
        items = []
        for k, v in list(obj.items())[:24]:
            key = k if isinstance(k, str) and _SAFE_KEY.fullmatch(k) else "<key>"
            items.append(f"{key}:{_shape(v, depth - 1)}")
        return "{" + ",".join(items) + ("," + "..." if len(obj) > 24 else "") + "}"
    if isinstance(obj, list):
        return "[" + (_shape(obj[0], depth - 1) + f" x{len(obj)}" if obj else "empty") + "]"
    if isinstance(obj, bool):
        return "bool"
    if isinstance(obj, (int, float)):
        return "num"
    if obj is None:
        return "null"
    return "str"


def shape_of(body: bytes) -> str:
    """The structure of a reply body: keys and value TYPES only, never a value. For a body that is
    not JSON only its size and a coarse class are given. Safe to print and to paste to a developer."""
    import json
    if not body or not body.strip():
        return "empty body"
    try:
        obj = json.loads(body)
    except Exception:
        head = body.lstrip()[:200].lower()
        cls = "HTML page" if head.startswith((b"<!doctype html", b"<html", b"<head", b"<body")) else "not JSON"
        return f"{cls}, {len(body)} bytes"
    return _shape(obj, 5)[:_SHAPE_CAP]
