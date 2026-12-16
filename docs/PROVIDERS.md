# Provider adapters

Two adapters live in `src/hera/providers/`: `OpenAICompatProvider` (chat-completions JSON; covers
llama-server, a friend's endpoint, a pooled model, or a vendor) and `AnthropicProvider` (Messages
API). Both only build and parse JSON bytes. Every request goes through `Gateway.send`, so neither
imports a network library and neither ever sees an API key.

**Neither adapter has been exercised against a real hosted provider yet.** The one real run is local: on
2026-11-24 the `mlx_lm` dialect (mlx_lm.server, Qwen3.5-9B-OptiQ-4bit, 16 GB M1 Pro) passed
`hera providers check --full` 5/5 and the toy pilot. All tests use mock servers on 127.0.0.1. Expect to fix small
differences (headers, field names, error shapes) on the first real hosted call. The [dialect layer](#dialects)
below records the known differences between servers, **built from documentation and from fixtures; apart from
that one `mlx_lm` run, no dialect has been run against the real service.**

## Defining destinations

A `Destination` is `name`, `url`, `headers`, `local`:

- `url` is the full endpoint URL, for example `http://127.0.0.1:8080/v1/chat/completions`. The
  adapters append nothing.
- `headers` hold the key and any required headers (OpenAI-style `Authorization: Bearer ...`;
  Anthropic `x-api-key`, `anthropic-version`, `content-type`). Load them from your local config
  or environment. Never commit them. The headers are not logged: not in the transmission log, the
  ledger, exceptions, or `repr`.
- A provider is constructed with `(name, tier, model_id, gateway, ledger, destination_name=None)`;
  `destination_name` defaults to `name` and must match a key in the gateway's destinations.
- `OpenAICompatProvider(..., send_store_false=True)` adds `"store": false` for vendor endpoints.

Each message is a `Message(role, artefact_id, data)`. For remote destinations the artefact must be
labelled and its content unchanged; HERA's own shipped prompt templates can be labelled with
`label_builtin` (never use it for repository content or model output).

## Loopback rule

A destination with `local=True` is for a model on this machine. Its URL host must be literally
`127.0.0.0/8`, `::1` or `localhost`, otherwise the gateway refuses to start. For such a
destination the gateway skips the label, grant, scanner and gate checks (the data does not leave the
machine) but still enforces the payload size limit, refuses redirects, and writes a log record with
reason `loopback` (artefact ids only, never headers or content). Segments may be unlabelled.
Use a name other than the reserved `local`. A destination with `local=False` gets every check even
if it points at 127.0.0.1; tests use that as a stand-in for a remote provider.

## Stateless use only

Each call sends the whole conversation and nothing is stored provider-side. Streaming is not
supported. Do not use thread, session or conversation-id features of any endpoint.

## Call flow and budget

`complete` builds the body, verifies it contains exactly the inspected segment text, estimates
the cost (input at 3 bytes per token, which over-counts on purpose, plus `max_tokens` of output), asks
the ledger to check caps (a capped call raises `BudgetExceeded` and nothing is sent), sends through
the gateway, then records the real usage. A privacy refusal raises `ProviderBlocked`. An HTTP error,
an unusable reply (see "What happens to a reply that cannot be used"), or a transport failure (connection refused, timeout, reset: the gateway allowed
the send but no response came back) raises `ProviderError`, so the recovery ladder treats it as a
provider failure and never as a privacy block. After a transport failure the request may still have
reached the provider and been billed, so the ledger is charged for it: the gateway sets
`SendResult.may_have_arrived`, which is `False` only when the failure certainly came before any
request was complete (connection refused, name resolution failure, TLS handshake or certificate
failure). urllib wraps in `URLError` only what is raised while connecting and sending, so a TLS error
counts as "not arrived" only when it came wrapped; a bare one (raised while reading the reply) came
after the whole request was sent. Everything else counts as "may have arrived": timeouts (a connect and a read timeout look alike), resets, disconnects, short reads, broken
pipes and any unknown exception. In that case, on a non-`local` tier, the provider records one row
costing the pre-call estimate (the figure the cap check used) with purpose
`<purpose>:transport_error:estimated`, then raises `ProviderError`. The estimate is conservative (an
over-count on purpose: a full `max_tokens` of output is assumed), so later cap checks see the possible
spend. Nothing is recorded when `may_have_arrived` is `False` or on the `local` tier. A body that is not a model reply at all
(empty, not JSON, an HTML page, an error object with status 200) leaves a zero-usage `:unparsed` row. If a reply
carries no usage, `reply.usage_reported` is `False` and zero is recorded, so check that flag.

## Rules enforced in code

- A remote destination must use `https`. Plain `http` is accepted only for loopback addresses.
- The `local` tier is free and exempt from spending caps, so a provider on the `local` tier must point at a destination marked `local` (a loopback address), and the reverse.
- If a paid provider's reply carries no token usage, the call is recorded with a size-based estimate and its purpose is suffixed `:estimated`. It is never recorded as free.

## Grok (xAI)

`GrokProvider` uses xAI's OpenAI-compatible, stateless chat-completions endpoint: URL `https://api.x.ai/v1/chat/completions`, header `Authorization: Bearer <key>`. Differences from the generic adapter: it always sends `max_completion_tokens`, drops `stop`, and counts reasoning tokens as output so reasoning is never billed as free. Like every remote provider it is a remote destination: only public or explicitly approved content may be sent, and xAI's data-retention terms have not been reviewed for this project. Tested against a mock server only.

## A supervised local model host

With `[local_model].command` set (see [MODELHOST.md](MODELHOST.md)), every provider of tier `local`, kind
`openai_compat` and URL exactly `http://127.0.0.1:<[local_model].port>` carries a `ModelHost`
(`provider.host`). Its `complete()` then takes a lease around the call (one local generation at a time),
refuses a prompt whose estimated tokens (request bytes / 3) exceed the lease's context cap before anything is
sent or recorded, sends `chat_template_kwargs: {"enable_thinking": false}` unless the caller passed its own,
and reports `HostUnavailable`, `HostStartError` and `HostBusy` as `ProviderError`. A command with no such
provider is shown by `hera providers list`.

`max_context_tokens` and `enable_thinking` apply to any provider of tier `local`, with or without a command,
once `[local_model]` sets either one (`hera setup` writes both). A prompt plus `max_tokens` over the limit is
refused with nothing sent or recorded, and thinking is sent off unless the caller chooses. A server may
ignore `chat_template_kwargs`; turn thinking off in the server too if replies still show it. With neither
key set, a local provider without a command sends exactly what it sent before.

## Request timeout

`timeout_s` (per provider, in seconds, a number above 0 and at most 600) is the total deadline of one
request. When it is not set, a provider with `local = true` gets 600 s, because a local model can take
minutes for one long reply, and every other provider keeps the gateway's 60 s. A request that runs past
its deadline fails with `transport error: timed out`; for a local provider the agent does not resend it
at once, since the same request would only time out again.

## Dialects

A dialect is a frozen record (`src/hera/providers/dialects.py`) of how one family of servers speaks:
the output-limit parameter (`max_tokens` or `max_completion_tokens`), options the server rejects, the
role used for system text, `tool_choice` values and the switch for parallel calls, where reasoning
text appears, how finish reasons are spelled, which usage fields exist, which HTTP statuses mean rate
limit, overload, auth, billing or a too-long prompt, and the non-secret headers the server needs. The
adapters keep their shape (`OpenAICompatProvider` for chat completions, `AnthropicProvider` for
Messages); the dialect adjusts the request and tells the normaliser how to read the reply.

**Every dialect is built from the vendor's documentation (read on the date in the table) and from
fixtures written by this project. Only `mlx_lm` has been exercised against the real service (once, on
2026-11-24: `providers check --full` 5/5 and the toy pilot); every other dialect has never been exercised.** A field the
documentation pages did not confirm is listed as unverified and the dialect is tolerant there. Where a
page could not be fetched or did not say, nothing was filled in from memory.

Choosing one: `dialect = "<name>"` in a `[providers.<name>]` section of `hera.toml`. Left out, the
adapter kind's default applies (`openai_compat` -> `openai_generic`, `anthropic` -> `anthropic`,
`grok` -> `grok`) and the request bytes are exactly what the adapters sent before dialects existed
(`tests/test_dialects.py` compares 48 bodies with a file written by the old code). The URL is never used
to choose; `hera providers check` only prints a suggestion when the host looks like a known vendor. A
named dialect adds its own request fields (`deepseek`: `thinking` disabled, see below) and, for
`anthropic`, the `anthropic-version` header unless the entry sets one.

What the normaliser (`src/hera/providers/normalise.py`) accepts: `content` as null, a string or a list
of parts (only text parts are kept); tool arguments as a JSON string, an object or nothing; missing,
repeated or odd call ids (renumbered `call_<n>`); reasoning in `reasoning_content`, `reasoning`,
`reasoning_details`, `thinking`, thinking blocks, thinking chunks, or `<think>`-style tags at the start of
`content`. Reasoning text is dropped on the spot: it is never stored, logged, billed as content or sent
back, and only the flag `ModelReply.reasoning_seen` remains. Calls are never run when the reply ended
because of the output limit (they become `__invalid__` calls, which the loop answers with an error
result). A tool name HERA did not offer is kept by name; the toolbox answers "unknown tool" and runs
nothing, which lets the model correct itself instead of ending the attempt.

Finish reasons map onto HERA's own: `stop`, `length`, `tool_calls`, `content_filter`, `refusal`, `error`,
`unknown`. Usage: anything missing, negative or not a number means "not reported" and the call is billed
the size-based estimate (a whole `max_tokens` of output when hidden reasoning was seen), never zero.
Cached tokens are split out of the prompt; reasoning tokens are added to the output unless
`total_tokens` shows they are already in `completion_tokens` (when the total cannot tell, they are
added: over-count, never under-count). A `total_tokens` above the prompt plus that output counts
tokens nothing itemises, such as thought tokens left out of `completion_tokens`: the output is then
the total less the prompt.

### What happens to a reply that cannot be used

`ProviderError` now carries `kind` (a short fixed word, never provider text) and `shape` (the reply's
structure with keys and value types only). Kinds for an error answer: `rate_limit`, `overloaded`,
`auth`, `billing` (an exhausted quota is not a rate limit: retrying does not help), `context_length`,
`invalid_request`, `timeout`, `server`. Kinds for a 200 that is not a reply: `empty_body`, `html_body`,
`not_json`, `error_body`. Kinds for a reply that arrived but cannot be acted on (`ReplyRejected`):
`malformed`, `no_reply`, `refusal`, `content_filter`, `provider_error` (the server ended the reply with an
error), `truncated` (the limit was spent before any answer, usually on hidden thinking). Billing follows
the ledger's rule: if a usage object came with the reply it is recorded (`<purpose>:rejected:<kind>`);
if one came but cannot be read, the pre-call estimate is recorded (`...:estimated`); a reply that parsed
but is unusable (refusal, filter, truncated) is recorded normally first and the error raised after. Only a
body that is not a model reply at all gets the zero `:unparsed` row, as before. The agent loop treats
every one of these like any provider error (two tries, then `provider_error`); its reason text is
unchanged, so the kind is visible only through `hera providers check` (which prints it with the shape).

### Dialect table

| Dialect | Source and date checked | Unverified (not confirmed in the documentation read) | Known quirks |
|---|---|---|---|
| `openai_generic` | (none: this is HERA's historical behaviour, not a vendor); checked n/a | everything: not tied to a vendor | A real OpenAI reasoning model rejects max_tokens; name dialect = "openai" for that. |
| `openai` | https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create and https://developers.openai.com/api/docs/guides/error-codes; checked 2026-11-18 | tool_choice values beyond none/auto; finish_reason full list; error body shape and context_length_exceeded code; required headers (Bearer assumed); whether completion_tokens includes reasoning_tokens; whether the system role is rejected by newer models (developer replaces it); message.refusal semantics; content as a list of parts in replies | max_tokens is deprecated and not compatible with o-series models: max_completion_tokens is sent. developer messages replace system messages for o1 and newer; system is still sent because rejection was not confirmed. 429 can mean a rate limit or an exhausted quota (error.type insufficient_quota); retrying a quota error does not help. message.refusal carries a refusal; HERA treats it as a typed refusal error. |
| `anthropic` | https://platform.claude.com/docs/en/api/messages, .../api/errors, .../api/versioning; checked 2026-11-18 | max_tokens is required (not in the page excerpt); x-api-key and content-type header names (not on the pages read); tool_use input is always an object; whether anthropic-version 2023-06-01 is still accepted (listed as a prior version) | anthropic-version 2026-10-21 (newest listed) removes temperature, top_p and top_k: a request that sends any returns 400. HERA sends none by default; keep the pinned 2023-06-01 until the newer version is tested. Thinking tokens are part of output_tokens and count toward max_tokens. Thinking blocks are dropped by HERA; with extended thinking on and tools in use the API expects them back, so HERA does not turn thinking on. 529 means overloaded; 413 is request_too_large; 429 can be a spend cap (no retry-after). stop_reason model_context_window_exceeded and max_tokens are both 'length'. |
| `grok` | https://docs.x.ai/docs/guides/reasoning, .../guides/function-calling, .../api-reference; checked 2026-11-18 | max_tokens versus max_completion_tokens (page does not say); reasoning_content on non-streamed chat completions; finish_reason values; error body shape and statuses; tool call ids on chat completions; whether reasoning_tokens are inside completion_tokens | Reasoning cannot be disabled; stop, presence_penalty and frequency_penalty return an error on reasoning models (stop is dropped). Reasoning tokens are billed as output; HERA adds them when the total does not already include them. parallel_tool_calls is the parameter (not parallel_function_calling); true by default. |
| `openrouter` | https://openrouter.ai/docs/api-reference/overview, .../api-reference/errors, .../guides/best-practices/reasoning-tokens; checked 2026-11-18 | parallel_tool_calls support; max_tokens versus max_completion_tokens; exact top-level error envelope; context length error wording | A 200 reply can carry a top-level error object and no choices: HERA treats it as an error, not a reply. finish_reason is normalised to tool_calls, stop, length, content_filter or error; native_finish_reason holds the provider's own. A reasoning model that spends its whole max_tokens returns 200 with finish_reason length and EMPTY content. reasoning tokens count in completion_tokens and are billed even when excluded from the reply. Optional headers HTTP-Referer and X-Title identify the app; not required. |
| `gemini` | https://ai.google.dev/gemini-api/docs/openai, .../docs/troubleshooting; checked 2026-11-18 | max_tokens versus max_completion_tokens; parallel tool calls; tool_choice values beyond auto; tool call ids present; finish_reason values; usage field names and thought-token accounting; error body shape on the compatible endpoint; thought tags in content; developer role | The page calls support beta and its own examples contradict each other. reasoning_effort none works only on 2.5 models; reasoning cannot be turned off on 2.5 Pro or the 3 family; reasoning_effort and thinking_config cannot be combined. Gemini 3.x and some 2.5 models think by default: tokens are spent even when no thought text comes back. Tolerant: ids may be missing, thoughts may appear in tags, completion_tokens may exclude thought tokens (HERA adds them when the total says so). |
| `deepseek` | https://api-docs.deepseek.com/api/create-chat-completion, .../guides/thinking_mode, .../quick_start/error_codes; checked 2026-11-18 | parallel tool calls (no parameter listed); error response body shape; whether errors can arrive with status 200; system-role restrictions in thinking mode | Thinking is ON by default and, with tools, every earlier reasoning_content must be sent back or the API returns 400. HERA never sends reasoning back, so this dialect sends thinking = disabled. In thinking mode tool_choice required and named functions are rejected. Tool arguments may be invalid JSON or outside the schema (the docs say so): HERA turns bad arguments into an invalid call, never executes them. prompt_tokens is the sum of prompt_cache_hit_tokens and prompt_cache_miss_tokens. finish_reason insufficient_system_resource and aborted are server-side failures. 402 means no balance; 422 means invalid parameters. |
| `mistral` | https://docs.mistral.ai/api/endpoint/chat, .../capabilities/reasoning/, .../capabilities/function_calling/; checked 2026-11-18 | finish_reason values; usage field names; error body shape; tool call id length/charset rules (one 9-character example only); whether the tool message must carry a name; whether HTTP errors use the OpenAI shape | With reasoning on, message.content is a LIST of chunks (type thinking and type text), not a string; HERA keeps only text chunks. reasoning_effort none gives a plain string on Small and Medium; some models have no plain-string mode. Tool call ids in the docs are 9 alphanumeric characters; an id HERA renames (call_0) may not satisfy that rule: unverified. tool_choice accepts any and required to force a call. |
| `groq` | https://console.groq.com/docs/openai, .../docs/reasoning, .../docs/errors, .../docs/api-reference; checked 2026-11-18 | finish_reason values; tool_use_failed and failed_generation error bodies; error body beyond {error:{message,type}}; cached and reasoning usage detail (absent from the documented chat usage object) | logprobs, logit_bias, top_logprobs and messages[].name return 400; n must be 1. reasoning_format raw puts <think> tags in content (the documented default on most reasoning models) and returns 400 together with tool calling or JSON mode: parsed or hidden is needed. include_reasoning cannot be combined with reasoning_format; GPT-OSS models take include_reasoning only. max_tokens is deprecated in favour of max_completion_tokens; the default limit is 1024. HTTP 498 means the flex tier is at capacity (rate-limit-like); 424 a dependent request failed; 500 is not charged. |
| `together` | https://docs.together.ai/reference/chat-completions-1; checked 2026-11-18 | parallel tool calls; tool_choice string values beyond auto; cached token field; HTTP status meanings; base URL (the page names two hosts) | finish_reason eos means a normal stop. context_length_exceeded_behavior is truncate or error (default error). Messages carry both reasoning and reasoning_content (nullable strings). |
| `llamacpp` | https://raw.githubusercontent.com/ggml-org/llama.cpp/master/tools/server/README.md, .../docs/function-calling.md; checked 2026-11-18 | max_tokens versus n_predict mapping on the chat endpoint; tool_choice support; finish_reason values (the docs example shows "tool"); error body shape; tool call ids (the docs example has none) | Tool calling needs the server started with --jinja and a tool-aware chat template; otherwise tools are ignored or answered in plain text. reasoning_format none leaves thoughts in content, deepseek moves them to reasoning_content, deepseek-legacy keeps <think> tags AND fills reasoning_content. parallel_tool_calls works only on some templates and is off by default. Tool call ids may be missing: HERA numbers them. |
| `ollama` | https://docs.ollama.com/api/openai-compatibility, https://docs.ollama.com/capabilities/tool-calling; checked 2026-11-18 | response object shape on /v1/chat/completions; tool call ids and argument type on the compatible endpoint (the native API returns objects and no ids); usage field names; finish_reason values; error body shape | tool_choice, n, logit_bias and user are not supported: HERA drops tool_choice. The native API returns tool arguments as an OBJECT (not a JSON string) and no call ids; HERA accepts both. reasoning_effort none cannot switch thinking off on gpt-oss style models. |
| `vllm` | https://docs.vllm.ai/en/latest/serving/openai_compatible_server.html, .../features/reasoning_outputs.html; checked 2026-11-18 | tool calling flags and tool_choice support (the tool page body could not be read); max_tokens versus max_completion_tokens; parallel_tool_calls; chat_template_kwargs enable_thinking; finish_reason and usage detail; error body shape; API key header name | The page read was old: it listed tools and tool_choice as unsupported and said reasoning output does not combine with tool calling. Treat tool calling as untested. Reasoning text appears in reasoning_content only when the server runs a reasoning parser; otherwise <think> tags stay in content (HERA strips them). Extra sampling and guided-decoding fields are vLLM extensions, not sent. |
| `mlx_lm` | https://raw.githubusercontent.com/ml-explore/mlx-lm/main/mlx_lm/SERVER.md; checked 2026-11-18 | tools and tool_choice (not listed in the page); tool call format; thinking handling; error body shape; authentication (page says none); chat_template_kwargs | max_tokens defaults to 512 when absent (HERA always sends it). finish_reason is stop or length only. The documented request fields do not include tools: a model may answer in plain text (HERA then nudges), or ignore the field. Exercised once on 2026-11-24 (`providers check --full` 5/5 and the toy pilot, Qwen3.5-9B-OptiQ-4bit on a 16 GB M1 Pro). |

Notes on the table: "checked 2026-11-18" means the pages named were read on that date with a page
reader, which summarises; where it said a page "does not cover" something, the field is listed as
unverified. `openai_generic` is HERA's historical behaviour, not a vendor. Fixtures under
`tests/fixtures/provider_shapes/<dialect>/` carry a `provenance` field: `documented-example` (an example
the vendor page showed, trimmed and renamed), `from-documented-fields` (assembled here from documented
field names and values) or `adversarial` (invented to break a parser). Only a handful are the first kind.

### First real call checklist

1. `hera providers list`: the key variable is present, the host is the one you expect.
2. Name a dialect in `hera.toml` if one fits (`hera providers check <name>` prints a suggestion from the
   URL; it never applies it). For `anthropic` keep `anthropic-version = 2023-06-01` until the newer
   version, which removes `temperature`, `top_p` and `top_k`, has been tried.
3. `hera providers check <name>`: one call, about a cent or less. Read the `capabilities` block.
4. `hera providers check <name> --full`: four tiny calls (at most 216 output tokens; the ceiling cost is
   printed first, and every call goes through the gateway and the ledger, caps included). Passing means
   plain reply, usage present, the limit honoured, a tool call round trip and no thinking text.
5. If anything fails, the command prints the `kind` and the response shape (keys and value types only, no
   content, no keys). Paste that to a developer; do not paste the raw response.
6. Only then run a real task, with a small `--max-usd`.

`hera providers check <name> --full` exits 4 when a capability fails (3 when a call fails, 0 otherwise).
