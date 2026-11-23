# Integration of RTSL v2 and DHCA into HERA

Version 1, 2026-11-18. Design only, with one exception: the experiment arm field (section 4.5, decision 1) is built. Nothing else in this document is built, and nothing here changes
`docs/BUILD_PLAN.md`. Where the two disagree, the build plan wins.

## 1. Status and scope

This document says where two research proposals fit into the HERA that exists on `main`:

- **RTSL v2** (Recursive Teacher-Student Learning): stronger remote models review the work of weaker
  ones, and HERA learns from verified outcomes which strategy to use.
- **DHCA** (Distributed Heterogeneous Compute Architecture): workers on mixed hardware. The worker
  protocol is specified separately in `docs/DHCA.md`; section 3 only says how it fits.

What this document is:

- a mapping of each proposal onto existing modules, tables and milestones;
- a list of what is approved, what is experimental and what is deferred, each with an entry condition;
- a cost bound for every RTSL step.

What it is not:

- not a second architecture, and not a change to the rules in `README.md` ("Rules - please do not
  break these");
- not permission to start distributed code, fine-tuning, tree search or a shared coordinator;
- not a reason to delay S10. S10 (the pilot) stays the next step and is blocked on the owner
  (a provider key and real tasks; see `HANDOVER.md`).

Fixed constraints, stated once and applied everywhere below:

1. **Build plan.** No distributed code until milestone 0.1 passes its gate (S10). Fine-tuning of
   generative models, tree search over local rollouts and a shared coordinator are "Not planned".
   This document only classifies them as DEFERRED with an entry condition.
2. **Authority.** The privacy gate (`privacy/gate.py`), the egress gateway (`privacy/gateway.py`), the
   acceptance oracle and verdict function (`oracle/verify.py`, `oracle/verdict.py`), the cost ledger
   (`ledger.py`) and approvals (`privacy/grants.py`, `summary_decisions`) are outside the authority of
   any teacher, student, worker or learned ranker. README rule 5: "a model's opinion never changes a
   verdict". A teacher's output is data, labelled like any other model output. It is never a verdict,
   never an attribution, never an approval and never a privacy decision.
3. **Hardware and money.** The coordinator is an M1 Pro with 16 GB. The local model is a 9B model
   (`[models] local` in `config/hera.example.toml`, host limit 9.0 GB). No 30B local model and no local
   fine-tuning are assumed. The monthly API budget is $40-50; the example caps are $3 per task,
   $4 per day, $45 per month with 10% reserve, and strong tier at most 35% of the month (about $15.75).

## 2. Corrections to the source proposal

| The proposal says | The repository says (17-18 Nov 2026) |
|---|---|
| README reports step 6 of 10; the `s7a-oracle-checks` branch has 461 tests, S7b next | Milestone 0.1 S1-S9 are merged into `main`, plus S5b, S7c, S7d. About 1,355 tests (README: 1,355). Only S10 is left in 0.1; S5 waits for a Mac |
| Acceptance oracle, agent loop, recovery and attribution are "not built" | Built: `oracle/` (checks, contract checks, audit, verify, verdicts, attribution, disputes, summaries), `agent/loop.py`, `agent/policy.py`, `agent/orchestrator.py`, `report.py` |
| "Introduce the RTSL data model during S9" | S9 is done. It added `report.py` with no schema change (schema is v6, `store/db.py`). Any RTSL field now needs a new migration, not an S9 change |
| INT-03 "teacher/evaluator provider roles" timed for S8-S9 | S8 and S9 are done. A teacher role already exists in effect: the strong-tier `diagnose` rung (`_Run._diagnose` in `agent/orchestrator.py`) |
| Second language is future work in 0.2 | A `node --test` check adapter is built (`oracle/adapters/node_adapter.py`). The agent's tools still assume Python (`run_command` has only a `{python}` placeholder in `agent/tools.py`) |
| Local student is Qwen3-Coder | Configured local model is `mlx-community/Qwen3.5-9B-OptiQ-4bit` (`config/hera.example.toml`) |
| `WorkerRuntime`, `CapabilityProvider`, `ArtifactStore` are "starting points" | They exist as `Protocol`s in `src/hera/interfaces.py` only; no implementation and no test references them |
| Teachers are "Astra and Fable" | Not named anywhere in the repository. Here they are just providers in `[providers.*]` of a given tier |

## 3. Combined architecture

One coordinator per member (README rule 10). RTSL and DHCA are not layers of their own: each piece
attaches to a module that already exists.

| Layer | Existing module(s) | What is added | Status |
|---|---|---|---|
| Control plane | `agent/orchestrator.py` (`run_task`, `continue_task`, `task_events`), `agent/policy.py` (`decide`, `Rules`, `LadderState`) | Nothing for 0.1 | IMPLEMENTED |
| Teacher review (RTSL) | `_Run._diagnose`, `DIAGNOSIS_SYSTEM`, `select_roles` (roles `default`, `default_alt`, `strong`, `local`) | Recorded review outcome; a purpose sub-cap for reviews (section 4) | IMPLEMENTED (diagnosis); EXPERIMENTAL (anything beyond it) |
| Outcome learning (RTSL) | `report.py` (`attempt_records`, `summary`), tables `attempts`, `turns`, `task_events`, `receipts`, `verdicts`, `attributions`, `model_calls` | Experiment arm, task features, rules version (section 4) | IMPLEMENTED (report); APPROVED as measurement in S10 and 0.6 |
| Strategy selection (RTSL) | `policy.Rules` and `[recovery]` in `hera.toml` | Offline, human-approved change of these values from the report | EXPERIMENTAL; the "tier predictor (>= 300 labels)" is APPROVED for "Later, gated by measurements" |
| Weight updates (RTSL) | none | none | DEFERRED (build plan: "Not planned") |
| Execution workers (DHCA) | `interfaces.py`: `WorkerRuntime`, `CapabilityProvider`, `ArtifactStore`; `sandbox.py`; `workspace.py` | Worker protocol (`docs/DHCA.md`), leases, conformance test | APPROVED for 0.3 |
| Shared inference (DHCA) | `interfaces.ModelProvider`, `providers/openai_compat.py`, `modelhost.py` | Endpoints on other machines, reached as remote destinations | APPROVED for 0.4 |
| Model sharding (DHCA) | none | none | APPROVED for 0.4 as measurement ("80B coder pooled across three or more machines"); EXPERIMENTAL until measured |
| Scheduling (DHCA) | none | Capability-aware scheduling | APPROVED for "Later, gated by measurements" |
| Search and ranking | `agent/policy.py` (sequential candidates only) | Section 5 | EXPERIMENTAL or DEFERRED |
| Knowledge (OKF) | `privacy/labels.py` (`derive`, strictest class), `summary_decisions.may_leave_machine` | OKF bundles, trust tiers, lexical retrieval, one bundle per privacy level | APPROVED for 0.5 |
| Evaluation | `report.py`, S10 pilot, `hera report` | 20 tasks, four arms, privacy red-team suite | APPROVED (S10 next; 0.6) |
| Security and cost | `privacy/*`, `oracle/*`, `ledger.py`, `privacy/translog.py` | Nothing. Every addition above calls into these | IMPLEMENTED, not extended by RTSL or DHCA |

**How DHCA fits (half page).** `docs/DHCA.md` owns the protocol. From HERA's side the fit is narrow:

- A worker that **runs code** (0.3) implements `WorkerRuntime.run(argv, cwd_artifact=..., limits=...)`
  and `CapabilityProvider.probe()`. It receives a commit as a content-addressed artefact
  (`ArtifactStore.put/get`), never a worktree, and returns results. The coordinator still builds the
  receipt and computes the verdict; a worker's result is evidence to check, not a verdict. The 0.3
  "done when" is a conformance test: the same check set gives the same results on both machines.
- A worker that **serves a model** (0.4) is a `ModelProvider`. It is a remote destination under the
  privacy rules, exactly like an API (README: "Friends' machines are remote"). Every call goes through
  `privacy/gateway.py`, is priced in `ledger.py` (a friend's endpoint may be priced at 0, but is still
  recorded) and is labelled. No new trust path.
- Workers never hold policy, grants, keys or check stores. One coordinator per member stays; there is
  no shared coordinator (build plan "Not planned", README rule 10).
- The only network client remains the egress gateway (README rule 3,
  `tests/test_network_isolation.py`). A worker transport is either a gateway destination or a
  separate process outside `src/hera`'s core, behind an interface.
- Entry condition for any DHCA code: S10 gate passed. Writing `docs/DHCA.md` is allowed now.

## 4. RTSL v2 without weight updates

### 4.1 Roles

Roles are provider roles chosen by `select_roles` from configured providers. No new provider class.

| Role | Who | Today | Proposed |
|---|---|---|---|
| Student | `default` or `local` tier implementer | Implemented (`run_attempt`) | unchanged |
| Teacher (reviewer) | `strong` tier | The `diagnose` call: one call, no tools, `max_tokens = Rules.diagnosis_max_tokens` (2048) | Same call. Optionally a different provider than the escalation one (`teacher` role name), falling back to `strong` |
| Evaluator | none | The oracle is the only evaluator | Unchanged. No model is an evaluator. A model may *critique*; only `oracle/verify.py` evaluates |

A teacher call is built exactly like `_Run._diagnose` today: input labelled with `label_bytes` under
the repository's class, sent through `provider.complete(...)`, which goes through the gateway and the
ledger; output labelled with `derive(...)` from that input. A blocked send emits
`diagnosis {skipped: blocked}`; a cap emits `{skipped: budget_censored}`. Both already exist.

### 4.2 Where the review sits in the recovery ladder

The ladder (`docs/AGENT.md`, "The ladder"): (1) fresh default candidate; (2) up to 2 retries with
oracle feedback; (3) one strong-tier diagnosis, then a fresh default candidate told the diagnosis
under "Diagnosis from a reviewer (advice, may be wrong)"; (4) escalation to a strong candidate; stop.

- **The RTSL review is rung 3.** No new rung is added for 0.1 or 0.2. The teacher sees requirements,
  visible checks, the diff and redacted verifier feedback; never hidden checks.
- **Optional pre-retry review** (a teacher note before rung 2): EXPERIMENTAL. Entry condition: S10
  shows retries fail often (`retries.success_rate` low) and diagnosed candidates pass more often
  (`diagnosis.next_candidate_passed`) with n >= 20 each. It would be one more field in `policy.Rules`,
  default off.
- **Post-PASS review** (a teacher critiques a passing patch for style or risk): DEFERRED. It cannot
  change the verdict, so its only use is knowledge (0.5). It must not run inside `run_task`.

### 4.3 Trust tiers

| Tier | Source | May be used for |
|---|---|---|
| T1 verified outcome | A verdict from `verdicts`, with a sandboxed receipt (`unsandboxed is False`) | Strategy statistics, knowledge entries marked verified |
| T2 teacher suggestion | `task_events` kind `diagnosis`, text | Next attempt's prompt only (as today). Promoted to a knowledge entry only if the candidate told it reached T1 `PASS`, and then marked "suggestion, followed by a pass", never "correct" |
| T3 unverified observation | Anything else: unverified attempts, unsandboxed passes, passes resting only on in-process checks (`in_process_only`), `UNKNOWN` attributions | Counted in the report; never used to change strategy or knowledge |

A `PASS` on native pytest checks alone is T3 for learning purposes, because of the documented
in-process forgery gap (`docs/ORACLE.md`).

### 4.4 What the learning-ledger report already captures

`report.AttemptRecord` per finished attempt: task, attempt sequence and id, candidate, tier, provider,
model id, end status, turns, attempt dollars, diagnosis dollars and calls, task dollars (from
`model_calls`), plan (`fresh`/`retry`/`escalate`), rung, feedback kind, `diagnosis_seq`, receipt id,
verdict, attribution, `in_process_only`, `unsandboxed`, declared scope, out-of-scope count, start and
end time, `later_attempt_passed`. `report.summary` gives pass rates per tier and model, first-attempt
pass rate, verdict and attribution counts, the `UNKNOWN` rate, dollars per verified task, retry,
diagnosis and escalation outcomes, each with counts and `(n<5)`.

### 4.5 What is missing for RTSL, and whether it needs a schema change

| Missing field | Why RTSL needs it | Where it would live | Schema change? |
|---|---|---|---|
| Experiment arm (e.g. `bare` / `hera`) | S10 compares the bare loop with the HERA loop | `routing` event detail in `task_events` | No (JSON detail). DONE: `hera run --arm`, `arm` and `recovery` in the `routing` event, `report.by_arm` (branch `s10-arm-field`) |
| Rules and limits in force | Strategy selection must know which `Rules` / `RecoveryLimits` produced an outcome; the `routing` event stores caps, providers and now the `RecoveryLimits` (`recovery`), not `Rules` | `routing` event detail, plus a hash of the values | No. `recovery` DONE; `Rules` and the hash still open |
| Task features (adapter, number of requirements, diff size, repository class) | Needed to choose a strategy per task class | Adapter and requirements are in `checksets.manifest_json`; repository class is in the `routing` event; diff size is derivable | No (derived in `report.py`) |
| Tokens per attempt | Cost model for teacher calls | `model_calls` has tokens; `AttemptRecord` does not | No (join in `report.py`) |
| Teacher identity on a diagnosis | Compare teachers | `model_calls` row with `purpose = 'diagnose'` has `destination`, `model_id` | No (join) |
| Trajectory record (sequence of tool calls) | Failure retrieval in 0.5 | `turns.reply_json`, `turns.tool_results_json` already store it | No; but it is model text and repository text, so it carries the repository's label and stays local |
| Trajectory and teacher-review records | Verified attempts as later training data | Tables `trajectories` (one per attempt, copied from `turns`, with `repo_class` and optional `receipt_id`) and `teacher_reviews` (the rung-3 `diagnose` outcome per attempt), `src/hera/trajectory.py` | Yes, schema v7. IMPLEMENTED (W3a.1). Both append-only (triggers). Data only: nothing in `src/hera/oracle/` reads them, and a test checks verdicts are unchanged with a review present |
| Experiment registry (which arm, which hypothesis, which dates) | Matched-cost experiments in 0.6 | New table `experiments` | Yes, schema v9 (experiment ledger, `docs/EXPERIMENTS.md`). Defer to 0.6 |

Schema numbering: v7 trajectories and teacher reviews (implemented), v8 artifact index, v9 experiment ledger (`docs/EXPERIMENTS.md`), v10 worker leases (`docs/DHCA-v2.md`).

Conclusion: everything RTSL needs before 0.6 fits in `task_events` detail and joins in `report.py`.
Only an experiment registry would need a schema change, and only for 0.6. The arm field was needed
for S10 itself and is built (see section 8).

### 4.6 Strategy selection

- Input: `report.summary` over T1 records only.
- Output: a proposed change to `[recovery]` or `policy.Rules` values (for example, skip the second
  retry and go straight to diagnosis), written as a diff a person applies. Never applied by code.
- Minimum evidence: n >= 20 verified attempts per compared branch before any change; `(n<5)` rates
  are never used. The tier predictor keeps the build plan's ">= 300 labels".
- `decide()` stays a pure function of state, outcome, caps, limits and rules. No learned component is
  called inside it.

### 4.7 Cost bounds

Prices from `config/hera.example.toml` (strong: $8 in, $40 out per million tokens). A teacher
review's input is capped by the diff limit (`_DIFF_MAX = 32 KiB`) plus requirements, visible checks
and feedback; output by 2048 tokens.

| RTSL step | Bound | Enforced by |
|---|---|---|
| One teacher review | about 12k tokens in, 2k out: roughly $0.10 + $0.08 = $0.18; assume $0.25 | `ledger.check` before the call; per-task cap $3 |
| Reviews per task | 1 (the ladder has one diagnosis rung) | `agent/policy.py` |
| Teacher spend per month | Proposed sub-cap $8 (about half the strong share), by `purpose = 'diagnose'` | New: `ledger.check` would sum `model_calls` by purpose. Today it caps by tier only |
| Strong tier per month | 35% of $45 | `ledger.check`, implemented |
| Strategy selection | $0 (offline, reads the store) | no model call |
| Knowledge building (0.5) | $0 for lexical retrieval; no embedding API calls | design rule |
| Experiments (0.6) | Budget declared per experiment before it starts, within the month cap | `--max-usd` per run; registry in 0.6 |

At $0.25 per review, the $8 sub-cap allows about 32 reviews a month. A cap hit is
`BUDGET_CENSORED` or `diagnosis {skipped: budget_censored}`, never a failure (README rule 7).

### 4.8 Privacy rule

- Teacher calls use the same routing as today: `compute_routing` drops the diagnosis and escalation
  rungs when the strong destination is not permitted (`skipped_rungs`). Personal and proprietary
  repositories run local-only in `hera run` (`docs/AGENT.md`). So no teacher sees them.
- Anything learned carries the label of what it came from (`labels.derive`, strictest class).
  Knowledge from a restricted repository never crosses its privacy level: one OKF bundle per privacy
  level (build plan 0.5), and statistics from such repositories enter the shared report only as
  numbers, never as text.
- The only planned declassification point is `may_leave_machine` on a summary approval
  (`summary_decisions`), decided by a person. Nothing uses it yet; nothing in RTSL may use it without a
  person's decision per artefact.

## 5. Search and ranking candidates

None of these is approved. "Tree search over local rollouts" is "Not planned" in the build plan. Each
must beat its baseline at matched dollars and matched wall-clock on the 0.6 task set, measured by
verified pass rate and false-pass rate.

| Candidate | Simplest baseline at matched cost | Entry condition | Status |
|---|---|---|---|
| Best-of-N independent candidates, verified by the oracle | The current ladder (H-R1) | S10 gate passed; 0.6 task set exists; N bounded by per-task cap | EXPERIMENTAL |
| Adaptive beam over verified candidates | Best-of-N with the same N | Best-of-N beats H-R1 | EXPERIMENTAL |
| Hierarchical MCTS / progressive widening over local rollouts | Best-of-N | Build plan amended by the owner; local model measured (S5) fast enough | DEFERRED |
| Learned ranker (HERA-Ranker) choosing which candidate to verify first | Verify all candidates, cheapest first | >= 300 T1 labels (build plan tier-predictor bar); ranker never decides a verdict | DEFERRED |
| Value model estimating success before spending | Static ladder plus per-task cap | Same as ranker | DEFERRED |
| Process reward model / independent critic | Oracle feedback alone | Diagnosis shows measurable lift (section 4.2) | DEFERRED |
| Score `S(a) = a*Psuccess + b*Pprogress + g*U - d*R - l*C` | Rank by `Psuccess / C` from the report's pass rate per tier and dollars | A value model exists; weights fitted on held-out tasks | DEFERRED |
| Fine-tuning, SFT, preference optimisation, GRPO | Prompting plus retrieval (0.5) | Build plan amended; hardware other than the 16 GB coordinator; a data set of T1 records large enough to hold out | DEFERRED |

## 6. Reconciled roadmap

| ID | Work package | Maps to | Can start now? |
|---|---|---|---|
| INT-01 | Consolidated architecture and terminology | This document | Done by this document |
| INT-02 | Learning-ledger requirements | Section 4.5; arm and rules in the `routing` event | Arm field: DONE (decision 1). Rest: after S10 |
| INT-03 | Teacher/evaluator provider roles | Existing `strong` role and `diagnose` rung | Interface-only: a `teacher` role name in `select_roles`, defaulting to `strong`. Not needed for S10 |
| INT-04 | Trajectory and experiment records | `turns`, `task_events`; `experiments` table at 0.6 | Docs now; code at 0.6 |
| INT-05 | RTSL baseline without weight updates | Sections 4.2-4.7 | After S10 gate; the purpose sub-cap may go in 0.2 |
| INT-06 | DHCA worker protocol specification | `docs/DHCA.md` | Done (docs only) |
| INT-07 | Capability-aware scheduler | Build plan "Later, gated by measurements" | No. After 0.3 conformance |
| INT-08 | Content-addressed artefact exchange | `interfaces.ArtifactStore`, milestone 0.3 | Interface review only; code after S10 gate |
| INT-09 | OKF knowledge integration | Milestone 0.5 | Docs only |
| INT-10 | Matched-cost algorithm experiments | Milestone 0.6, section 5 | No |
| INT-11 | Ranker/value model experiments | Section 5, >= 300 labels | No |
| INT-12 | Distributed model inference | Milestone 0.4 | No. After 0.3 |

Order today: S10 (owner) and S5 (Mac) first; then finishing the JS/TS path (`HANDOVER.md` item 3);
then 0.2. INT work in code does not start before the S10 gate, except the arm field, which is built.

## 7. Code-level integration map

**Reuse as is**

| File | Reason |
|---|---|
| `src/hera/privacy/gate.py`, `gateway.py`, `grants.py`, `labels.py`, `translog.py`, `scanners/` | Teacher calls and remote workers are ordinary sends. No change |
| `src/hera/oracle/verdict.py`, `verify.py`, `audit.py`, `disputes.py`, `summary.py` | The only evaluator. No learned or teacher input |
| `src/hera/providers/base.py`, `openai_compat.py`, `anthropic.py`, `grok.py` | A teacher or a friend's endpoint is a provider of some tier |
| `src/hera/agent/loop.py` | Student loop unchanged |
| `src/hera/modelhost.py` | Local student host; S5 still open |
| `src/hera/workspace.py`, `src/hera/sandbox.py` | Workers in 0.3 reuse the same isolation |

**Extend**

| File | Change | Reason | Conflict with work in flight |
|---|---|---|---|
| `src/hera/agent/orchestrator.py` | `arm` and `recovery` (the `RecoveryLimits` values) are in the `routing` event detail: DONE. Still open: a hash of `Rules`/`RecoveryLimits` and the `Rules` values | S10 comparison; strategy selection | Landed before S10 runs (also `_settle_arm` on resume and continue), so no mixed records |
| `src/hera/report.py` | Group by arm (DONE: `by_arm`, `AttemptRecord.arm`); join tokens from `model_calls`; derive adapter from `checksets.manifest_json` | Section 4.5 | Low. Pure functions over the store |
| `src/hera/cli.py` | `hera run --arm` (`hera` or `bare`): DONE. `hera report` always prints the by-arm block (no `--by` option) | S10 | Low |
| `src/hera/agent/orchestrator.py` (`select_roles`) | Optional `teacher` role, falls back to `strong` | INT-03 | None for S10; leave until after |
| `src/hera/ledger.py` | Optional cap by `purpose` (sums `model_calls.purpose`) | Section 4.7 teacher sub-cap | None; `model_calls.purpose` already exists. After S10 |
| `src/hera/agent/policy.py` | Optional `Rules.pre_retry_review` (default off) | Section 4.2, experimental | After S10. `decide()` must stay pure |
| `src/hera/interfaces.py` | Review `WorkerRuntime`, `CapabilityProvider`, `ArtifactStore` against `docs/DHCA.md` | 0.3 | None |
| `src/hera/agent/tools.py`, `prompts.py`, `oracle/audit.py` | No RTSL change. These are being changed to finish the JS/TS path (`{node}`, JS skip markers) | | **Conflict risk**: do not touch them for RTSL until the JS/TS path is merged |

**New module justified**

| Module | When | Reason |
|---|---|---|
| `src/hera/knowledge/` (OKF bundles, lexical retrieval, one bundle per privacy level) | 0.5 | No existing module stores distilled knowledge |
| Worker process (outside the core, behind `WorkerRuntime`) | 0.3 | Runs on the second machine; core stays standard library only (README rule 1) |
| `experiments` table (schema v9, `docs/EXPERIMENTS.md`) and a small `experiments.py` | 0.6 | Arm registry, declared budgets, hypotheses |

Not justified: a separate RTSL engine, a teacher service, a learned router inside `decide()`, any
model in `oracle/` or `privacy/`, a shared coordinator.

## 8. Open decisions for the owner

1. Record the arm (`bare` / `hera`) in the `routing` event before S10 runs? DONE: `hera run --arm hera|bare`, recorded in the `routing` event, grouped in `hera report`. A task keeps its first arm; the other arm needs a new task id.
2. How is the "bare loop" arm defined in S10 (one attempt, no ladder; or the ladder with diagnosis and escalation off)? DONE as recommended: one default-tier attempt, no retries (`docs/AGENT.md`, "The pilot arm").
3. Should teacher review get its own monthly sub-cap by purpose? Recommended: yes, $8 within the strong share, added after S10.
4. Should a separate `teacher` provider be allowed, distinct from the escalation provider? Recommended: not before 0.2; use `strong` for both.
5. Does a `PASS` resting only on in-process checks count as a learning label? Recommended: no, T3 until the verifier VM (0.2) closes the gap.
6. Keep fine-tuning and tree search "Not planned"? Recommended: yes; revisit only after the 0.6 evaluation with the section 5 entry conditions.

Schema numbering used in this document: v7 trajectories and teacher reviews (implemented), v8 artifact index, v9 experiment ledger (`docs/EXPERIMENTS.md`), v10 worker leases (`docs/DHCA-v2.md`).
