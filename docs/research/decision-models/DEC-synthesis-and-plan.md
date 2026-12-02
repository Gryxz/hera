# HERA and decision models: synthesis and plan (2026-12-02)

A "decision model" reads a situation plus a list of options and returns a probability for each option in one pass. It writes no text. Evidence tags: V = seen on a fetched page, R = unverified. Most scores are vendor-reported; nothing has been measured on HERA's own tasks or hardware.

## 1. Verdict

- Yes, adopt, but only as a local adviser that watches first ("shadow") and never as an authority. Tests stay the only verdict.
- Best uses: tool choice from a fixed list, a "needs human?" alert, and bulk scoring of logged runs. Weakest use: deciding when a multi-step job is done.
- When: nothing before pilot G1. Then a one-hour hardware smoke test, then shadow mode. No advice may change behaviour until about 200 real labelled decisions exist for that decision type.
- Do not send HERA data to the hosted Jev API. Its retention policy could not be found.
- The first fix needed is in logging, not in models: today's log cannot tell us whether a different choice would have worked.

## 2. Decision points

| Decision point | Setting | Reason |
|---|---|---|
| Tool choice (closed list plus "none/ask") | Shadow, then canary | Strongest independent evidence: 97.0% vs 95.2% for LLM agents, 0% invented values (V, one domain only). Declines only ~57% when a tool is nearly right. |
| Model/tier routing | Shadow; must beat rules and "always mid tier" | Routers often fail to beat a simple baseline (V, LLMRouterBench). Prompt-only routing has an error floor for coding work (V, SWE-Router). No test on coding agents exists (R). |
| Needs-human alert | Shadow, then canary; may only add pings | Extra pings are cheap. Yes/no outputs need a tuned threshold, 0.5 is poorly placed (V). |
| Done vs escalate | Advisory, add-escalation only; never the stop rule | Weak at multi-step control: 35% vs 54.5% for a plain LLM on ALFWorld; repeats no-effect actions (V). |
| Worker pick / scheduling | Never (keep rules; later the planned runtime predictor) | It is arithmetic on measured speeds and reliability. A language model adds nothing here (R). |
| Bulk scoring of trajectories/rollouts | Delegate as an offline job; scores are data, not verdicts | Cheap, parallel, private. Rubric-style quality scores are a known weak spot (V), so use for ranking and triage only. |
| Lesson/context selection for a task | Shadow | Same shape as intent classification (80-90% on public sets, V). Low harm if wrong. |
| Security, privacy labels, test verdicts, promotion | Never | HERA rule. Also, injection hidden inside the state is untested anywhere (R). |
| Auto-accept because confidence is high | Never | Confidence gates can keep the confident-wrong answers: stereotyped share rose 0.76 to 0.85 after gating (V). |

## 3. Model and serving picks

Serving: llama.cpp server on loopback, endpoint `/v1/systemone`, reached through `modelhost.py`. HERA core stays standard-library only (plain HTTP). Any call that leaves the machine, including Mac to PC over Tailscale, goes through `Gateway.send`.

| Machine | First pick | Stretch | Licence status |
|---|---|---|---|
| M1 Mac 16 GB (coordinator) | 4B class: pplx-decider-flash v1.2 Q8 (5.2 GB) or Mapika decider-4b Q4 (2.7 GB) | elephant-1 9B MLX 4-bit (6.3 GB), best small score (62.65, vendor) but no GGUF seen and an MLX server path is unproven | Apache-2.0 (flash per vendor blog; Mapika per card); elephant-1 MIT |
| NVIDIA 12 GB | pplx-decider-flash Q8 (5.2 GB) or d3-flash IQ4_XS (4.9 GB); leaves ~6 GB for the worker LLM | elephant-1 9B Q4 if a GGUF appears | Apache-2.0 |
| NVIDIA 16 GB | Same, at Q8 | 9B at Q5/Q8 | Apache-2.0 / MIT |
| NVIDIA 24 GB | 9B at high precision | 27B Q4 (15 GB: pplx-decider 27B or d3), worth ~3-6 points (vendor) only if the card is not also running the worker LLM | Apache-2.0 |

- For the smoke test only, use Kev-4B Q8 (4.5 GB): it is named in the llama.cpp release and has an official GGUF. Its licence was not checked.
- Not on the allow-list for now: Liquid d1 and Fastino GLiDE (custom licences), mammoth-1 and d3-mini (licence unknown), autotrust JEV-9B (copied from the closed Jev API, terms unknown).
- OpenJev: code MIT, weights Apache-2.0, training data is public sets with their own licences (V). The earlier "unresolved" worry looks smaller, but the two pages have different author names, so confirm they are the same project. It has no leaderboard score, so it is one candidate, not the default.
- Hosted Jev: do not use in normal running. It is cheap ($0.042 per million input tokens, V) but retention and training use are unknown and HERA states contain code. Optional one-off: a benchmark on public or synthetic data only, through the gateway, labelled public.

Verify on real hardware first (all R today): (1) the chosen model's readout head runs under llama.cpp on Metal and on WSL2 CUDA; (2) the port (README says 9931, blogs show 8080; always set it explicitly); (3) repeat the same call 20 times and check answers match, since no determinism is promised; (4) latency and memory on the M1 (no M1 figures exist); (5) the whole state fits in `--ubatch-size`; (6) the PC's VRAM, which is not on record.

## 4. Changes to the DEC plan

**Adapter to `advise()` mapping**
- Question kinds: choice to `choice`, yes_no to `noul`, score to `score` (2-10 levels, the tightest limit across servers).
- `scores_raw` = server probabilities. `probs` = after HERA's own temperature per decision type (server probabilities are "not guaranteed to be calibrated", V).
- `model_ref` = model name + GGUF hash + server build hash + device. `cost` = input tokens and latency.
- Abstain (the API has no abstain field) is set by HERA when any of these hold: the call or response validation fails; calibrated top probability is under the threshold; the top two are within a margin (the tool-agent paper used 0.3, V); for yes/no, P(yes) falls in a middle band; or the model picks a "none of these" option that the adapter adds itself. Abstain always falls back to rules, as DEC.1 already enforces.
- One request per state, carrying all questions for it.

**Merge DEC.4 into DEC.5.** The transaction fix that DEC.4 carried must land first, before any backend is registered (it moves into DEC.5a). The same endpoint serves both dedicated decision models and ordinary small LLMs scored on label tokens, so one backend covers both.

**New gating for DEC.5** (replaces "only if E3 says go and the licence is cleared"):
1. Build the adapter against a fake server any time after G1. It is small and model-neutral.
2. Shadow mode needs: the hardware smoke test passed, and the model is on an allow-list (Apache-2.0 or MIT weights, hash pinned in `models.lock`).
3. E3 becomes a "decision-model bake-off" of 2-3 allow-listed models against the E2 baseline, rules and the GBT. It still runs after E2 and now gates canary, not the adapter.
4. Canary needs the calibration gate below. Promotion stays human or rule, through the ledger.

**Calibration plan**
- Labels: the test (oracle) outcome of each decision, split by task group and time, never by row. About 200 per decision type for temperature scaling, about 1,000 before tuning thresholds (V).
- Metrics: Brier and log-loss first, a reliability table, accuracy-at-coverage, error rate inside the kept (confident) set, ECE only as a secondary number.
- Stress checks: rotate option order; add or remove one option (reported shifts of 3-12%, second-hand); repeat-call variance.
- Always compare with rules and a trivial baseline. Rerun for every model or server version.

**Exploration logging.** With propensity 1.0, a trained model can only copy today's rules, mistakes included. Change: on about 5% of eligible routing decisions pick a different allowed option (prefer one tier cheaper, so cost falls and the normal ladder catches failures). Log the candidate set, the true probability of the choice, an explore flag, a group id and a state hash. Never explore on security, privacy or verdict decisions.

**Safety rules**
- State is built by a deterministic template from structured fields (counts, exit codes, sizes, tiers), with a size cap well under 32k tokens. Untrusted text (issue bodies, logs, tool output) is kept out, or that decision stays shadow-only.
- Advice may add an escalation or a human ping. It may never remove one or shorten the test ladder.
- No auto-accept on confidence alone.

## 5. Training path (tied to Stage B gates)

| Verified, de-duplicated labels per decision type | Action |
|---|---|
| Under 200 | Rules only; models run in shadow; collect |
| 200-500 | Fit one temperature per decision type. No training |
| 300+ | GBT classifier (already planned); this is the baseline to beat |
| 1,000-3,000, with exploration data | First LoRA: Qwen3.5-0.8B (4 GB VRAM, ~40 min, V), then 2B (8 GB) |
| 5,000+ | Consider a 4B-9B base |

- Train on the NVIDIA PC (WSL2) with the Unsloth decision recipe. MLX has no decision trainer; use the Mac for serving and evaluation only.
- Target: "chance this option passes the tests", with rules making the final pick. Mix in 20-30% contrast pairs (near-identical tasks where the outcome flipped). Three seeds. Strip test output and anything known only after the decision.
- Stage B gate: a ledger row, and it must beat rules and the GBT on held-out task groups on Brier and on pass rate at equal cost. Then two weeks of shadow, then a 10% canary with automatic rollback.
- Be realistic: HERA has run zero real tasks. 1,000 labels is months away. Do not copy answers from hosted Jev to shortcut this.

## 6. Is a fleet of weak nodes running only decision models valuable?

No, not for HERA's own decisions.
- Volume is tiny. Even 100 tasks a day at 50 decisions each is 5,000 decisions (assumption). One 4B model answers in about 12 ms on a large GPU (V) and about 260 ms warm on an M4 Pro (V, third party). One machine has well over ten times the capacity needed.
- Money: the same 5,000 decisions cost about $0.20 a day at hosted prices. A fleet saves cents.
- Latency: a Tailscale hop costs more than the local answer.
- Quality: nodes with under ~6 GB free can only run sub-2B models. Most of those score 21-39 against 60+ for 9B (vendor numbers, mixed editions; two 2B models claim 57-60, unreproduced).

Yes, in three narrow cases: bulk offline scoring (rescoring thousands of logged runs splits perfectly across nodes), keeping data local, and a backup when the main machine is busy. Weak nodes are worth more as general workers running tests and sandboxes, which is where HERA spends wall-clock time.

## 7. New and changed work units

IDs checked against the plan on 2026-12-02: LRN.2-4 already exist (deferred), so the decision-model training units are named DMT.1-2; SEC.1-3 exist, so the state-builder unit is SEC.4.

| Unit | M | Work | Done when | Depends on | Owner sign-off |
|---|---|---|---|---|---|
| E0b | S | Runbook for the hardware smoke test (section 3 list); owner runs it on Mac and PC | Results table filled in for both machines | G1 | Owner runs it |
| LIC.1 | S | Model allow-list: licence, source, hash; ties into `models.lock` | A model not on the list is refused in a test | none | Yes |
| DL.4 | O | Decision log: candidate set, true propensity, explore flag, group id, state hash (schema number assigned at merge) | Migration test; old rows read as propensity 1.0 | DL.1-3 | Yes (schema) |
| DEC.6 | O | Exploration: ~5% "one tier cheaper" on eligible routing decisions; off by default; never on security/privacy/verdict | Logged propensities match observed frequencies; exclusion test passes | DL.4 | Yes (behaviour, cost) |
| DEC.5a | O | First the transaction fix DEC.4 carried; then the `/v1/systemone` adapter: stdlib client, request and response validation, abstain mapping, `model_ref` hashes. Replaces DEC.4 and old DEC.5 | Recorded-response tests; malformed answers lead to abstain; never imported by core paths | DEC.1 | No |
| DEC.5b | S | Fake `/v1/systemone` server and contract tests (errors, 503 while loading, missing ids) | Adapter suite runs with no model present | DEC.5a | No |
| DEC.2+ | S | Add log-loss, accuracy-at-coverage and kept-set error to calibration | Synthetic cases give textbook values | DEC.2 | No |
| DEC.7 | S | Perturbation harness: option order, option-set change, repeat variance | Flip rates reported per decision type | DEC.5a | No |
| SEC.4 | O | State builder: field allow-list, size cap, untrusted text excluded; "advice only adds escalation" check | Planted injection text never reaches the request; a suppress attempt is discarded | DEC.1, SEC.1 | No |
| E3' | S | Bake-off plan: 2-3 allow-listed models vs E2 baseline, rules, GBT | Result table decides canary | E2, E0b, 200 labels | Yes (go/no-go) |
| DEC.8 (later) | S | Bulk scoring as a DHCA job type | A batch splits across two workers with identical merged output | W4.8, DEC.5a | No |
| DMT.1 (later) | O | Training-set exporter: group splits, leakage stripping, contrast pairs | Leakage test fails on a planted post-decision field | DL.4, 1,000 labels | No |
| DMT.2 (later) | O | LoRA run on CUDA plus evaluation gate | Ledger row with a passed evaluation | DMT.1, W5-B | Yes |

## 8. Owner decisions needed

1. Use decision models as shadow-only advisers after G1? Recommend yes.
2. Keep the hosted Jev API out of normal running? Recommend yes. Allow one benchmark on public data later only if you want an outside reference.
3. Replace the old OpenJEV gate with the allow-list plus smoke test plus calibration gates, and merge DEC.4 into DEC.5? Recommend yes.
4. Allow ~5% exploration toward cheaper options on routing, off by default until you switch it on? Recommend yes; without it HERA can never learn a better router.
5. Approve the decision-log schema change (DL.4)? Recommend yes.
6. Restrict models to Apache-2.0 or MIT weights? Recommend yes.
7. Run the one-hour smoke test on both machines and record the PC's VRAM? Recommend yes; it is the cheapest way to remove the biggest unknowns.
8. Build a fleet of weak decision-only nodes? Recommend no. Use spare machines as test and sandbox workers.
9. Plan on training HERA's own model before about 1,000 labels exist? Recommend no.

## 9. Unverified items that could change the plan

- Whether pplx-decider-flash, elephant-1 or d3-flash actually load in stock llama.cpp. The release names only laya, julia-1, lev, openjev, kev, nimble and clef. If not, fall back to Kev-4B or OpenJev, or to `transformers serve` on the PC.
- Metal and CUDA support for decision heads; speed and memory on the M1; the PC's VRAM.
- All leaderboard scores (vendor-reported, editions not comparable). None are on coding-agent decisions.
- Calibration on HERA's data. Public results swing from 0.005 to 0.28 ECE by task.
- Injection through text inside the state: untested anywhere.
- Kev-4B licence; pplx-decider-flash licence read from a blog, not the model card; OpenJev author identity and its full data list.
- Jev retention and training policy (page failed to load).
- My estimates: label thresholds for LoRA (1,000-3,000), daily decision volume, the 5% exploration rate.
- Whether llama.cpp reuses cached state across separate calls (untested; one request per state avoids the question).
