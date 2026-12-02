# Q1: Decision-model landscape vs HERA hardware (2026-12-02)
V = seen on a fetched page (URL key in Sources). R = recalled/inferred/unverified. "Score" = vendor-reported unless noted; Decision Index (DI) versions are NOT comparable with each other.

## 1. TypeSafe Jev (closed, hosted)
- API: `typesafe/jev` floats to 1.14; pin `jev-1.14` or `jev-1.13`; 262,144-token context. [V S1] Reachable via OpenRouter, Cloudflare Workers AI, AIML API, Vercel gateway, Portkey. [V S2,S3,S4]
- Input: `state` + `questions`; types Choice (choice, probabilities, confidence), Score (score, legend, probabilities, confidence), Noul (P(yes) only). [V S5] Matches HERA's design.
- Price: $0.042 / M input tokens, output free. [V S3,S6] Extra questions per request only cost extra question tokens. [V S5]
- Latency: OpenRouter P50 0.08-0.11 s [V S6]; sample call 96 ms [V S1]; vendor claims 70-500 ms [V S3, secondhand]. Requests >~32 KB or with images use a slower, less accurate long-context mode. [V S2]
- Retention / training policy: NOT FOUND. docs.typesafe.ai/security failed to fetch; OpenRouter, AIML and primitives pages are silent. EU in-region routing unavailable. [V S6] Treat as unknown; read TypeSafe's policy before sending code or secrets. Fits a security-first rule poorly.
- Open weights: none found. Community guess ~3B params is unconfirmed. [V S3]

## 2. Jev Decision Index leaderboard
- Latest edition seen: 0.4 (entries Oct 21 - Nov 9, 2026); HF Space was 0.3.2 as of Oct 15. Editions not comparable. [V S7,S8] I could not load the HF Space itself (no scores in fetch); data is from llmreference.com and secondary sites.
- DI 0.4: mammoth-1 27B 68.9; Drex Max 27B 66.6; **elephant-1 9B 60.3 (Baseten listing) / 62.65 (model card)**; d1-Omni-2B 33.6. [V S7,S9] Page lists only 4 models; incomplete.
- DI 0.3.2: pplx-decider-v1.2 27B 65.5; Jev 1.13 60.1; Clef 53.1; Clef-flash 47.6; Winnow-12B 49.3; d1-3B 38.9; Strands Decider 2B 21.3. [V S8] Hackernoon 0.3.2 table: vLLM-SR d3 26.1B 66.26; Perplexity v1.1 27.8B 62.75; d3-flash 8.4B 55.79; d3-mini 4.5B 52.61. [V S10]
- Best <=10B and <=16 GB quantized: **elephant-1 9B 62.65 (0.4)**; then pplx-decider-flash-v1.2 (~4-5B) 60.05 (0.3 per vendor) [V S11] / 54.8 (0.3.2 listing) [V S8]; GLiDE-2B 60.64 (0.3.1) [V S12]; d3-flash 8.4B 55.8 (0.3.2) [V S13]. Small <=4B per a Korean tracker: JPT-4B 43.0, Decider 4B 40.7 [V S14]. Note Jev itself 57.9-60.1, so a 9B open model matches or beats it.
- Caveat: most scores are vendor-reported, not independently reproduced.

## 3. Open-weight models (licence from card unless noted)
| Model | Maker / params | Licence | GGUF / MLX, approx size | Score |
|---|---|---|---|---|
| elephant-1 | Baseten (baselabs) 9B, from Qwen3.5-9B | MIT [V S9,S15] | MLX oQ4e 6.33 GB (b2z/elephant-1-oQ4e) [V S9]; GGUF not seen | 62.65 (0.4) |
| pplx-decider-flash-v1.2 | Perplexity ~4-5B (Qwen3.5-4B) | Apache-2.0 per card (via blog) [V S11] | GGUF repo pplx-decider-flash-gguf-v1.2; Docker Q8_0 5.16 GB + 0.67 GB mmproj [V S11,S16]; bf16 ~9 GiB | 60.05 (0.3) |
| pplx-decider v1.1/v1.2 27B | Perplexity | Apache-2.0 [V S10] | GGUF Q4_K_S 15.28 GB (TurinTech), MLX 4-bit [V S10] | 62.75 / 65.5 |
| d3 / d3-flash / d3-mini | vLLM Semantic Router 26.1B / 8.4B / 4.5B | Apache-2.0 (d3-flash card) [V S13]; d3-mini unstated | d3 IQ4_XS 14.95 GB; d3-flash IQ4_XS 4.87 GB (TurinTech); d3-mini bf16 9.1 GB only; d3-flash has mlx_bf16 [V S10,S17] | 66.26 / 55.8 / 52.6 |
| Clef, Clef-flash | Cloudflare; LoRA on Qwen3.8-27B / Qwen3.5-9B | Apache-2.0 [V S18] | none mentioned | 53.1 / 47.6 (0.3.2) |
| Strands Decider (AWS) | Amazon / AWS Strands Labs; Marc Brooker origin. v1 2B (Qwen3.5-2B, 1M-param pointer head); v2 E2B-31B (Gemma 4 base) | Apache-2.0 (repo LICENSE) [V S19]; TechCrunch gave no licence [V S20] | none mentioned; v1 2B bf16 ~4.5 GB; MLX works for v1 Qwen3.5. Ollama tags exist (nvfp4/mxfp8) [V S21] | v1 2B 21.3 (0.3.2); v2 E2B 57.1, E4B 63.2, 12B 64.1 (0.3, README) |
| OpenJev-8B | alanhuangya (user), Qwen3-8B-Base LoRA | Apache-2.0 [V S22] | none; bf16 ~16 GB | no DI score; own evals only |
| Liquid d1 | Liquid AI 2B / 3B (+omni 600M) | lfm1.0 (LFM Open licence, not OSI; check revenue terms) [V S23,S24] | 3B Q4_K_M 1.67 GB, Q8 2.87 GB; 2B Q4_K_M 1.1 GB [V S23,S24] | d1-3B 38.9 (0.3.2); d1-Omni-2B 33.6 (0.4) |
| Fastino GLiDE | Fastino 0.8B / 2B (1.88B) | Fastino Community Licence (custom, not OSI) [V S12] | 2 quants exist; bf16 3.78 GB | 60.64 (0.3.1), 17.8 ms on RTX PRO 6000 |
| IBM granite-switch 4.1 | IBM 8B / 30B (3B preview) | Apache-2.0 [V S25] | no GGUF seen; Ollama 8B tags exist [V S26] | none; decision is one adapter inside a full LLM, Mellea intrinsic still planned. Not a pure decision model. |
| Mapika decider-4b | community, Qwen3.5-4B-Base | Apache-2.0 [V S27] | Q4_K_M 2.7 GB, Q8_0 4.5 GB; Q8 ~= bf16 within noise | held-out acc 0.78, ECE 0.08 (own 95-task set) |
Also seen: mammoth-1 27B (top 0.4, licence unchecked), Winnow-12B (JevBench 73.2 [V S14]).

## 4. Recommendation (all R unless cited; none benchmarked on HERA's tasks)
Key unknown: decision models use a readout head, not an LM head. Confirm the chosen runtime (llama.cpp fork, vLLM, MLX loader) supports it before committing; ECE/calibration must be re-measured on HERA's own routing/escalate data. Stdlib-only Python means talking to a local HTTP server (vLLM or llama.cpp server), which is fine.
- **16 GB M1 Mac:** elephant-1 9B MLX oQ4e (6.3 GB, MIT, best DI <=10B) as primary; fallback pplx-decider-flash GGUF Q8 (~5.2 GB) or Mapika decider-4b Q4_K_M (2.7 GB) to leave RAM for the coordinator. Leaves ~8 GB headroom. Avoid 27B (15 GB).
- **12 GB NVIDIA:** elephant-1 9B at Q4/Q5 (~6-7 GB, needs a GGUF/AWQ conversion; none seen) or pplx-decider-flash Q8 GGUF (5.2 GB); d3-flash IQ4_XS (4.9 GB) as Apache-2.0 alternative.
- **16 GB NVIDIA:** same as 12 GB but run flash/elephant at Q8/bf16-class quality (9 GB-ish). 27B IQ4_XS (~15 GB) does not leave room for KV cache.
- **24 GB NVIDIA:** pplx-decider v1.2 27B or vLLM-SR d3 26.1B at Q4 (15 GB; 66.3-65.5 on 0.3) are the strongest quantized fit; check that a v1.2 GGUF exists (only v1.1 seen). Cheaper alternative: elephant-1 9B at high precision, within ~3-6 points.
- Use hosted Jev only as a benchmark/oracle on non-sensitive data until retention terms are found.

## Gaps
Jev retention policy; HF Space live table; GGUF for elephant-1 and Clef; licence for mammoth-1 and d3-mini; whether Qwen3.5 readout-head models run in stock llama.cpp. Several secondary sources (Hackernoon, llmreference, aiweekly) aggregate vendor numbers.

## Sources
S1 docs.aimlapi.com/api-references/decision-models/typesafe/jev | S2 openrouter.ai/docs/guides/community/jev | S3 eesel.ai/blog/typesafe-jev-pricing | S4 docs.aimlapi.com (decision-models) | S5 docs.typesafe.ai/primitives | S6 openrouter.ai/typesafe/jev-1.14 | S7 llmreference.com/benchmark/decision-index-0-4 | S8 llmreference.com/benchmark/decision-index-0-3 | S9 huggingface.co/b2z/elephant-1-oQ4e | S10 hackernoon.com/20-best-open-source-ai-decision-models-you-can-run-locally-in-2026 | S11 orcarouter.ai/blog/pplx-decider-flash-release | S12 huggingface.co/fastino/GLiDE-2B | S13 huggingface.co/vllm-sr/d3-flash; recipes.vllm.ai/vllm-sr/d3-flash, /d3-mini | S14 discuss.pytorch.kr/t/jev-decision-index-jevbench/12095 | S15 baseten.co/library/elephant-1/ | S16 hub.docker.com/r/ai/pplx-decider-flash | S17 recipes.vllm.ai/vllm-sr/d3-mini | S18 blog.cloudflare.com/clef-decision-models/ | S19 raw.githubusercontent.com/strands-labs/strands-decider/main/README.md | S20 techcrunch.com/2026/10/01/amazon-releases-its-own-jev-clone-as-decision-models-flood-the-web/ | S21 ollama.com/library/strands-decider (search hit only) | S22 huggingface.co/alanhuangya/OpenJev-8B | S23 huggingface.co/LiquidAI/d1-3B-GGUF | S24 huggingface.co/LiquidAI/d1-2B-GGUF | S25 unite.ai/ibm-releases-modular-granite-switch-4-1-models-in-8b-and-30b-sizes | S26 ollama.com/mrutkows/granite4.1-switch:8b (search hit only) | S27 huggingface.co/Mapika/decider-4b-GGUF
