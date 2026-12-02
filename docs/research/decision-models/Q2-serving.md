# Q2 - Serving and calling decision models locally (2026-12-02)
Tags: V = fetched page (URL in Sources, [n]); R = unverified/inferred.

## 1. /v1/systemone schema
Request (POST, JSON), common to all three:
- `state`: string (TypeSafe/llama.cpp also accept object or array; llama.cpp: may be null for lfm2-d1) V[1][2][3][4]
- `questions`: object keyed by your question id; each has `type` (`choice`|`score`|`noul`), `instructions`, `criteria` V
- `model`: required hosted/transformers; omit in single-model llama.cpp, used in router mode V[1][2]
- images: `images` (llama.cpp alias `files`; data URLs) V[2][3]; TypeSafe/LiteLLM also `assets` (base64) V[5]
- `criteria`: choice = {option: description|null}; score = ordered list (lowest first); noul = optional V
```json
{"model":"jev-latest","state":"...","questions":{
 "department":{"type":"choice","instructions":"Which team","criteria":{"billing":"...","technical":"..."}},
 "frustration":{"type":"score","instructions":"...","criteria":["Calm","Frustrated","Angry"]},
 "is_urgent":{"type":"noul","instructions":"The message conveys urgency"}}}
```
Response (identical field names across all three) V[1][4][6]:
```json
{"model":"jev-1.13.0","answers":{
 "department":{"type":"choice","choice":"technical","confidence":1.0,"probabilities":{"technical":1.0,"billing":0.0}},
 "frustration":{"type":"score","score":0.67,"confidence":0.5,"legend":{"0":"Calm","1":"Frustrated"},"probabilities":{"0":0.33,"1":0.67}},
 "is_urgent":{"type":"noul","noul":0.99}},
 "usage":{"input_tokens":428,"output_tokens":73}}
```
- noul has NO `confidence` field; `noul` = P(yes) V[6]. Local servers report `output_tokens: 0` (TypeSafe example shows 73) V[1][3].
- choice confidence = (p_max - 1/K)/(1 - 1/K); score = expected level index sum(i*p_i) V[1]. llama.cpp: confidence 0 = all options equal V[3].
- Abstain: NO abstain field anywhere V[3][7]. TypeSafe advises adding an "other/none of the above" option, or a companion noul V[7]. Treat low `confidence` / high-entropy `probabilities` as abstain in HERA.
- Batching: many questions per request, all "answered independently" against one state V[3]. Limits: TypeSafe via LiteLLM 1-128 questions, choice 1-255, score 1-10 V[5]; transformers max 64 questions, score 1-26 levels V[8]; llama.cpp score 2-10 (README) , choice up to 52/255 depending on model V[3]. TypeSafe sets no per-request count limit, only context V[7].
- Errors/auth:
  - TypeSafe: base `https://api.typesafe.ai`, `Authorization: Bearer <key>`. 400 (incl. `max_tokens_exceeded`), 401, 413 (>32 MiB), 415, 422, 429 (backoff), 529 (retry). Error JSON schema not defined in docs V[9]. (Inference.net shape `{"error":{"message","type"}}` is a reseller, not TypeSafe V[10].)
  - llama.cpp: 400 invalid request; 501 not a decision model / no image support / no mmproj; no message text documented V[3]. Auth: `--api-key` default none, `/health` public, 401 "Invalid API Key." V[3].
  - transformers serve: auth, error codes not documented V[1][8].
- Differences: llama.cpp response probabilities are scaled by temperatures stored in the GGUF, "not guaranteed to be calibrated" V[3]. transformers: temperature/labels from optional `--decision-config` JSON (defaults labels A-Z / Yes,No, temp 1; nothing loaded from checkpoint) V[8]. TypeSafe also has `box` question (jev-1.14.0/preview, images header) V[5]; not in local servers.

## 2. llama.cpp
- Added in pre-release b11361 (PR #29818, "add /v1/systemone API (models: laya, julia-1, lev, openjev, kev)") V[11][12]. b11364 added Bespoke Nimble text-only V[12]. Mentions "vision support and a shared prompt-prefix feature" V[11]. Clef after b11368 V[12].
- Launch: `llama serve -hf ggml-org/Kev-4B-GGUF` (quant suffix `:Q8_0`); bare `llama serve` = router mode, pick via `model`; `GET /v1/models` lists; decision models flagged `architecture.output_modalities` contains `decisions` V[2][3]. Binary also `llama-server ... -m file.gguf` V[12].
- Port: README says `--port` default 9931 (`LLAMA_ARG_PORT`), `--host` 127.0.0.1 V[3]. HF blogs show examples on 8080 (explicit --port); do not rely on 8080 V[2][12][13].
- Batch constraint: for laya, clef, lfm* the whole prompt "must fit in `--ubatch-size`" V[3]. User report: 11982-token input failed at batch 512 ("too large to process") V[2] (user comment). Streaming unsupported V[12].
- Metal / CUDA: not stated on any fetched decision page. R: llama.cpp ggml Metal and CUDA backends are standard; confirm each decision arch (lev, kev, laya) runs on them via a smoke test. Windows: use WSL2 CUDA build. R.
- Determinism: no guarantee documented. README: with cache_prompt, logits not bit-identical across batch sizes V[3]. Record binary hash, GGUF hash, device V[12]. 
- Published latency: median single question, RTX PRO 6000: Julia-1 3 ms, Laya 5 ms, Kev-4B 12 ms, lev 36 ms, OpenJev 43 ms V[2]. No throughput figures, no M1 numbers V[2][12]. Kev-4B Q8_0 file ~4.48 GB, Laya ~449 MB, Julia-1 ~168 MB V[12] (fits 16 GB M1).

## 3. Transformers / MLX
- `pipeline("decision", model="...")` returns dict keyed by question name V[1]. Also `DecisionConfig.from_pretrained(id)`, `AutoModelForDecision.from_pretrained(id)`, `model.decision_config.prepare_inputs(request, tokenizer)` V[1]. Full call signature for pipeline input not shown in fetched text (R: likely request dict with state/questions).
- `pip install "transformers[serving]"`; `transformers serve <model> [--decision-config decision.json]`; default http://localhost:8000; also `--model-timeout` (300s unload), `--continuous-batching`, `--dtype` V[1][8]. Autoregressive chat models can be used via next-token scoring over label tokens in one batched forward pass, no generation V[1][8].
- Example models: `autotrust/JEV-9B`, `autotrust/GEV-26B-Decide` V[1].
- MLX: HF blog does not mention MLX V[1]. Kev ships its own server `uv run python -m kev.serve --run jaredpalmer/kev-4b --port 8009` using MLX (backend mlx, device mps, bfloat16) on a M4 Pro 24 GB: 4B first call 1201 ms, warm 262 ms; 9B (30.6 GB peak) unusable at 24 GB V[14]. Whether mlx-lm itself serves /v1/systemone: R (not shown). Community MLX ports exist (e.g. neojev-mlx, qev-*-mlx) V(search hits only). On M1 Pro 16 GB, prefer <=4B; llama.cpp Metal GGUF is the safer path (R).

## 4. Prefix / prompt caching
- Within one request: llama.cpp Kev-4B, lev, OpenJev "process the state only once per request" (batching questions) V[2]. Transformers batches label logits per question in one forward pass (prefix sharing not stated) V[1][8]. clef decides questions jointly; lfm3-d1 reads up to 16 questions in one pass V[3].
- Across requests: `--cache-prompt` default on; per-request `cache_prompt` default true; `--cache-ram` 8192 MiB; `--cache-idle-slots` default on; `id_slot` -1 = any idle slot; `--parallel` auto, shown as `total_slots` in `/props`; `--kv-unified` on with auto slots V[3]. These are generic server settings. R: whether /v1/systemone reuses slots across calls with a common state prefix is undocumented. Test by timing two identical-state calls.
- TypeSafe: no cache feature documented; docs recommend splitting questions across requests that share state only when context is exceeded V[7].
- Practical: put all questions for one state in ONE request.

## 5. Minimal stdlib client (urllib/json)
- Config: base_url (llama 127.0.0.1:9931, transformers :8000), optional bearer key, `model` only when needed.
- Timeouts: separate connect and read; cold start loads model (Kev 9B first call 30 s V[14]); `/health` returns 503 "Loading model" while loading V[3]; retry 429/503/529 with backoff; no retry on 400/422/501.
- Validate before send: unique question ids, type in {choice,score,noul}, choice >=2 options, score levels within the smallest limit (2-10), request size; map failures to a typed error.
- Validate response: `answers` has every sent id; `type` matches; for choice: `choice` in options, probabilities finite, in [0,1], sum within ~1e-3 V[12], `confidence` in [0,1]; score: `legend` keys "0".."n-1" (JSON keys are strings), `probabilities` keys likewise, `score` within [0,n-1]; noul: float in [0,1]. Ignore unknown fields.
- Mapping to HERA Decision: choice -> option + probabilities dict; score -> score/(n-1) normalised plus distribution; noul -> P(yes) (no confidence: derive 2*|p-0.5|, R). Abstain if confidence < threshold or max prob < threshold (HERA-side, since no server abstain). Calibrate locally (server probs uncalibrated V[3]); store model revision/build in the decision record.
- Check `/v1/models` `architecture.output_modalities` includes `decisions` at startup V[3]. Pin server and GGUF hash for determinism.

## Sources
[1] https://huggingface.co/blog/decision (HF, Nov 10 2026; fetched)
[2] https://huggingface.co/blog/ggml-org/decision-models-in-llamacpp
[3] https://raw.githubusercontent.com/ggml-org/llama.cpp/HEAD/tools/server/README.md
[4] https://aiengineerguide.com/til/decision-models-in-llama-cpp/
[5] https://docs.litellm.ai/docs/decisions/systemone_format.md
[6] https://docs.typesafe.ai/introduction/quickstart.md
[7] https://docs.typesafe.ai/primitives ; https://docs.typesafe.ai/llms.txt
[8] https://huggingface.co/docs/transformers/en/serve-cli/serving
[9] https://docs.typesafe.ai/api/errors.md
[10] https://inference.net/docs/api/system-one/
[11] https://github.com/ggml-org/llama.cpp/releases/tag/b11361
[12] https://rohitai.com/blog/llama-cpp-systemone-local-decision-model-serving (third party)
[13] https://explainx.ai/blog/hugging-face-decision-models-systemone-api-2026 (third party; cites 9931 and 8000)
[14] https://dev.classmethod.jp/en/articles/kev-oss-jev-compatible-mlx-mac/ (third party)
Note: fetched pages are summarized by a small model; exact quotes of field names were cross-checked across [1][3][6][8].
