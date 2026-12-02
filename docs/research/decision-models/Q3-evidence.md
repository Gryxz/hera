# Q3: Independent evidence on decision models (2026-12-02)
V = read on fetched page (arXiv abs/html; abstract-level unless noted). R = unverified/inference. Fetches were summarised by a small model, so treat exact numbers as "V, secondhand-summarised".

## 1. Jev benchmark - arXiv 2609.37647 (Deusser, Ramamurthy, Sparrenberg, Sifa; Bonn/Lamarr/Fraunhofer) [https://arxiv.org/abs/2609.37647, /html/2609.37647]
- Independent academic authors, partly public-funded; uses vendor (TypeSafe) docs for "known weak spots". No explicit vendor-funding statement seen in the part I read (V, partial read; 200k+ chars unread).
- Method (V): zero-shot, jev-1.13.0, 37 datasets (classification, routing, moderation, rubric scoring), one frozen prompt each, 346,009 requests, <US$10. Baselines Qwen3.8-27B and Gemma-4-E4B, single forward pass, no thinking (authors say this may understate them).
- Results (V): beats Qwen on 27/37 (Qwen leads all within bootstrap CIs), beats Gemma 37/37. 95-99% on IMDB/SST-2/HellaSwag/ARC. Routing intents: Banking77 79.7%, CLINC150 89.5%, SIB-200 81.5%.
- Calibration (V): ECE low on clean tasks (ARC 0.005, IMDB 0.019, MMLU 0.025) but high on Emotion 0.279, AGB-DE 0.264, Prompt Injections 0.236. ECE only; no Brier seen. Selective prediction at 50% coverage: Banking77 79.7->96.3, ANLI 73.9->86.9, Emotion 58.5->73.3. Note Qwen's top-half accuracy is similar or higher on several (94.5% Banking77, 88.0% ANLI) - confidence ranking is not unique to Jev.
- Binary probabilities poorly placed at 0.5; need tuning (UNFAIR-ToS micro-F1 0.50->0.75 with thresholds tuned on 1,000 train examples/dataset) (V).
- Sequential (V): ALFWorld 35%, TextWorld 42%, BabyAI 21%; Qwen better on ALFWorld (54.5%) and TextWorld (51.1%). Repeats no-effect actions; FrozenLake fails to back away from holes. => weak at multi-step control with state feedback.
- Failure modes (V): low-resource languages (Fulfulde 37.4%), noisy/fine-grained labels (Emotion 58.5%, SST-5 57.9%), rubric scoring (SummEval fluency, HelpSteer2 coherence), AGB-DE F1 0.204.
- Limits (V): one template/dataset, single run (no run-to-run variance), val splits, MMLU memorisation not excluded (calc-heavy MMLU 94% vs 91% unexplained).
- Weakness checks (V): option order - rotating options leaves Jev at 94.3% (Qwen 74.4% and Gemma 55.1% under the same rotation; only calc-heavy MMLU tested). Long state - accepts 32k; a too-long item was rejected outright; long-text BIG-bench tasks 32-35% (reading-heavy). Prompt injection (a classification task, NOT injection inside state): acc 74.1%, recall ~50%, perfect precision, AUROC 0.982. Out-of-scope: CLINC150 explicit OOS option recovers 77.6% at 94.1% precision. Factual: MMLU 91.8%.

## 2. System 1 agents - arXiv 2611.21053 (Tzanis, Klontzas) [https://arxiv.org/abs/2611.21053, /html/2611.21053]
- V. Deterministic compiler turns tool schema + request into multiple-choice questions; decision model answers in one pass; no text generated. Six decision models 4-35B, no fine-tuning, local llama.cpp, one 48GB GPU. Models include OpenJev, pplx-decider-27b (vendor-family models; authors independent of vendors as far as read).
- Results (V): 1,952 requests, 157 biomedical tools: best System 1 97.0% tool selection/decline vs best of 18 local LLM-agent configs 95.2%. Arguments 97.0% of 6,056. Invented values 0% vs 5.5-19.7% for LLMs. Latency 1.2-10.1s vs 1.1-26.1s.
- Underspecified (174 reqs): System 1 correct 86.2-93.7%, never invented (2-6 cases borrowed another value from the request); LLM agents correct <=5.7%, invented up to 62.1% (best Qwen3.5-27B: 27.6%).
- Out-of-scope (307): System 1 declined 87.0-94.5%; LLMs 41.4-97.4%. Hardest: tool exists but wrong modality - System 1 declines only ~57%.
- Abstention uses thresholds: decline if fit prob <0.5; ask if top-2 within 0.3; flag arg <0.5; deployment decline <0.3 (not used in eval).
- Limits (V): single domain, mostly custom-generated requests (123 of them from published studies), wrong-tool/wrong-arg still happens, 22/10,888 calls schema-invalid, LLMs better on identifier-heavy DBs (ClinicalTrials 95.4% vs 82.9%), hallucination check undercounts, five LLM agents not significantly different on argument filling, one pairwise result flips under a different matching rule. Preprint v1.
- Relevance: single-domain, closed tool set with schemas; HERA tool choice is similar but not the same.

## 3. Bias paper 2610.39747 and survey 2610.33775
- Bias (V, abstract-level) [https://arxiv.org/abs/2610.39747]: 5 of 6 decision models (incl. Jev) favour women by +0.05 to +0.10 log-odds on gender-swapped yes/no; swapping changes 1-3.5% of top answers; some of Jev's flips are run-to-run noise. Key: the vendors' recommended confidence gate does NOT remove stereotyping on ambiguous BBQ - the stereotyped share among kept answers rises (0.76->0.85; 0.81->1.00). Lesson: confidence gate can select for confident-wrong. Recommends auditing in application context.
- Survey (V) [https://arxiv.org/abs/2610.33775, /html/2610.33775, first ~200k of 387k chars]: tutorial/guide, not an empirical benchmark; single author. Cites others: option-set dependence (IIA violation) - adding a decoy option shifts scores 3-12% (Rajput et al.); ordinal 1-5 heads overproduce midpoint 8-15% (Gao et al.); ~50 labelled target examples recover most calibration after shift (Li & Yang); tip: 50-200 examples + temperature scaling recovers ~80-90% of gap; isotonic needs >1,000; ECE depends on binning, mixes calibration with discrimination, not proper; prefer Brier/log-loss. These are the survey's citations, second-hand (R for the original claims). Option-order, injection, long-input sections not readable in what I fetched.

## 4. Calibration - synthesis
- Real on clean, in-distribution classification (ECE 0.005-0.03); not on emotion, German AGB, prompt-injection (ECE 0.24-0.28) (V, Jev paper). So per-task, not a universal property: measure on your own labels.
- Measure: Brier + log-loss (proper), reliability diagram, ECE with fixed bins as secondary, AURC / accuracy-at-coverage for the escalate gate, plus check kept-subset error (bias paper shows gate can hurt).
- Recalibrate: temperature scaling (1 param), Platt for binary threshold, isotonic only >1,000 (V via survey). Rule of thumb 50-200 labels for temperature scale; ~1,000 for threshold tuning (Jev paper used 1,000) (V). Expect drift when the state distribution changes (new repo, new model generation).
- No paper tested calibration on coding-agent decisions (R).

## 5. Weaknesses mapped
- Factual knowledge: MMLU 91.8% but memorisation unresolved (V); don't rely on it for questions about your repo/APIs (R).
- Long states: 32k cap, rejection above, long-reading tasks 32-35% (V). Truncate/summarise state deterministically.
- Option order: invariant in one test (V); survey says option-set composition matters (IIA, 3-12%) (V, second-hand). Test both order and adding/removing tiers.
- Injection inside the state: NOT directly tested anywhere I found. Only a detection task (recall 50%) (V). Treat as R/untested; state fields with untrusted text (issue bodies, logs, tool output) are an attack surface.
- Out-of-scope: explicit OOS option works partially (77.6% recall, 94.1% precision; 87-94.5% decline in 2611.21053, ~57% on same-domain-wrong-modality) (V).
- Run-to-run variance for Jev exists (bias paper) but unmeasured in the benchmark (V).

## 6. Routing / code triage
- LLMRouterBench 2601.07206 (V, abstract) [https://arxiv.org/abs/2601.07206]: several recent routers, including commercial ones, fail to reliably beat a simple baseline; big gap to oracle; embedding backbone matters little; larger model pools show diminishing returns.
- SWE-Router 2607.00053 (V, abstract) [https://arxiv.org/abs/2607.00053]: prompt-only routing has an error floor in agentic SWE ("similar issue can hide a typo or a multi-module refactor"); routing after a cheap model's partial trajectory is better; keeps "most", not all, of strong-model performance. Specific numbers not in abstract.
- Routesplain 2511.09373 (V, abstract) [https://arxiv.org/abs/2511.09373]: concept-based router over 8 software tasks/16 LLMs beats each single model on accuracy+cost; academic, interpretable.
- No evidence found of a decision model (Jev/decider) tested on coding-agent routing or done-vs-escalate (R: absence from my searches, not proof).
- Jev's own routing-type results are intent classification (Banking77 etc.), not model choice.

## 7. Bottom line for HERA
Safe to delegate (advisory, shadow first, gated by held-out calibration):
- Tool choice from a closed, schema-defined tool set incl. a "none/ask" option (closest to 2611.21053; single-domain evidence).
- Task-type / difficulty tier triage on short, templated state, with escalation when confidence is low; compare against a simple baseline (LLMRouterBench warns routers often don't beat one).
- "Needs human?" as a high-recall alert (extra pings are cheap), tuned threshold from your labels.
Not safe / needs more evidence:
- Done-vs-escalate as the sole stop rule: sequential-control results are weak (Jev below Qwen on ALFWorld/TextWorld; repeats no-op actions); SWE-Router says use trajectory evidence; keep tests as the verdict. Use model only to add escalation, never to suppress it.
- Anything whose state includes untrusted text without sanitising (injection untested).
- Confidence-gated auto-accept: gating can raise the share of confident-wrong (bias paper).
- Long states (>~32k) or free-form rubric judgments (coherence/quality) - weak.
Method: log HERA decisions + outcomes (task, tier, test pass, human override); 200 labels for temperature scaling, ~1,000 for thresholds/isotonic; report Brier, reliability, accuracy-at-coverage vs a trivial baseline (always-mid-tier / rule-based); rerun on each decision-model version (results are version-specific: jev-1.13.0); test order and tier-set perturbations; add repeat-call variance check.
Vendor note: 2611.21053 and Jev-family numbers are independent academic, but Jev's described properties come from TypeSafe docs (vendor-sourced). I did not find or fetch any vendor self-reported benchmark.

## Sources
https://arxiv.org/abs/2609.37647 ; https://arxiv.org/html/2609.37647
https://arxiv.org/abs/2611.21053 ; https://arxiv.org/html/2611.21053
https://arxiv.org/abs/2610.39747
https://arxiv.org/abs/2610.33775 ; https://arxiv.org/html/2610.33775
https://arxiv.org/abs/2601.07206
https://arxiv.org/abs/2607.00053
https://arxiv.org/abs/2511.09373
