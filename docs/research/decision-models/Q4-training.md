# Q4: Can HERA train its own decision model from its own logs?
Date 2026-12-02. V = read on fetched page (URL key in Sources). R = unverified / my inference.

## Verdict
Yes, feasible and cheap at small scale. Keep it as a recalibration-first, LoRA-second project. Do not expect a gain until ~1-3k verified, deduplicated decisions exist (R). MLX training is unofficial/community; plan CUDA (WSL2) as the reference trainer.

## 1. HF / Unsloth decision-model path (Nov 2026)
- V[S1] HF blog dated 2026-11-10: transformers has pipeline('decision') and AutoModelForDecision; llama.cpp serves GGUF decision models behind /v1/systemone; Hub has a decision-model tag.
- V[S1] Training routes: transformers Trainer, or the linked Unsloth 4-bit LoRA recipe (Qwen3.5, Gemma 4 E4B, Llama 3.2 3B). Reported 77-81% test accuracy, 2.5-14.4 GB VRAM, 10-49 min. Needs >=4 GB GPU or free Colab.
- V[S1] TRL: support was "still in an open pull request" at publication; API may change. So TRL = not usable yet; use Trainer or Unsloth.
- V[S2] Unsloth table: Qwen3.5-0.8B 78%/4GB/42min; Qwen3.5-2B 81%/8GB/40min; Llama 3.2 3B 79%/4.1GB/30min; Gemma 4 E4B 77%/14.4GB/49min; Laya 77%/2.5GB/10min. Accuracy is on a 3,000-row mixed test (typed-decisions, BANKING77, CLINC150), NOT agent-routing; do not transfer the numbers to HERA.
- V[S2] Data format: row = {state, questions[{type: choice|noul|score, instructions, options}], gold}. Uses FastDecisionModel + DecisionTrainer; a small head scores options, model never generates text. Licence not stated on page.
- V[S3] Unsloth beta (Oct 2026): default rank 64, one epoch; Qwen3.5 fails in pure fp16 (use bf16/fp32); GPU contention with serving.
- HERA mapping (R): state = task + context summary; choice = model / tool / done-vs-escalate. Fits the format directly.

## 2. How Jev-style models were trained
- Jev (TypeSafe) itself is closed; training not public (V[S4] says so).
- JEV-9B student (autotrust): distilled from hosted Jev 1.13 via OpenRouter output distributions; KL loss; Qwen3.5-9B frozen backbone + ~40M-param trainable block; ~3 B200-hours; corpus ~741k rows (V[S4]). Weights+corpus Apache-2.0, but the teacher is a closed hosted API: its ToS on output use is NOT stated on the page (R: check before relying on it).
- OpenJev (V[S5]): LoRA + scalar decision head + saved calibration temperature; soft CE + 0.1 Brier; group-isolated splits; 115k records/10.8k groups (80.8k train) for 2B/9B. Code MIT, own controls CC0, Qwen weights Apache-2.0, public sets keep own licences (WANLI CC BY 4.0). No teacher, no distillation, no proprietary data; page describes no judge filtering.
- Judge filtering actually documented elsewhere (V[S6], "Inner Jev" recipe): teacher Qwen3.8-27B w/ reasoning; synthetic item kept only if teacher reaches intended answer; 3-model panel keeps items on 3/3 or 2/3 agreement with avg prob >=0.5. LoRA r=32, a=64, LR 2e-5 (head 1e-4), 800-1500 steps of 65k tokens, shuffled options, 3-seed weight average. Teacher-output licence not specified.
- Nimble (Bespoke Labs, V[S7][S8]): Qwen3.5-9B + LoRA, 2,676 curated contrastive pairs, 1 epoch; each pair differs by ONE fact that flips the label; extra model checks that facts match policy and text does not leak the answer; labels from running rules in code; no teacher probabilities. 90.12% label agreement vs Jev 93.21% on a 324-example (162 pair) holdout ("narrow"). Ollama page: Apache-2.0.
- Takeaway (R): Nimble's pattern matches HERA exactly: oracle = code-computed labels; build contrast pairs from near-identical tasks where outcome flipped.

## 3. Apple silicon (MLX) vs CUDA
- V[S9] mlx-tune (community, Apache-2.0, not affiliated with Unsloth/Apple): Unsloth-compatible API, LoRA/SFT/DPO/GRPO on M1-M5 natively on MLX. No decision-head/DecisionTrainer feature described.
- V[S2][S3] Official Unsloth decision recipe is CUDA-style (4-bit, L4/T4/A100); Unsloth desktop app lists macOS but page does not say training runs on Apple GPU. MLX is supported for SERVING decision models (V[S3]).
- V[S10] Unsloth+TRL docs: NVIDIA only; AMD/Intel "soon".
- Practical (R): 0.8B-2B decision LoRA on M1 Pro 16 GB is plausible via plain MLX LoRA + custom head, but unproven; DecisionTrainer is not available there. Train on the NVIDIA box (WSL2), serve/eval on both.

## 4. Data needs, labels, bias
- V: no source gives a minimum. Nimble 2.7k pairs (~5.3k rows) for a 9B; Jeff 1.1 hundreds of k pool; Unsloth recipe trains on 12 public datasets (volume not on page). Kev-4B paper (V[S11]) reports no training-size scaling.
- V[S11]: temperature scaling on held-out calibration rows is the standard calibration step; Jev 1.14 ECE 0.019. Routing by confidence: System-1 first, escalate low confidence (90.7% on LLMBar at 10% escalation vs Opus 91.7%).
- My estimates (R): recalibration only (temperature / Platt per decision type): ~200-500 labelled decisions per type. Useful LoRA on a 0.8-2B model: ~1,000-3,000 verified decisions, better 5k+ with contrast pairs. Below ~500, use few-shot/rules, not training.
- Labels (R): oracle pass/fail is a label for "did this action work", not for "was this the best action". Define the target as "cheapest model/tool that passed the oracle" (needs counterfactuals) or train outcome-prediction P(pass | state, choice) and let rules pick.
- Logging-policy bias (R): propensity 1.0 means logged actions are deterministic, so counterfactual outcomes are unobserved and off-policy learning cannot be corrected by weighting. A model trained on this only imitates the current router (and its errors). Fix: log a small epsilon-exploration (e.g. 5-10% random/cheaper-model or shadow runs), store true propensity, then use IPS/doubly-robust evaluation. Shadow-run candidate choices on replayed tasks where tests are cheap.
- Leakage (R): split by task/repo/commit group (not by row; OpenJev uses group-isolated splits, V[S5]); time-ordered holdout; strip oracle output, test names, final diffs and post-decision info from the state; dedupe retries of the same task; freeze a held-out set never used for tuning.

## 5. Realistic small plan (R unless marked)
1. Now (0 GPU): add fields to decision log: state snapshot hash, candidate set, chosen, propensity, epsilon-explore flag, oracle result, group id. Start 5% exploration.
2. Baseline: current router + temperature-scaled confidence from logged outcomes; escalation threshold chosen on held-out set. Report ECE, escalation rate, oracle pass rate at matched cost.
3. Base model: Qwen3.5-0.8B first (V: 78%, 4 GB, fits both machines), then Qwen3.5-2B (81%, 8 GB, WSL2 GPU). Skip 9B (Nimble/Jev size) unless data >5k. Backbone size matters more than head design (V[S11]: 0.6B->4B 82.0->85.9 in-domain).
4. Train: Unsloth decision recipe on CUDA, LoRA r=32 (V[S6]) , 1 epoch, 3 seeds, 1-3k rows, mix in 20-30% contrast pairs built from near-duplicate tasks. Option shuffle. MLX: only for LoRA experiments/serving.
5. Evaluate (gate to ledger row): group-held-out accuracy vs current router, ECE <~0.05, pass-rate at equal cost via replay, per-decision-type slices, escalation recall on known-hard tasks. Human or rule promotes; model never does.
6. Shadow mode 2 weeks (suggests, does not act), then 10% traffic canary with auto-rollback rule.
Effort: collection weeks; each training run under 1 hour on a consumer GPU (V[S2] 10-49 min).

## Sources
S1 https://www.beri.net/learning/hf-decision-models-transformers-llama-cpp (summary of HF blog 2026-11-10; HF original not fetched)
S2 https://unsloth.ai/docs/basics/train-your-own-decision-model-with-unsloth
S3 https://magica.com/news/unsloth-decision-model-training-serving-beta
S4 https://huggingface.co/autotrust/JEV
S5 https://github.com/Zefan-Cai/Open-Jev/wiki
S6 https://arxiv.org/pdf/2610.17205
S7 https://alphasignal.ai/news/bespoke-labs-nimble-beats-a-27b-model-at-classification-using-just-9b
S8 https://ollama.com/library/nimble
S9 https://pypi.org/project/mlx-tune/
S10 https://huggingface.co/docs/trl/en/unsloth_integration
S11 https://arxiv.org/pdf/2611.00505 (To Jev or Not to Jev) and https://arxiv.org/pdf/2611.15592 (Small Heads, Strong Decisions)
Caveat: fetched pages were summarized by a small model; figures not re-checked against originals. HF blog itself and the Nimble GitHub repo were not read directly.
