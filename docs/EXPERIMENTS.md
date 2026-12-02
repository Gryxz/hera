# Experiment ledger

Spec for workstream W2 (units W2.1 to W2.4); W3b and W5 units cite its sections. The fixed
decisions come from the owner (2026-11-22) and `LONG_HORIZON.md` sections 1 and 3; anything
marked **Decision (W2.0)** was chosen while writing this spec and is open to review.

Not to be confused with `src/hera/ledger.py` (the cost ledger) or `src/hera/report.py` (the
"learning ledger" report). New code lives in `src/hera/experiments/`, never in another module
called "ledger".

## 1. Purpose and non-goals

**Purpose.** One local, append-only record of everything that changes how HERA behaves:
- training histories (what ran, step by step, with which inputs);
- parent-child relationships between experiments;
- which worker produced which part of the work;
- evaluation results, always taken from oracle receipts;
- promotion and rollback decisions, with who made them and on what evidence;
- learning trajectories: the order in which incumbents replaced each other for each target.

**Non-goals.**
- No bytes. The ledger stores identifiers; the bytes live in the artifact store (`docs/ARTIFACTS.md`).
- No dependency on MLflow or OpenLineage (README rule 1). An optional exporter may come later.
- No learned component with authority. No model, score model or trained predictor decides a
  promotion or a rollback, and no model-written number is ever evidence.
- No network code. The ledger never leaves the machine; W2 sends nothing.
- Not a replacement for the oracle. Verdicts stay in `receipts` and `verdicts`.

## 2. Vocabulary

Borrowed as words only, so readers who know those tools can map them:

| Here | MLflow | OpenLineage | Meaning |
|---|---|---|---|
| experiment | run | run | One attempt to produce or judge something: a training run, a rule table, a prompt version, a dataset build |
| parent | parent run | parent facet | The experiment this one was grouped under or continued from |
| kind | experiment type | job | What sort of work it is (section 3) |
| config | params | job facet | The config artifact, by hash; never loose key-value pairs |
| event | metric / log | run event | One row in the hash chain (section 4) |
| input / output link | artifact | dataset (input/output) | An artifact hash the experiment read or wrote |
| evaluation | metric | output facet | A pointer to an oracle receipt, nothing more |
| target | registered model | - | The slot a candidate competes for, e.g. `adapter:coder-7b` |
| incumbent | production stage | - | The experiment currently promoted for a target |

## 3. Tables (schema v9)

v7 is trajectory records (W3a.1), v8 the artifact index (W1.3). W2.1 adds the `version < 9` step
to `db.migrate` after the v8 step and sets `SCHEMA_VERSION = 9`, in the same style as v6: one
`executescript("BEGIN;...PRAGMA user_version=9;COMMIT;")`, `IF NOT EXISTS` everywhere, no earlier
step edited. `PRAGMA foreign_keys=ON` is already set on every connection in `src/hera/store/db.py`
(verified), so the foreign keys below are enforced. Every artifact column below is `REFERENCES artifacts(hash) ON DELETE RESTRICT`, and
W2.1 adds each `(table, column)` pair to `REFERENCING_TABLES` in `artifacts/index.py`, so
ledger-referenced artifacts are gc roots and are never collected. `HASH` below means
`TEXT CHECK (length(x) = 64 AND x NOT GLOB '*[^0-9a-f]*')`.

**`experiments`** — one immutable row per experiment.

| Column | Type | Rule |
|---|---|---|
| `id` | TEXT PK | **Decision (W2.0):** `exp-` + `uuid4().hex`. Not content-derived: two runs with the same inputs are still two experiments |
| `parent` | TEXT NULL | `REFERENCES experiments(id)`; `CHECK (parent IS NULL OR parent <> id)` |
| `kind` | TEXT | One of `baseline`, `dataset`, `lora`, `routing`, `prompt`, `rl`, `diloco`, `group` |
| `target` | TEXT NULL | **Decision (W2.0):** `GLOB '?*:?*'` (`adapter:<name>`, `routing:<name>`, `prompt:<role>`); NULL only for `dataset` and `group` |
| `code_commit` | TEXT | 40 or 64 lower-case hex (git SHA-1 or SHA-256) |
| `config_hash` | HASH | The config artifact (kind `config`) |
| `base_model_hash` | HASH NULL | Weights artifact; NULL for `routing`, `prompt`, `dataset`, `group` |
| `dataset_hash` | HASH NULL | Training dataset; for `dataset` kind, the dataset it produced; for `routing`, the pinned report artifact the rates came from |
| `heldout_hash` | HASH NULL | **Decision (W2.0):** the frozen held-out task list (section 7); required for every kind that can be promoted |
| `created` | REAL | Unix time |

Triggers `experiments_no_update` and `experiments_no_delete` raise "experiments are immutable".
`experiments_promotable_has_heldout` (`BEFORE INSERT`) raises when `kind` is in `baseline`, `lora`,
`routing`, `prompt`, `rl`, `diloco` and `heldout_hash` is NULL. A parent cycle cannot form: the
parent must already exist (foreign key), a row cannot name itself (CHECK), and rows never change.
`store.create()` still walks the parent chain (depth cap 64) and refuses a deeper or looping chain.

**`experiment_events`** — append-only, hash-chained (section 4).
`seq INTEGER PRIMARY KEY AUTOINCREMENT, experiment_id TEXT NOT NULL REFERENCES experiments(id),
at REAL NOT NULL, type TEXT NOT NULL, payload_json TEXT NOT NULL, prev_hash TEXT NOT NULL,
this_hash TEXT NOT NULL`. `type` is one of `created`, `started`, `metric`, `checkpoint`, `linked`,
`contribution`, `evaluation`, `decision`, `finished`, `failed`, `censored`, `note`. A `metric`
payload is `{"step":int,"name":str,"value":number}` (the training history). **Decision (W2.0):**
a free event's `payload_json` (`started`, `metric`, `checkpoint`, `finished`, `failed`, `censored`,
`note`) is at most 4 KiB and holds only identifiers, numbers and short names, never task text, file
contents or paths. A row event (`created`, `linked`, `contribution`, `evaluation`, `decision`)
carries its stored row, so a decision citing many evaluations can be larger: its cap is 1 MiB
(schema v14, which rebuilt the table keeping every `seq` and hash). Both caps are enforced by
`hera.experiments.store` and by the table's CHECK. Triggers `experiment_events_no_update` /
`_no_delete` / `_no_replace`.

**`experiment_artifacts`** — input and output links. `experiment_id` (FK), `role` (`input` or
`output`), `name` (short: `adapter`, `checkpoint`, `train-split`, `heldout`, `rules`, `prompt`,
`eval-output`, …), `hash` (HASH, FK artifacts), `at`. Primary key `(experiment_id, role, name, hash)`.
Append-only triggers. **Decision (W2.0):** the same hash may be an output of more than one
experiment (deterministic reruns); lineage shows every producer.

**`worker_contributions`** — `id INTEGER PK AUTOINCREMENT`, `experiment_id` (FK), `worker_id`
(the `<id>` of the artifact origin `worker:<id>`), `lease_id TEXT NULL` (no foreign key until v10
creates `leases`), `role` (`rollout`, `train-shard`, `eval-run`, `inference`), `input_hash` (HASH,
FK), `output_hash` (HASH NULL, FK; kind `worker-output`), `started`, `finished`, `receipt_id TEXT
NULL REFERENCES receipts(id)` (set when the coordinator re-ran verification, README rule 5).
Append-only. A contribution is data: it is never evidence for a decision by itself.

**`evaluations`** — `id INTEGER PK AUTOINCREMENT`, `experiment_id` (FK), `subject_hash` (HASH, FK:
the adapter, prompt or rule table that was loaded), `purpose` (`heldout` or `live`), `task_id`,
`receipt_id TEXT NOT NULL REFERENCES receipts(id) ON DELETE RESTRICT`, `at`.
`UNIQUE (experiment_id, subject_hash, receipt_id)`. Append-only.
- **There is no score, verdict or metric column.** The verdict is always read by joining
  `verdicts` on `receipt_id`, so nothing a model writes can enter as a result, and the ledger can
  never disagree with the oracle.
- Trigger `evaluations_need_receipt` (`BEFORE INSERT`) raises "evaluation needs an oracle receipt"
  unless a `receipts` row with that id exists, has the same `task_id`, and has a `verdicts` row.
- `records.add_evaluation` also refuses a `heldout` evaluation whose task is not in the
  experiment's held-out list (it reads the artifact; SQL cannot).
- **Decision (W2.0):** v9 makes cited receipts and verdicts immutable. SQLite triggers cannot
  combine events, so each table gets two triggers: `receipts_referenced_no_update` and
  `receipts_referenced_no_delete`, and `verdicts_referenced_no_update` and
  `verdicts_referenced_no_delete` (`BEFORE UPDATE` and `BEFORE DELETE` separately; they raise when an
  `evaluations` row cites the receipt). The only current oracle writes are `INSERT OR IGNORE` in
  `src/hera/oracle/verify.py`, so this changes no current behaviour and is safe.
- **Receipt-to-subject binding (coordinator review):** an evaluation may cite only a receipt whose
  `subject_hash` equals the candidate's artifact hash (the evaluation's `subject_hash`), not merely
  one with the same `task_id`. `evaluations_need_receipt` checks this too, and `records.add_evaluation`
  also checks that `subject_hash` is an `output` link of the experiment. A receipt for a different
  artifact is refused.
- **Dispute supersession (coordinator review):** evaluations stay append-only. For each
  `(experiment, task)` the newest receipt supersedes older ones. Newest per task:
  `SELECT e.* FROM evaluations e WHERE e.experiment_id = ? AND e.id = (SELECT MAX(e2.id) FROM
  evaluations e2 WHERE e2.experiment_id = e.experiment_id AND e2.task_id = e.task_id)`.
  `decide` reads only these rows, so the "any `ORACLE_DISPUTED` → `hold`" rule (section 6) applies
  to the newest receipt per task only; a re-verified task clears an old dispute.

**`decisions`** — `id INTEGER PK AUTOINCREMENT`, `target`, `action` (`promote` or `rollback`),
`experiment_id` (FK; the experiment that becomes incumbent), `previous_id` (FK NULL; the incumbent
it replaces), `actor TEXT CHECK (actor GLOB 'human:?*' OR actor GLOB 'rule:?*')`, `rule_result_json`
(what `decide` returned: action, reasons, counts), `thresholds_json` (canonical), `evidence_json`
(sorted evaluation ids), `chain_head` (the chain head BEFORE the decision's own event, i.e. the newest `this_hash` when the decision was computed), `overridden`
(0/1), `note`, `decided_at`. Append-only.
- Trigger `decisions_promote_floor` (`BEFORE INSERT`, action `promote`) raises unless the experiment
  has an `output` link and at least one `heldout` evaluation whose verdict is `PASS`. This is the
  hard floor that no actor, human or rule, can pass.
- Trigger `decisions_rollback_floor` raises unless the experiment named was promoted for the same
  target by an earlier decision.
- The incumbent of a target is `experiment_id` of its newest decision. No other table says so.

## 4. Hash-chain rule

The same pattern as `privacy/translog.py`, one chain over the whole `experiment_events` table:
- `GENESIS = "0" * 64`. `this_hash = sha256(prev_hash + body)`, where `body` is
  `json.dumps([at, experiment_id, type, payload_json], sort_keys=True, separators=(",", ":"))`
  and `payload_json` was itself written with `sort_keys=True, separators=(",", ":"),
  allow_nan=False`. The digest is over the stored text, so reading it back reproduces it.
- `append` reads the last `this_hash` and inserts inside one `BEGIN IMMEDIATE` transaction.
- **Every ledger row has an event written in the same transaction** (**Decision (W2.0)**):
  creating an experiment writes `created` with the row's columns as payload; a link writes
  `linked`; a contribution, evaluation or decision writes an event carrying its row id and columns.
- `verify(conn) -> (ok, first_bad_seq)` recomputes the chain and also checks that every row of the
  five other tables matches the payload of its event. So an edited row is detected even if
  someone drops a trigger with a SQLite shell. Like translog, it is not proof against someone who
  controls the machine.
- Deleting the newest events is not visible from the chain alone; `decisions.chain_head` anchors
  the chain at each decision, and `hera exp show` prints the current head.

## 5. Authority rules

1. Only `human:<name>` and `rule:<id>` actors can write a decision (CHECK plus recorder).
2. A `rule:` decision is accepted only if the recorder re-runs `decide` on the stored evidence
   and thresholds and gets `promote` (or `rollback_due` gets true); otherwise it is refused.
   Rule ids carry a version, e.g. `rule:promote-v1`, `rule:rollback-v1`, `rule:routing-v1`.
3. A `human:` actor may promote a candidate that `decide` held or rejected only with an explicit
   override; the row stores `overridden = 1` and the rule result beside it. No override passes the
   floor in section 3 (lineage row, passed held-out evaluation).
4. Evidence is only oracle verdicts reached through `evaluations.receipt_id`. Training metrics,
   teacher reviews, worker self-reports and model outputs are data for people to read, never
   inputs to `decide`.
5. `src/hera/experiments/` imports nothing from `providers/` or `agent/` (static test). `agent/`
   may call into `experiments/`, never the other way.
6. **No adapter may be used without a lineage row and a passed evaluation.** `usable(conn, hash,
   purpose, experiment_id, task_id)` returns true only when `hash` is an `output` link of an
   experiment and that experiment is the incumbent of its target. **Decision (W2.0), narrowed by
   the coordinator review:** the one exception is `purpose="evaluation"`, allowed only when all of
   these hold: the experiment is `finished`; `task_id` is in that experiment's frozen held-out
   list; and the run happens in a scratch worktree whose output is never applied or merged. A
   static test checks that only the W5.B3 evaluation module passes `purpose="evaluation"`. Every
   other purpose keeps the full lineage and passed-evaluation floor.

## 6. Promotion and rollback

`decide(evidence, incumbent, thresholds) -> Decision(action, reasons)` is a pure function in
`experiments/promotion.py`: no database, no clock, no randomness. `action` is `promote`, `hold`
or `reject`. `evidence` and `incumbent` each hold: lineage present (bool), finished (a `finished`
event, not `failed` or `censored`), `heldout_hash`, and one `(task_id, verdict)` per held-out task.
Several receipts for one task count as `PASS` only if all are `PASS` (default-deny).

Rules, in order (the first that applies wins):
1. No lineage row, or not finished → `reject`. A `censored` run is not a failure (README rule 7),
   but it is not promotable.
2. Any `TAMPER` verdict → `reject`.
3. No incumbent → `hold` ("a human must promote a baseline first"). Every target starts with a
   `baseline` experiment promoted by `human:`. Its `output` link is the thing in use today (for
   adapters: the base weights; for routing or prompts: the current table or prompt artifact), so
   it meets the same floor as any candidate.
4. Candidate and incumbent evaluated on different `heldout_hash` → `hold`.
5. Any `ORACLE_DISPUTED` verdict on the newest receipt of a task (section 3) → `hold` until the dispute is resolved and re-verified.
6. Fewer than `min_tasks` tasks, or coverage (tasks with a verdict on both sides / held-out
   tasks) below `min_coverage` → `hold`. `UNVERIFIABLE` counts as not passed.
7. Pass-rate gain below `min_gain`, or more than `max_new_failures` tasks the incumbent passes and
   the candidate fails, or the one-sided exact sign test on the discordant tasks (`math.comb`)
   above `max_p_value` → `hold`.
8. Otherwise → `promote`.

`rollback_due(live_new, live_previous, thresholds) -> bool` (pure): true when the incumbent's
`live` pass rate over its first `rollback_window` live tasks is below the previous incumbent's
last `rollback_window` live tasks by more than `rollback_margin`. Open disputes leave the verdict
unknown and hold rule-based rollback while either window contains one. Rule-based promotion already
holds on an open dispute under rule 5. A `human:` may roll back at any time. A rollback restores
the previous experiment's outputs byte for byte, because the
experiment's `output` links point at the same artifacts.

**Default thresholds (owner-tunable; stored in every decision row):**

| Name | Default | | Name | Default |
|---|---|---|---|---|
| `min_tasks` | 20 | | `max_p_value` | 0.10 |
| `min_coverage` | 0.90 | | `rollback_window` | 20 |
| `min_gain` | 0.02 | | `rollback_margin` | 0.20 |
| `max_new_failures` | 2 | | | |

All thresholds are owner-tunable. `rollback_window` was 10 and `rollback_margin` 0.15 before the
coordinator review. `min_gain` and the sign test stay. At 20 tasks the one-sided sign test needs
about 4 to 0 discordant tasks (p = 0.0625; 3 to 0 gives 0.125), which is already a gain of at
least 0.20, so `min_gain` 0.02 rarely binds.

## 7. Held-out split

The held-out split is by task (W3b.1 hashes the task id) and is frozen as an artifact before
training: canonical JSON `{"format":"hera-heldout/1","tasks":[sorted task ids]}`, kind `dataset`.
`store.create()` refuses a promotable experiment whose `heldout_hash` is not indexed, or was
indexed after the experiment's `created`. W3b.1 guarantees no task is on both sides; the ledger
refuses held-out evaluations for tasks outside the list (section 3).

## 8. Lineage query

`lineage(conn, hash_or_id)` starts from an adapter hash (the experiments that output it) or an
experiment id, then follows, up to depth 64:
- the parent chain, with a recursive CTE:
  `WITH RECURSIVE c(id, parent, d) AS (SELECT id, parent, 0 FROM experiments WHERE id = ?
  UNION ALL SELECT e.id, e.parent, c.d + 1 FROM experiments e JOIN c ON e.id = c.parent
  WHERE c.d < 64) SELECT * FROM c`;
- each of `base_model_hash`, `dataset_hash`, `config_hash`, `heldout_hash` and every `input` link
  to the experiments that output that hash (for a dataset, the `dataset` experiment with its
  filter config and commit), recursively;
- a hash no experiment produced is a root (an imported base model, a hand-written config).
It returns a tree of nodes (experiment rows, artifact hashes with kind and label) that ends at
base model, dataset, config and commit, plus the decisions for each experiment's target.
`hera exp lineage` shows each experiment in full only once per tree: a later mention of the same
experiment prints as `(shown above)` in text, and as `{"experiment": ..., "seen": true}` in `--json`
output, so a long chain that shares producers stays small.

## 9. CLI (W2.4)

- `hera exp list [--kind K] [--target T]` — id, kind, target, created, status (newest of
  `started`/`finished`/`failed`/`censored`), and `*` on incumbents. With `--target`, the promotion
  history in order: the learning trajectory of that target.
- `hera exp show ID` — the row, links, contributions, evaluations with verdicts joined from the
  oracle, decisions, metric summary (first and last value per name), chain status and head hash.
- `hera exp lineage HASH|ID [--json]` — the section 8 tree as indented text.
- `hera exp promote ID --by human:<name>|rule:<id> [--override] [--note TEXT]` — prints the
  `decide` result and thresholds; records only as section 5 allows. Exit 0 recorded, 3 refused.
- `hera exp rollback TARGET [--to ID] --by human:<name>|rule:<id> [--note TEXT]` — `--to`
  defaults to the previous incumbent. Exit 0 recorded, 3 refused.

## 10. How W3b and W5 use it

- **W3b.2 dataset build:** one `dataset` experiment: `config_hash` = the filter settings,
  `code_commit`, `dataset_hash` = the dataset manifest, outputs `train-split` and `heldout`.
- **W5.A2 routing:** each rule-table change is a `routing` experiment (target `routing:stage-a`),
  input the pinned report artifact, output the rule table; promoted only through section 6 by
  `rule:routing-v1` or a human. The loader (`decide/rules.py`) recomputes the table from that
  single `report` input (`table_from_report`, via `read.usable(derived=...)`) and refuses it unless
  the bytes match exactly, and the table's label must be exactly the class derived from the report's
  (the strictest input, as `privacy.labels.derive`; W5.A2c). **W5.A3 prompts:** `prompt` experiments, output the prompt
  artifact; rollback restores it byte for byte. W5.A1 lessons cite receipts directly, not the ledger.
- **W5.B1/B2 runners:** create a `lora` experiment before training (refuse a dirty worktree),
  write `started`, `metric`, `checkpoint`, then output `adapter` and `finished` (or `censored`).
  A run on the PC counts as a worker contribution. **W5.B3** writes `heldout` evaluations from
  receipts only. **W5.B4** loads an adapter only when `usable()` says so.
- **Stage C:** `rl` experiments; each rollout batch is a `rollout` contribution, rewards come from
  receipts. **DiLoCo** (if approved): `diloco` with `train-shard` contributions.

## 11. Acceptance lists (test-checkable)

**W2.1 schema v9 and store** (`tests/test_experiments_store.py`)
1. A v8 database migrates to v9 with existing rows unchanged; a v6 database migrates through v9.
2. `UPDATE` and `DELETE` on `experiments`, `experiment_events` and `experiment_artifacts` raise.
3. A self-parent is refused; a chain deeper than 64 or a parent that does not exist is refused.
4. A bad `kind`, `target`, `code_commit` or hash, or an artifact hash not in `artifacts`, is refused;
   a promotable kind without `heldout_hash`, or with one indexed after `created`, is refused.
5. `verify` passes on a fresh chain; editing one event's `payload_json`, or one `experiments` row
   with its triggers dropped, makes it return `(False, seq)` at the right row.
6. `gc --apply` keeps every artifact named by any ledger column (the real tables, not a stand-in).

**W2.2 contributions and evaluations** (`tests/test_experiments_records.py`)
7. An evaluation whose `receipt_id` has no `receipts` row, a different `task_id`, or no `verdicts`
   row is refused; there is no column into which a score can be written (schema introspection).
8. A `heldout` evaluation for a task outside the held-out list is refused.
9. Once cited, updating or deleting the `receipts` or `verdicts` row raises; test `UPDATE` and
   `DELETE` separately on both tables (four triggers). An uncited receipt can still be inserted.
   `PRAGMA foreign_keys` is 1 on a fresh connection.
10. Each insert writes exactly one event in the same transaction; a failed event write leaves no row.
10a. Receipt-to-subject binding: an evaluation citing a receipt with the same `task_id` but a
    different `subject_hash` than the evaluation's is refused (trigger and recorder); a matching
    one is accepted; a `subject_hash` that is not an `output` link of the experiment is refused.
10b. Supersession: with an old `ORACLE_DISPUTED` and a newer `PASS` receipt for one task, the
    newest-per-task query returns only the `PASS`; both rows remain in `evaluations`.

**W2.3 promotion** (`tests/test_experiments_promotion.py`)
11. Same input → same `Decision`, across 100 shuffles of the evidence order.
12. Table-driven test: one case per rule in section 6, including censored, TAMPER, disputed, low
    coverage, sign test just above and below `max_p_value`.
13. An adapter with no lineage row or no passed evaluation cannot be promoted, even by `human:`
    with `--override` (trigger and recorder both refuse). Actors without `human:`/`rule:` are refused.
14. A `rule:` promotion whose evidence `decide` holds is refused; `rollback` to a never-promoted
    experiment is refused; rollback makes `usable()` true for the previous adapter only.
15. Static test: `src/hera/experiments/` imports nothing from `providers/` or `agent/`.
15a. `usable(..., purpose="evaluation", ...)` is true only for a `finished` experiment, a task in
    its held-out list, and a scratch worktree; false for an unfinished experiment, a task outside
    the list, or any other purpose without incumbency. Static test: only the W5.B3 evaluation
    module passes `purpose="evaluation"`.
15b. `decisions.chain_head` equals the chain head before the decision's own event (the decision
    event's `prev_hash`).
15c. `decide` holds on a disputed newest receipt and ignores a disputed older one; defaults are
    `rollback_window` 20 and `rollback_margin` 0.20.

**W2.4 CLI** (`tests/test_cli_exp.py`)
16. `lineage` prints the chain from an adapter back to base model, dataset, config and commit.
17. `promote` and `rollback` exit 3 and record nothing when refused; `list --target` shows the
    incumbents in decision order; `show` prints chain status and head hash.

## 12. Open questions

1. Are the default thresholds right for held-out sets of 20 to 50 tasks, and should the sign test
   stay in or be replaced by a fixed margin only?
2. The narrowed evaluation-mode exception in section 5 rule 6: acceptable, or should candidates be
   evaluated only through a separate, non-serving model host process?
3. v9 adds immutability triggers to the oracle's `receipts` and `verdicts` rows once cited. Is
   that acceptable inside W2, or should it be its own oracle unit?
4. Should v10 add a foreign key or trigger from `worker_contributions.lease_id` to `leases`?
5. Should `reject` results also be recorded as decision rows (so refused promotions are visible),
   or are events enough?
6. Is the head printed by `hera exp show` enough against tail deletion, or should `hera status` show it?

Coordinator review applied 2026-11-22.
