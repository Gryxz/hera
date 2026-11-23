# Decision log and decision interface (DL.0, DEC.0)

Status: spec, written 2026-11-23 for wave 2 (SPEC-D). Implemented by DL.1 (schema + recorder), DL.2 (logging at the
decision points), DL.3 (`hera decisions export|show`), DEC.1 (core), DEC.1b (wiring), and sealed by SEC.1.
Sources: `arch/R6-learning-decisions.md` (R6) §5 and §6; `arch/HERA-architecture-evolution.md` (ARCH) §4.6, §4.11,
§5.7, §8.1, §8.3 and the coordinator review; `docs/EXPERIMENTS.md` (EXP); `LONG_HORIZON.md` §8b (LH §8b).
Items marked **Decision (SPEC-D)** were chosen while writing this spec and are open to review.

## 1. Purpose and limits

HERA makes small routing choices all the time: which provider implements, which provider fills a role, what the
recovery ladder does next. Today these are fixed rules. This spec does two things:

1. **Log** every such choice with what was known, what could have been chosen, what was chosen, and with what
   probability, so that outcomes can be joined later and learning has honest data (R6 §0 item 1, §7 step 1).
2. **Give every choice one door** (`advise`) through which a non-rule backend may one day offer advice, under
   a mode that only the experiment ledger can change (ARCH §4.6, R6 §6 "Authority").

Advice only **reorders options that the deterministic filter already allowed**. It never holds authority (section 7).

**Rows with propensity 1.0 are labels, not off-policy data.** Every rule-chosen row (all DL.2 rows) puts probability
1 on one option, so no other option was ever tried in that context. Such rows can train or check a classifier against
oracle outcomes (labels), but they **cannot** feed IPS, self-normalised IPS or doubly robust estimates (ARCH §5.7,
coordinator review item 1). OPE needs exploration with logged propensities below 1 (canary, holdout or an epsilon
floor), which only later units add. Exports state this per dataset (section 9, `ope_usable`).

## 2. Names

- `experiments/promotion.py` already owns `decide` and `Decision`, and the v9 ledger already has a table
  `decisions` (promote/rollback rows, EXP §3). So: the advisory call is **`advise`**, it returns **`Advice`**, the
  core's result is **`Resolution`**, and the new tables are **`decision_log`** and **`decision_outcomes`**.
  **Decision (SPEC-D):** the wave plan's "`decisions`" table (DL.1 DONE item 2) means `decision_log`; the name
  `decisions` is taken.
- **decision point**: a place in code where a choice among options is made. **decision type**: its stable name
  (`route.impl`). **filter**: the deterministic step that removes forbidden options. **rule default**: the option
  today's rules pick. **policy**: what decides for a decision type (the rules, or a promoted backend config).

## 3. Interfaces (DEC.1 adds these to `interfaces.py`; additions only)

```python
@dataclass(frozen=True)
class Question:
    id: str                 # stable, e.g. "route.impl"
    kind: str               # "choice" | "yes_no" | "score"  (only "choice" is used in v1)
    decision_type: str      # same value space as decision_log.decision_type
    version: int            # bumped whenever the options' meaning, the context whitelist or a prompt changes

@dataclass(frozen=True)
class Advice:
    probs: Mapping[str, Fraction]   # over the options passed in; exact; sums to 1 unless abstain
    abstain: bool
    abstain_reason: str = ""        # free text is never acted on; logged only, capped at 200 chars
    scores_raw: Mapping[str, int] = field(default_factory=dict)     # integers only, e.g. log-probs in millionths
    backend: str = ""
    model_ref: str | None = None    # model digest or provider model id
    prompt_hash: str | None = None  # SHA-256 of the exact prompt bytes
    cost: Mapping[str, int] = field(default_factory=dict)  # tokens_in, tokens_out, usd_micros

class DecisionBackend(Protocol):
    name: str
    def advise(self, state: Mapping, question: Question, options: Sequence[str]) -> Advice: ...
```

`advise(state, question, options) -> Advice` is the directive's `decide(...) -> distribution + abstain` under a name
that marks it as advice (ARCH §4.6). **Decision (SPEC-D):** probabilities are `Fraction`s. A backend that returns
integer parts per million gives `Fraction(ppm, 1_000_000)`. Per-mille rounding (largest remainder, `Fraction(n, 1000)`)
applies only to a backend that computes floats. Sums are therefore exact. `scores_raw` holds integers only: a float
(NaN or infinity especially) would break `json_valid`, so the recorder refuses it. `abstain_reason` is an addition to
ARCH §4.6.

`decide/core.py` exposes one entry point (DEC.1):

```python
def resolve(question, state, options, rule_default, *, policy, backends, now, budget) -> Resolution
# Resolution: chosen, propensities {option: Fraction}, mode, policy_id, served_by ("rules"|"candidate"),
#             advice (acting backend's Advice or None), shadow (tuple of Advice), fallback_reason (str|None)
```

`options` is the filtered set in rule-ranking order (rule default first). `rule_default` must be in it.

## 4. Modes, checker, fallback, cache

**Where the mode comes from.** One ledger target per decision type: `routing:decide.<decision_type>` (EXP kind
`routing`). The incumbent experiment's output artifact `policy.json` (`{"format":"hera-decide-policy/1",
"decision_type", "question_version", "mode", "backend", "canary_fraction", "holdout_fraction", "min_confidence"}`,
fractions as `"n/d"` strings) sets the mode; its experiment id is the `policy_id`. No incumbent, an unreadable file,
or a `question_version` that differs from the code's → mode `rules`, `policy_id = "rules:<decision_type>/<version>"`.
The mode is never read from config, environment, `state`, `Advice` or any model output. Only `human:` and `rule:`
actors can promote or roll back (EXP §5), so a model actor cannot set a mode. Rollback is the existing
`hera exp rollback` (previous incumbent, previous mode). **Decision (SPEC-D):** every mode change, shadow included,
goes through the ledger and its floors. The held-out-evaluation floor (EXP §3) applies to `shadow` as well (coordinator review).

| Mode | Who acts | Logged propensity of the chosen option |
|---|---|---|
| `rules` | rules backend; no other backend is called | 1 on the rule default |
| `shadow` | rules act; the candidate backend is called and its `Advice` is logged in `shadow`, never acted on | 1 on the rule default |
| `canary` | candidate on a fraction `c` of decisions (keyed-hash draw), rules on the rest | `μ(a) = (1-c)·1[a=rule default] + c·q(a)` |
| `promoted` | candidate, except a holdout fraction `h` that stays on rules (R6 §5 "small-sample" row) | `μ(a) = h·1[a=rule default] + (1-h)·q(a)` |

`q(a)` is the candidate's act distribution after the checker: 1 on its checked choice, or 1 on the rule default when
it fell back. The draw is `u = HMAC-SHA256(key, decision_id) / 2^256` (ARCH §5.7): candidate serves iff `u < c`
(canary) or `u ≥ h` (promoted). The key is a file under `HERA_HOME`, never logged; same key and id → same draw, so
replays match. Canary and promoted are allowed only for decision types marked "advisable" in section 6.

**Checker** (pure, in `decide/core.py`). The acting `Advice` is **invalid** if: a key is not in `options`; a value is
not a `Fraction`/`int`, is negative or the values do not sum to exactly 1; or `abstain` is true. Missing options count
as 0. Valid → chosen = highest probability, ties broken by rule-ranking order. Then: top probability below
`min_confidence` → abstain (`low_confidence`). Last, the chosen option is checked once more against `options`.

**Fallback.** Any of these → chosen = rule default, `served_by = "rules"`, and `fallback_reason` names it:
`abstain`, `low_confidence`, `invalid`, `not_in_set`, `error` (backend raised), `timeout` (per-backend deadline from
the policy file, default 5 s), `budget` (monthly token ceiling reached, R6 §6 "Budget"; the backend is not called),
`policy_unreadable`. A shadow backend's failure is logged in its shadow entry and changes nothing.

**Cache.** Key = SHA-256 of canonical JSON `{"q": question.id, "v": question.version, "s": state_hash,
"o": options, "p": policy_id, "b": backend}`. The minimum named by ARCH §8.3 is (state hash, question version); options,
policy and backend are added so a promotion, rollback or option change can never reuse old advice. **Decision
(SPEC-D):** in-process only (bounded, 256 entries), not persisted in v11; the rules backend is never cached; a cached
`Advice` is still logged in full, with `"cache_hit": true` in its log entry.

## 5. What a backend may see (hidden checks excluded by rule)

The `state` passed to any backend **is** the logged context: the same canonical bytes, whose SHA-256 is `state_hash`.
A backend therefore never sees more than the log holds. A non-rules backend reaches a model only through
`InferenceBackend` (`docs/INFERENCE.md`), with the context passed as an artifact labelled with the row's label. It
never calls a model, provider, `modelhost.py` or runtime directly. Context is built per decision type by a **whitelist** builder
(as `dataset.ROW_FIELDS` is, README rule 6); nothing outside the whitelist can enter.

Never in context, state, `Advice` prompts, log rows or exports, by rule: check sets and check files (visible or
hidden), anything under the oracle's `hidden_dir`, receipt bodies, verdict reasons, failure text and retry feedback,
requirement ids of failing checks, dispute text, event notes, summary text, model transcripts, file contents, keys.
Allowed: the verdict class (`PASS`, `FAIL`, …), counts (failing requirements, attempts, retries), ids and hashes
(task, receipt, check-set hash), repository class, provider names, tiers, caps, limits, version stamps.

Tested with a seeded marker string placed in a hidden check, in failure text and in a dispute note (as in the W3a.2
tests): it must not appear in any `decision_log` row, context artifact, `state` given to a planted backend, or export.

## 6. Decision points in `agent/orchestrator.py` (read at 1c4ac09)

| `decision_type` | Code | Options | Rule default | Filter (never advisable) | Advisable |
|---|---|---|---|---|---|
| `route.impl` | `Orchestrator.route` → `compute_routing` | role keys `default`, `local` | `default` if permitted, else `local` | privacy `_permitted`, `reads_private` → local only, `bare` arm | yes |
| `pick.role` | `select_roles` inner `pick`, one row per role, logged from `route` | provider names of the role's tier | name match, else first by name | tier, `default_alt` excluded | yes, except any judge or verifier role: **shadow only** |
| `ladder.step` | `Orchestrator.enact` (action from `policy.start`/`decide`/`after_diagnosis`/`next_after_provider_error` via `fold`) | `retry`, `fresh`, `escalate`, `diagnose`, `stop` | the action `fold` derived | `skipped_rungs`, caps, limits; a derived `stop` is the only option | **shadow only** |

**Decision (SPEC-D):** `ladder.step` may run in `rules` or `shadow` only. The ladder is re-derived by replaying events
through the pure `policy.decide`; an acted-on different step would disagree with the replay. It becomes advisable only
after a later unit records the chosen step as a ladder input (W5.A2 changes inputs, never the state machine).
`pick.role` for any judge or verifier role (none exists at 1c4ac09) is also `rules` or `shadow` only, so advice never
picks who issues verdicts (coordinator review).

Row identity and timing (DL.2): `route.impl` and the `pick.role` rows are written in the same transaction as the
`routing` task event, `subject = task:<id>` and `task:<id>:role:<role>`; a `ladder.step` row in the same transaction as
the step's task event, `subject = task:<id>:event:<seq>`. A continuation does not re-log `pick.role` (open, §11).

## 7. What advice may never decide

Advice orders options inside a set the filter already produced. It never decides, and no `advise` call site may sit on:

- **privacy**: destination permission, grants, labels and label raises, `local_only`, redaction, what leaves the
  machine (`_permitted`, `permitted_destinations`, `_available`, the gateway);
- **verdict**: receipts, `verdict`, attribution, disputes, judgements (`verify_attempt`, `verify`, `file_dispute`,
  `_pick_dispute`, `judge_task`);
- **promotion**: any ledger promote/hold (`experiments.promotion.decide`, `hera exp promote`), including its own mode;
- **rollback**: `rollback_due`, `hera exp rollback`, automatic guardrail rollback (a `rule:` actor, LRN.0);
- also security (R6 §6): sandbox mechanism, tool offers, trust levels, network egress, keys.

Enforced three ways: `decide/` imports nothing from `privacy/`, `oracle/`, `experiments/promotion` (DEC.1, SEC.1);
`privacy/` and `oracle/` import nothing from `decide/` or any model or learning module (SEC.1); DEC.1b's test lists
every `advise` call site and asserts it equals the three rows of section 6.

## 8. Log fields and schema (DL.1, the next free version, expected v11)

Citations: "R6 §5.n" is item n of R6 §5 "Start logging now"; "R6 §5 hazards" is the table above it.

**`decision_log`** (append-only):

| Column | Type | Meaning | Cites |
|---|---|---|---|
| `id` | TEXT PK | `dec-` + first 32 hex of SHA-256(`hera-decision/1` NUL type NUL subject): replayable, so the keyed draw replays | R6 §5.1 |
| `decision_type` | TEXT, `GLOB '?*.?*'` | section 6 names | R6 §5.1 |
| `subject` | TEXT NOT NULL | what the decision was about (section 6) | R6 §5.1 |
| `task_id` | TEXT NULL | for joining receipts | R6 §5.5 |
| `created_at` | REAL | recorder argument `now` | R6 §5.1 |
| `policy_id`, `question_id`, `question_version` | TEXT, TEXT, INTEGER | policy and version | R6 §5.1 |
| `mode` | `rules\|shadow\|canary\|promoted` | mode of the decision type | R6 §5.1 |
| `served_by` | `rules\|candidate` | live vs holdout within the mode | R6 §5.1, §5 hazards |
| `explored` | INTEGER 0/1, 0 until an epsilon floor exists | exploration flag | R6 §5.1 |
| `state_hash` | 64 hex | SHA-256 of the canonical context bytes | R6 §5.2 |
| `context_json` | TEXT NULL, ≤ 16,384 bytes | snapshot at decision time, never recomputed; includes version stamps (HERA version, schema version, model ids, question version) | R6 §5.2, §5 hazards (shift) |
| `context_artifact` | TEXT NULL → `artifacts(hash)` | larger contexts: stored as an artifact; then `= state_hash` | R6 §5.2; ARCH §8.1 risk |
| `label` | TEXT, artifact classes, default `sensitive` | strictest class of the inputs; unknown → `sensitive` | R6 §6 (privacy) |
| `candidates_json` | JSON list | filtered set, rule-ranking order | R6 §5.3 |
| `filtered_out_json` | JSON list of `{option, reason}` | removed by the filter and why | R6 §5.3 |
| `chosen` | TEXT | acted-on option | R6 §5.4 |
| `propensities_json` | JSON `{option: "n/d"}` | logging-policy probability of every candidate (1.0 recorded too) | R6 §5.4 |
| `advice_json` | JSON NULL | acting backend's `Advice` (with `scores_raw`, `prompt_hash`, `model_ref`, `cost`) | R6 §5.4, §5.7 |
| `shadow_json` | JSON list, default `[]` | each shadow `Advice` and the option it would have chosen | R6 §5.4, §5.7 |
| `fallback_reason` | TEXT NULL | section 4 values | R6 §6 (authority) |

Rules: exactly one of `context_json` / `context_artifact` is set (CHECK). Context artifacts are kind `config`
(**Decision (SPEC-D)**: no new artifact kind, which would need a rebuild of `artifacts`), labelled with the row's label.

**`decision_outcomes`** (append-only, many per decision, one per receipt):

| Column | Type | Meaning | Cites |
|---|---|---|---|
| `id` | INTEGER PK AUTOINCREMENT | | |
| `decision_id` | TEXT NOT NULL → `decision_log(id)` | | R6 §5.5 |
| `receipt_id` | TEXT NOT NULL → `receipts(id)` | the only way in: an oracle receipt | R6 §5.5 (verified quality), §5 hazards (noisy labels) |
| `verdict` | TEXT NOT NULL | copied at join; must equal `verdicts.verdict` | R6 §5.5 |
| `measured_json` | JSON | coordinator-measured: wall time, queue time, peak memory, exit class, retries, cost | R6 §5.5 |
| `reported_json` | JSON NULL | worker self-report, kept separate, never used as a label | R6 §5.5, §5 hazards (telemetry) |
| `label_source` | `oracle\|human` | provenance | R6 §5.6 |
| `reviewed_by` | NULL or `GLOB 'human:?*'` | review status | R6 §5.6 |
| `joined_at` | REAL | recorder argument | R6 §5.5 |

**Guards** (triggers, in `store/db.py` and `store/schema.sql`):
- `BEFORE UPDATE` and `BEFORE DELETE` on both tables → `RAISE(ABORT)`.
- **`BEFORE INSERT … WHEN EXISTS` no-replace guards** (LH §8b: `INSERT OR REPLACE` deletes without firing delete
  triggers): `decision_log` on `id` and on (`decision_type`, `subject`); `decision_outcomes` on `id` and on
  (`decision_id`, `receipt_id`). Added to the existing `_no_replace` list.
- `decision_log` insert: JSON columns `json_valid`; `chosen` must be in `candidates_json` (`json_each`); every key of
  `propensities_json` must be in `candidates_json`.
- `decision_outcomes` insert: refused unless the receipt exists with a `verdicts` row whose verdict equals
  `NEW.verdict`, and `receipts.task_id` equals the decision's `task_id`.

**Recorder** (`src/hera/decisions.py`):
`record(conn, *, decision_type, subject, task_id, question, policy_id, mode, served_by, context, label, candidates,
filtered_out, chosen, propensities, advice=None, shadow=(), fallback_reason=None, store=None, now) -> decision_id`
and `join_outcome(conn, decision_id, receipt_id, *, measured, reported=None, label_source="oracle", reviewed_by=None,
now) -> int`. `record` checks with `fractions.Fraction` that propensities are in [0, 1] and sum to exactly 1 (SQL cannot
sum fractions exactly), canonicalises JSON (sorted keys, fixed separators, ASCII), and moves a context over the cap
to the artifact store. It reads no clock. An identical row for the same (`decision_type`, `subject`) returns the
existing id; a different one raises.

## 9. Export and show (DL.3)

`hera decisions export [--type T] [--allow-class C ...] [--commit SHA]` writes a tree artifact of kind `dataset`:
`decisions.jsonl`, `outcomes.jsonl` (rows ordered by `created_at`, `id`; whitelisted columns only) and `manifest.json`
(`format: hera-decisions/1`, filters, counts, `rows_by_mode` (`{rules, shadow, canary, promoted}` counts), label,
code commit, and `ope_usable`: false if any exported row has mode `rules` or `shadow`). Rows above the allowed classes (default `public`, as `hera dataset export`)
are skipped and counted. Like `hera dataset export`, it records a `dataset` experiment linking the artifact to the code
commit. Nothing time-dependent enters the bytes. `hera decisions show ID` prints one row and its outcomes; a context
of a class not allowed is shown as its hash only.

## 10. Acceptance lists (test-checkable)

**DL.1** (`tests/test_decisions.py`)
1. A populated v10 copy migrates to v11; every old row and `user_version` = 11 checked; a v11 store opened twice is unchanged.
2. `UPDATE` and `DELETE` on `decision_log` and `decision_outcomes` raise.
3. `INSERT OR REPLACE` on an existing `id`, and a second row for the same (`decision_type`, `subject`), raise.
4. Propensities summing to 999/1000 or 1001/1000, or with a key outside the candidates, are refused; `chosen` outside the candidates is refused by the trigger even through raw SQL.
5. A context over 16,384 bytes is stored as a `config` artifact with hash = `state_hash`; `context_json` is NULL.
6. `join_outcome` with a made-up id, a receipt without a verdict, a mismatched verdict or another task's receipt raises.
7. `record` reads no clock (spy on `time.time`); same arguments → same id and same row bytes.

**DL.2** (`tests/test_decision_logging.py`)
1. A toy-repo run writes one `route.impl` row, one `pick.role` row per resolved role and one `ladder.step` row per step event; all have propensity 1, mode `rules`, `served_by = "rules"`.
2. Verdict, task events and status are identical with logging on and off.
3. A seeded hidden-check marker (hidden check, failure text, dispute note) appears in no row.
4. `agent/policy.py` is byte-identical; a resumed task writes no duplicate row.

**DL.3** (`tests/test_decisions_cli.py`)
1. The same store exported twice → the same dataset artifact id.
2. The seeded marker appears in no exported byte.
3. A `sensitive` row is skipped without `--allow-class sensitive` and counted in the manifest.
4. A `dataset` experiment row links the artifact to the given commit.
5. `rows_by_mode` matches the exported rows; `ope_usable` is false when any exported row is `rules` or `shadow` (one shadow row among canary rows is enough), true only for an all-canary/promoted export.

**DEC.1** (`tests/test_decide_core.py`)
1. Fuzz (seeded, ≥ 1,000 cases): adversarial `Advice` (unknown keys, negative or non-summing values, floats, NaN, abstain with probs, huge dicts) never yields a choice outside `options`.
2. Abstain, low confidence, backend exception, timeout and exhausted budget → rule default with the named `fallback_reason`; budget → backend not called (spy).
3. Mode comes only from a ledger-promoted policy id; no incumbent, unreadable `policy.json` or version mismatch → `rules`.
4. `state`, `Advice` or environment values claiming a mode change nothing; there is no setter; a `model:` actor cannot promote (ledger CHECK).
5. Canary and promoted propensities equal the section 4 formulas exactly (Fractions) and sum to 1; same key and id → same draw.
6. `decide/` imports nothing from `privacy/`, `oracle/`, `experiments/promotion`, `providers/`, `modelhost`, `runtimes` (AST walk); a model is reached only through `InferenceBackend`.
7. Integer ppm probabilities become `Fraction(ppm, 1_000_000)` exactly; float probabilities are rounded per mille by largest remainder and still sum to 1; a float, NaN or infinity in `scores_raw` is refused by the recorder.

**DEC.1b** (`tests/test_decide_wiring.py`)
1. Toy-repo run: choices, verdict and events byte-identical to before the wiring.
2. Every row carries `policy_id` and `mode`.
3. A planted shadow backend (forced via a promoted `shadow` policy) is called, its advice logged in `shadow_json`, and never acted on, even when it disagrees.
4. The `advise` call sites in `agent/orchestrator.py` are exactly the section 6 points; none is in a privacy, verdict, promotion or rollback function.
5. A `canary` or `promoted` policy for `ladder.step`, or for `pick.role` of a planted judge or verifier role, is treated as `rules` (fallback `policy_unreadable`).

**SEC.1** relies on section 7's import rules; nothing here adds to its list.

## 11. Open questions

1. Closed (coordinator review): the held-out-evaluation floor applies to `shadow` policies too.
2. Should a continuation log its own `pick.role` rows (subject with a run number) when the configured providers changed?
3. The 16 KiB context cap and 5 s default timeout are unmeasured; revisit after the pilot.

Coordinator review applied 2026-11-23.
