# Implementer loop (S8a) and task orchestrator (S8b)

Code: `src/hera/agent/{tools,prompts,loop,policy,orchestrator}.py`, `src/hera/providers/registry.py`,
`src/hera/report.py`, `src/hera/cli.py`. Tests: `tests/test_agent_tools.py`, `tests/test_agent_loop.py`,
`tests/test_provider_toolcalls.py`, `tests/test_registry.py`, `tests/test_policy_ladder.py`,
`tests/test_orchestrator.py`, `tests/test_cli_run.py`, `tests/test_continue.py`,
`tests/test_cli_continue.py`, `tests/test_dispute_cli.py`, `tests/test_report.py`,
`tests/test_summary_cli.py` (helper
`tests/scripted_llm.py`).

**Nothing here has talked to a real model.** Every test runs against a 127.0.0.1 server that plays a
script of replies in the OpenAI-compatible or the Anthropic wire format. Expect small differences on
the first real call (see "First real call" in the README).

## What one attempt is

`run_attempt(conn, task_id=, attempt_seq=, provider=, toolbox=, messages=, max_turns=30, max_tokens=4096)`
runs a conversation between one model and one candidate worktree. The model replies with tool calls;
HERA runs them in the worktree and sends the results back; this repeats until the model calls
`submit` or `dispute`, or something stops it. The recovery ladder across attempts (retry, diagnosis,
escalation), filing disputes and `hera run` are the orchestrator (below); it calls `run_attempt`
repeatedly with a new `attempt_seq`. `replay_messages` rebuilds the conversation of a finished attempt
from its stored turns so a retry can continue it (a call that `submit` cut off gets a fixed "not run"
result, because both wire formats want a result for every call).

## Tools

All paths are relative POSIX paths inside the worktree. `..`, absolute paths, any component named
`.git` (any case) or starting `_hera_`, and symlinks that leave the worktree are rejected, and
writes never go through a symlink at the target. Errors come back as results starting `error:`,
with fixed wording (no exception text, no repository content).

| Tool | Limits |
|---|---|
| `list_files(path=".")` | not recursive, 500 entries, reserved names hidden |
| `read_file(path, start_line=1, max_lines=400)` | 400 lines and 64 KB per call; binary files refused; a line too long for one call is shown cut off, with a notice, and the next call continues at the following line |
| `search(text, path=".")` | literal substring (no regular expressions), 200 hits, excerpt 200 characters, skips symlinks and binary files |
| `write_file(path, content)` | 256 KB; creates parent directories |
| `replace_in_file(path, old, new)` | `old` must occur exactly once; result at most 256 KB |
| `run_command(argv, timeout_s=60)` | in the sandbox with the worktree as cwd, no network, at most 120 s, last 16 KB of stdout+stderr; `{python}` in `argv[0]` is this interpreter and `{node}` is the Node executable found the way the node adapter finds it (`$HERA_NODE`, else `node` on PATH; its install directory is readable in the sandbox, and V8 gets a heap cap instead of an address-space limit); `pytest` runs without its cache directory |
| `run_visible_checks()` | commits the worktree, then calls the injected `verify_visible(commit)`; visible checks only |
| `read_visible_check(path)` | read-only view of the visible check directory |
| `submit(summary, declared_scope, twin_pattern="")` | ends the attempt |
| `dispute(check_id, requirement_id, argument)` | ends the attempt as "disputed" (S8b files it) |

For a task whose check set uses the node adapter, the system prompt and the `run_command` description
are the node variants: rule 2 names `.noderc`, `.npmrc`, `node.config.json` and `package.json` node
options instead of the pytest files, and `{node}` replaces `{python}` as the interpreter hint. They
follow `check_adapter` (`ToolBox(check_adapter=...)`, `initial_messages(check_adapter=...)`, `tool_specs`);
`None`, `"pytest"` or any other name keeps the Python wording. `{python}` and `{node}` both resolve for
every task.

## Statuses

`submitted`, `disputed`, `out_of_turns` (turn limit, or more than 2 MB of tool results sent in one
attempt, or a prompt the provider's context limit refused, which is never resent: reason "context budget"),
`no_progress` (three replies in a row without a tool call; the
first two get a nudge), `blocked` (the gateway refused; the reason is the gateway's fixed notice),
`budget_censored` (a cap was reached; not a failure), `provider_error` (the same turn failed twice).
A crash stores nothing: the row stays `running` and the next call resumes it. For statuses other
than `submitted`/`disputed` the `attempts.summary` column holds the fixed reason; for `disputed` it
holds the dispute as JSON.

## Resume, and why it does not repeat a paid call

Every turn is a row in `turns`: a SHA-256 of the request, the model's reply (stored before any tool
runs), the tool results, a checkpoint commit and the cost. Calling `run_attempt` again for the same
task and attempt number rebuilds each request from the stored history. If its hash differs from the
stored one the run stops with `ResumeMismatch` (changed messages, a different provider or model, an
edited stored reply). Otherwise the stored reply is used and the provider is not called. A turn that
has a reply but no tool results re-runs its tools, after `Worktree.reset_to` puts the worktree back to
the previous checkpoint (so half-finished effects from the crashed run are gone). A finished attempt is
returned as stored.

One window remains: between the provider's answer arriving and the turn row being written. A crash
there loses a reply that was already billed, and the resumed run asks again. That window is a few
statements long and cannot be closed without the provider's cooperation.

## Privacy

Every message to the model goes through the gateway as a labelled segment. Tool results are labelled
by the repository's class (`label_bytes`), exactly like file content, so a sensitive or unknown
repository's results can never go to a remote provider; fixed sentences (errors, acknowledgements) use
the built-in label. The model's own output is labelled by the repository's class too, including the
arguments of its tool calls: they are rendered as a second artefact (`<message id>#calls`) holding the
JSON line of each call and then every string inside the arguments as raw text, so scanners see line
starts exactly as the model wrote them. A tool result or call that a scanner flags blocks the next
request (status `blocked`). The tool definitions in a request are HERA's own fixed text and are not
separate segments.

## Providers from configuration

```toml
[providers.default]
kind = "anthropic"            # anthropic | openai_compat | grok
url = "https://api.anthropic.com/v1/messages"
model = ""                    # exact dated model id
key_env = "ANTHROPIC_API_KEY" # name of the environment variable; the key itself is never in a file
tier = "default"
extra_headers = { "anthropic-version" = "2023-06-01" }
```

`build_providers(config, gateway, ledger, env)` registers a destination for each usable provider and
returns them; a provider with a missing key variable, an empty model, an unpriced tier or an unsafe
setting is left out and `result.absent[name]` says why (never with a key value). Credentials in
`extra_headers` are refused. `hera providers list` shows name, kind, tier, host and whether the key
variable is set. `hera providers check <name>` sends the one fixed prompt "Reply with the single
word: ready" through the gateway and prints the reply, tokens and dollars; exit 0 means it worked.


# The task orchestrator (S8b)

`run_task(conn, TaskSpec(...), providers=, policy=, on_event=)` runs a task from objective to a final
status: it runs attempts, verifies every submitted candidate with the oracle (all checks, the
declared scope and twin pattern from the attempt) and decides the next step with the recovery policy.
Tested mostly with mock providers; the first real run (local Qwen3.5-9B on MLX, toy pilot task) passed on 2026-11-24.

**Candidates and attempts.** A candidate is a worktree `cand/<task>-c<n>`; an attempt is one
`run_attempt` call (`<task>-a<seq>`). A retry is a new attempt on the SAME candidate: its messages are
the previous attempt's full history (rebuilt from the stored turns) plus the oracle's feedback as a
user message, labelled with the repository's class because it quotes repository code. A fresh
candidate is a new worktree and a new conversation. `ToolBox.run_visible_checks` calls a closure over
`oracle.verify(..., include_hidden=False)` on the worktree's commit.

## The ladder (hypothesis H-R1, `agent/policy.py`)

Rungs: (1) a fresh default-tier candidate; (2) retries of that candidate with the oracle's feedback;
(3) one strong-tier diagnosis (one call, no tools, purpose `diagnose`) and a fresh default candidate
whose first message ends with the heading "Diagnosis from a reviewer (advice, may be wrong)"; (4)
escalation: a fresh strong-tier candidate; then stop. A critique or a diagnosis never changes a
verdict; it only changes what the next attempt is told.

| What happened | What happens next |
|---|---|
| `PASS` | task `PASSED` |
| `FAIL`, `REGRESSION` | retry with feedback, at most 2 per candidate; the 2nd only if the set of failing check ids changed since the previous verification, otherwise straight to diagnosis. After the retries: diagnosis, then a fresh default candidate (1 retry), then escalation |
| `OVERFIT` | 1 retry with requirement-level feedback only (requirement ids, no visible-check text); then a fresh candidate from `default_alt` if configured, else the same provider in a new conversation (1 retry); then escalation |
| `TAMPER` | the candidate is discarded, never retried; a fresh candidate (`default_alt` if configured); then escalation |
| `out_of_turns`, `no_progress` | a fresh candidate on the same provider (the context is the problem); then escalation |
| `disputed` | the dispute is filed with `oracle.disputes.open_dispute` (visible checks only) and the task is `AWAITING_DISPUTE`. An unknown or hidden id gets one fixed "Dispute rejected" retry, once; a second rejection counts as `no_progress` |
| `ORACLE_DISPUTED` | `AWAITING_DISPUTE` |
| `UNVERIFIABLE` | `NEEDS_HUMAN` |
| `blocked` (privacy) | stop `BLOCKED_PRIVACY`, unless a local provider exists: one fresh candidate there, and from then on no diagnosis and no escalation |
| `budget_censored` | `BUDGET_CENSORED` (a cap is never a failure) |
| `provider_error` | one move to the next rung (a fresh candidate on `default_alt` if configured, else escalation), then `PROVIDER_ERROR` |
| ladder exhausted | `FAILED` |

Hard limits come from `[recovery]` in hera.toml (`max_retries = 2`, `max_candidates_per_tier = 2`,
`max_turns = 30`, `max_tokens = 4096`); the remaining numbers (retries for the candidate after a
diagnosis: 1, after other fresh default candidates: 1, for the escalated candidate: 0, the progress
rule) are the fields of `policy.Rules`. The per-task dollar cap of the ledger bounds everything.
`decide(state, outcome, caps, limits, rules)` is pure; `tests/test_policy_ladder.py` tests it alone.

## The requirements summary before `hera run`

`hera run` refuses to start a task whose check set was frozen without an approved requirements summary
(see "Requirements summary (S7d)" in [ORACLE.md](ORACLE.md)): no recorded summary, or a summary whose latest
decision is not an approval, exits 2 with the commands that fix it, before any provider is built and before
anything is logged. The only escape is `--without-approved-summary`, which proceeds and records
`"summary": "not approved (override)"` in the routing event (the hash of the approved summary is recorded
there when there is one). The same command refuses a check set that differs from the one the task's first
routing event recorded (exit 2, nothing logged): after an amended check use `hera task continue`, otherwise
start a new task id. `hera task continue` does not ask for a summary again.

The override is recorded on every run that goes on under it, not only the first: a `hera run` that resumes a
task with `--without-approved-summary` logs a `summary_override` event (`via: resume`) before it goes on, and
`hera task continue` (which has no flag) goes on under the override the log already holds and says so
(`summary` in the `continued` event; `summary_override` with `via: continue` when it resumes an interrupted
continuation). A resume that does not use the override records nothing; a finished task is returned as stored.

The requirement lives in the command line, where a person works. `run_task` and `continue_task` do not look
at summaries, so a caller that uses the library directly must enforce approval itself (`TaskSpec.summary` is
only the text the CLI wants in the routing event; `None` records nothing).

## Privacy routing (before any call)

`compute_routing` takes the repository's class from the policy, builds its label and calls
`privacy.gate.permitted_destinations` with the current grants. Per provider role (`default`,
`default_alt`, `strong`, `local`; `select_roles` picks them by name, then by tier): a provider is used
only if its destination is permitted or loopback. If the default provider is not permitted and a
`local`-tier provider exists, the implementer runs there and the diagnosis and escalation rungs that
have no permitted destination are skipped; if neither exists the task ends `BLOCKED_PRIVACY` without
any request. The decision is the first event of the task (`routing`; destination names only, the check-set hash and the summary note). A
personal or proprietary repository has no content hash at this point, so without a grant that names
it routes local-only; the gateway still checks every message again.

## Task events and resume (schema v5, table `task_events`)

`task_events(task_id, seq, at, kind, detail_json)`; kinds: `routing`, `fresh_candidate`, `retry`,
`escalate` (each a plan for the next attempt), `attempt_started`, `attempt_ended`, `verified` (receipt
id, verdict, failing check ids, the feedback that was or would be sent), `diagnosis` (the text, or why
it was skipped), `dispute_filed`, `dispute_rejected`, `stopped` (final status), `continued` (see
"Continuing a stopped task"), `summary_override` (a resume under `--without-approved-summary`), `human_judgement` (see "Judging a PASS"). `tasks.status` follows.

A decision is never stored on its own. `run_task` folds the log: the ladder state comes from
replaying the logged outcomes through `policy.decide`, so the next step is a function of the log. A
crash then continues like this: mid-attempt, `run_attempt` resumes the open attempt (one request per
turn, nothing repeated); after the submit but before the verification, the candidate is verified once;
after the verification, the stored verdict and feedback are used (no second verification) and the
decision is recomputed; after a plan or a diagnosis, the plan is carried out. A task that has
stopped is returned as stored by `run_task` and `hera run`; only `continue_task` / `hera task continue`
goes on after a stop, and only for the stops listed below. The window in which a paid call can still be
repeated is the one described above, for the diagnosis call as for a turn.

**The append is atomic.** `PRIMARY KEY(task_id, seq)` is the uniqueness constraint (no schema change was
needed). `orchestrator._append` runs one `INSERT ... SELECT COALESCE(MAX(seq),0)+1 ...` inside
`BEGIN IMMEDIATE` (or inside the caller's transaction, as `file_dispute` has one) and returns the seq of
the row it just inserted (`last_insert_rowid`), so two connections to the same database file get
unique, gap-free numbers and each learns its own. A second writer waits for the first (SQLite's busy
timeout, 5 s by default) rather than interleaving; a collision, if one ever happened, would raise
`IntegrityError` instead of writing a second row. `tests/test_event_log.py` runs two threads, each with its
own connection, against one file.

**One runner per task.** `run_task` and `continue_task` take an advisory `flock` on
`<directory of state.sqlite>/locks/<hash of the task id>.lock`. A second `hera run` (or `hera task
continue`) of the same task while the first is alive is refused with `TaskBusy` (a `TaskConfigError`: the
CLI prints "error: this task is already being run by another process" and exits 2) before anything is
logged or sent. The operating system drops the lock when its process dies, so after a crash there is no
stale lock and resuming works at once. Different tasks do not block each other. Known limits: the lock
is advisory (a process that does not go through `run_task` ignores it; the append stays atomic
regardless); it needs `fcntl` (macOS and Linux; where it is missing no lock is taken); an in-memory
database takes no lock; the small `locks/*.lock` files are left behind; and `flock` on a network file
system may not exclude another machine.

## Privacy of personal and proprietary repositories: local-only by design

In `hera run`, a repository whose class is personal or proprietary is routed to a local provider only.
This is a design decision, not a missing feature. The user's privacy rule binds an approval to the
exact content hash it was given for, a destination and an expiry. An implementer changes the content
on every turn (its own edits, tool results that quote them, the model's replies), so no approval
given beforehand can cover an agent loop: the text that would be sent does not exist yet when the
approval would have to be made. Without a local provider such a task ends `BLOCKED_PRIVACY` before any
request. A remote model can help on such a repository only through descriptions that a person has read,
sanitised and approved as `declassified` (the mechanism exists in the gateway); building that path into
the orchestrator is not done yet.

## Continuing a stopped task

`continue_task(conn, task_id, spec=, providers=, policy=, max_usd=None, on_event=None)` and
`hera task continue ID [--max-usd X] [--allow-unsandboxed]` go on after a stop that a person or the
clock can have changed. Every other stop (`PASSED`, `FAILED`, `NEEDS_HUMAN`, `BLOCKED_PRIVACY`) is
refused with a message and exit 3; nothing is logged and nothing is sent. So is a stop that still has
no room (below), and a task that has not stopped (`hera run` resumes those). The continuation is one
`continued` event appended after the `stopped` event: the log is append-only, nothing is rewritten.
`run_task` folds the log as before, so a continuation resumes like any run; continuing, crashing and
continuing again repeats no request (`tests/test_continue.py` checks the request bodies).

Caps fail closed. `--max-usd` must be a finite amount above 0, and budget caps and prices in
`hera.toml` must be finite and at least 0 (fractions between 0 and 1): every comparison with NaN is
false, so `nan` (which TOML accepts) would otherwise switch a cap off. The ledger also refuses a NaN
or negative call estimate. Every provider of a task must share one ledger and one gateway, because
a continuation's cap is applied to the ledger the task uses. `--max-usd` given to a continuation is
recorded in the `continued` event whatever the stop was, so an interrupted continuation resumes
under the same cap.

| Stopped as | When it can continue | What happens |
|---|---|---|
| `BUDGET_CENSORED` | The ledger would allow a call now (checked before anything is logged; if not, the message names the cap and the exit is 3). `--max-usd X` replaces the per-task cap for this continuation only and is recorded in the `continued` event; a continuation that is interrupted resumes under that cap, then it is gone. | An attempt that was cut off goes on as a new attempt on the same candidate, in the same conversation, with a fixed "continued" message (no message if the cut-off attempt had never been answered). It does not use up a retry. If the diagnosis call was what the cap refused, the diagnosis is asked again. |
| `AWAITING_DISPUTE` | Only once the dispute is resolved (`hera dispute resolve`); an open dispute refuses. A resolved dispute is used once. | `upheld`: the candidate that disputed gets one retry, told "your dispute was reviewed and the check stands" and to keep working; the ladder then goes on as usual. `check_amended`: the task's check set becomes the new one recorded on the dispute (named in the `continued` event), the last candidate is verified again against it and the ladder goes on from that verdict. `requirement_amended`: the task stops again as `NEEDS_HUMAN`, reason "requirement changed: start a new task". A dispute that was opened outside the run (the verdict was `ORACLE_DISPUTED`, no candidate filed it) is handled like `check_amended` with the same check set: the candidate is verified again. |
| `PROVIDER_ERROR` | A provider for the next rung exists and its destination is permitted for the repository now. | The ladder moves to the next rung it would have used (a fresh candidate on `default_alt`, else the escalation). If no rung is left it refuses. A diagnosis call that failed twice goes on without the diagnosis. |

The routing decision is not recomputed: a provider added after the stop is used only for the rung
the logged routing already allows.

## Disputes

An implementer can dispute a VISIBLE check (`dispute` tool); the orchestrator files it and the task
waits as `AWAITING_DISPUTE`. A person resolves it:

- `hera dispute list [--open]`: id, task, check id, requirement, status, opened time (UTC) and the first
  200 characters of the argument on a line of its own (the argument is model text: shown as one line of
  printable characters). Resolved disputes also show the outcome and the resolver.
- `hera dispute resolve ID --outcome upheld|check_amended|requirement_amended --resolver human:<name>
  [--new-checkset HASH]`. From the command line the resolver must be a person (`human:` and a name).
  `oracle.disputes.resolve_dispute` still applies its independence rule: the resolver may not be the
  check's author model or any model that implemented the task (the models in the task's `attempts`
  rows are all passed). `check_amended` needs the hash of a check set already frozen
  (`hera checks freeze`) for the same task and different from the disputed one; the new set is
  recorded as superseding the old. Refusals (not a person, unknown dispute, already resolved, unknown
  or foreign hash, a hash with an outcome other than `check_amended`) exit 2 and change nothing.

Then `hera task continue TASK` (above).

## The pilot arm (`hera run --arm`)

The S10 pilot runs each gold task twice, in two arms. `--arm hera` (the default) is the loop described
above. `--arm bare` is the same loop with exactly one attempt on the default tier: no retry, no
diagnosis, no second opinion, no escalation and no fall-back to a local provider after a privacy
refusal. The oracle verifies that one attempt exactly as usual; the privacy gateway, the cost caps and
the ledger are untouched. In code it is the recovery limits `max_retries = 0` and
`max_candidates_per_tier = 1` plus `alt`, `strong` and `local` off in the logged `Caps`; the ladder
(`policy.py`) is not forked. (A task continued after a cap stop or an upheld dispute still goes on with
the same candidate: that is the one attempt resuming, not a second one.)

The arm and the recovery settings in force are recorded in the task's `routing` event (`arm`,
`recovery`; no schema change). A task keeps the arm of its first run: `hera run` and `hera task continue`
without `--arm` reuse it, and a conflicting `--arm` is refused (exit 2 for `hera run`, "not continued" for
`hera task continue`, which has no `--arm`: library callers can pass `TaskSpec.arm`) with nothing logged.
Start a new task id for the other arm. A routing event from before the field existed reads as `hera`.

## Tool packs (`hera run --tools`)

A person can connect an outside tool to the implementer as a tool pack (format, approval and the
runtime are in [TOOLS.md](TOOLS.md)). `hera run ... --tools a,b` names at most 8 packs; each name resolves
to the approved pack of that name (the most recently approved if several). An unknown, unapproved or
repeated name, or a ninth, exits 2 with nothing logged. The resolved hashes are `TaskSpec.tools` and are
recorded in the routing event as `"tools": [{"name", "hash", "kind"}]`. The set is fixed for the task like
its check set: `hera run` with a different `--tools` set (or none) is refused (exit 2), and
`hera task continue` takes no `--tools` and reuses the recorded hashes (library callers pass
`TaskSpec.tools = None`).

At each attempt start the orchestrator asks `toolpacks.runtime.offer` about every pack of the task, for
that attempt's destination (local or not), and writes one `attempt_tools` row per pack (offered, or the
fixed reason it was withheld) in the same transaction as the `attempt_started` event, which lists the
offered names in `tools_offered`. Only the offered packs reach the toolbox, and the first system message
then carries the fixed tools sentence (`initial_messages(..., tool_packs=True)`). An http pack's gateway
destination is registered only when it would be offered. A pack rejected mid-task stays in that attempt's
tool list, but its next call is `refused` (the runtime re-checks the decision at every call) and its spec
is labelled `sensitive` at the next attempt start.

A task with a command pack that has `readable_paths` (or a command pack that does not load) is local-only
for every attempt: the routing event says `"local_only": true`, the implementer runs on the `local`
provider (blocked if there is none), diagnosis and escalation are skipped, http packs are withheld
(`task reads private paths`) and text derived from the candidate (the verifier's feedback for a retry and
the diagnosis input with its diff) is labelled `sensitive`. Should a remote attempt arise anyway, such a
pack is withheld from it (`needs the local model`).

## Judging a PASS (`hera task judge`)

The pilot's headline number is the false-pass rate: of the tasks HERA gave a `PASS`, how many a person judged
wrong. The oracle cannot know that, so a person says it:

```
hera task judge TASK --verdict correct|wrong --by human:NAME [--note TEXT]
```

It appends one `human_judgement` event (`verdict`, `by`, `note`, and the `receipt_id` and `commit` that were
judged) to the task's log: no schema change. `--by` must be `human:` plus a name, as in `hera summary approve`.
A task that has not finished as `PASSED` (final status, last verdict `PASS`) is refused (exit 2, nothing
logged). A later judgement of the same task supersedes the earlier one in the report; both stay in the log.

It is a record of a person's opinion and nothing else. It never changes a verdict, an attribution, the ledger,
a receipt or the task's status, and the ladder, the oracle and the privacy gate never read it (the orchestrator
only skips it when it looks for the last step of a task, so a judged task is still "finished"). It is for a person
at the command line: no model, tool, loop or script in HERA calls it (`judge_task` is used by `cli.py` alone, and a
test checks which modules mention it), and nothing a model writes can reach it. Do not wire it to one.

## Reading the report

`hera report [--since YYYY-MM-DD] [--task ID] [--json]` prints the learning ledger: one record per
finished attempt (`report.attempt_records`), joined from `attempts`, `turns`, `task_events`,
`receipts`, `verdicts`, `attributions` and `model_calls`; nothing in a record is model text. `--json`
prints the summary and every record. Nothing is stored separately: it is recomputed on every call.
Every record carries the task's pilot `arm` (`hera` for tasks that recorded none) and the task's latest
`judgement` (`correct`, `wrong` or none; see above).

Use `hera report --html PATH --task ID --since YYYY-MM-DD` to export an HTML table of finished
attempts. Either filter can be used on its own. With both, an attempt must match the task and
have started at or after local midnight on the date. The filtered export shows up to 500
matching attempts with their IDs, start times, and statuses. With no filters, HTML shows the
store dashboard.

- **Rates** are `passed/total (percent)`, always with the counts, and marked `(n<5)` when the total
  is below five. A rate over three attempts is an anecdote; the mark is there so nobody reads it as a
  measurement. Dollar averages carry the mark when they average fewer than five tasks.
- **Pass rate per tier and per model** counts every finished attempt; an attempt that never reached a
  verification (cap, privacy block, provider error, out of turns) counts as not passed. The
  **first-attempt pass rate** looks at attempt 1 of each task only, which is what a user of a single
  model would have got.
- **Verdicts** are the oracle's; attempts that ended without one are listed by their end status.
- **Attribution** covers verdicts other than `PASS` (a pass has none). The **`UNKNOWN` rate** is the
  share of those the deterministic rules could not explain; it is the number to watch, because every
  `UNKNOWN` is a failure HERA cannot learn from. Attempts that never reached a verification have no
  attribution at all and are counted apart.
- **Dollars**: the total is the sum of the cost ledger over the tasks in the report; per task is that
  divided by the number of tasks; **per verified task** divides the same total by the tasks that have a
  `PASS` reached with a sandbox, so the cost of everything that failed is paid for by the passes. A
  `PASS` without a sandbox is not "verified": a hostile candidate could have tampered with it.
- **Passes resting only on in-process checks**: a pytest-only check set can be forged by a candidate
  that patches pytest, so a pass whose requirements rest on such checks alone is weaker. **Verdicts
  reached without a sandbox** is the same warning for isolation.
- **Changes outside the declared scope** counts verified attempts whose stored audit flagged a changed
  path outside the scope the implementer declared.
- **Retries** are attempts that continued a candidate with feedback; "succeeded" passed, "failed"
  reached a verdict that was not a pass. **Diagnosis**: calls, their dollars and how often the next
  candidate (told the diagnosis) passed. **Escalations**: strong-tier candidates and how often they
  passed. The last line says how often an attempt that did not pass was followed by a pass on the same
  task.

- **False-pass rate** (`false_pass` in `--json`, overall and inside each arm of `by_arm`): `wrong/judged`,
  where `judged` is the PASS tasks a person has judged with `hera task judge` and `wrong` those judged wrong,
  with the same counts and `(n<5)` below five judged tasks. The PASS tasks nobody has judged yet are shown
  separately (`PASS tasks not yet judged: N`) and are not in the rate; a rate is only final when that number is
  0. A judgement of a task that did not pass is not counted. This is the one number in the report that rests on
  a person's opinion rather than on HERA's own records.

- **By pilot arm** (last block, `by_arm` in `--json`): for each arm the attempts and tasks, **tasks
  passed** (tasks with a `PASS`), its false-pass rate, the first-attempt pass rate, the `UNKNOWN` attribution rate and the
  dollars per verified task, with the same counts and `(n<5)` marks.

All of these are small numbers until the pilot (S10): read them as a check that the ledger works, not
as conclusions.

## Walkthrough: from a spec to a verdict

1. Write a spec (invented example):

   ```toml
   [[requirement]]
   id = "R-1"
   text = "parse_amount('12.50') returns 12.5"

   [[check]]
   id = "chk-r1-basic"
   requirements = ["R-1"]
   visibility = "visible"          # visible | hidden
   file = "test_parse_amount.py"   # relative to the spec file; a test_*.py, *.test.js|mjs|ts|mts (adapter "node") or *.contract.toml file
   node = "test_basic_amount"
   kind = "new"                    # new | regression (default new)
   runner = "pytest"               # pytest | node | contract (default: the spec's adapter runner)
   ```

   A top-level `adapter = "node"` (default `"pytest"`) in the spec selects the node adapter (JavaScript and
   TypeScript checks on `node:test`, see "Node adapter" in [ORACLE.md](ORACLE.md)); `hera verify` and
   `hera run` pick the adapter from the check set.

2. Write a `SUMMARY.toml` (format in [ORACLE.md](ORACLE.md)) whose requirements equal the spec's, then
   `hera summary import SUMMARY.toml`, read the screen, and `hera summary approve HASH --by human:<name>
   --may-leave-machine yes|no`.
3. `hera checks freeze --task T --repo /path/to/repo --spec spec.toml --summary HASH [--base COMMIT] [--allow-unsandboxed]`
   needs that approved summary (same task, requirements exactly equal to the spec's) and creates the task workspace if needed, runs the checks on the base commit in a scratch store (refusing,
   with exit 3 and per-check health, if any check is flaky or invalid; `--skip-validation` overrides),
   freezes them (storing each check's health in `checks.health`; `--skip-validation` stores `unvalidated`)
   and prints `check-set hash: <hash>`. The repository must be in the privacy policy with
   its class, or it counts as sensitive and no remote provider will be used.
4. `hera providers check <name>` for each provider in hera.toml (the keys come from the environment).
5. `hera run --task T --checkset HASH --objective "..." [--max-usd X] [--arm hera|bare] [--without-approved-summary] [--allow-unsandboxed]` prints each
   event as it happens, then the final status, verdict, dollars, and the `in_process_only` and
   unsandboxed notes of the last verification. Exit 0 for `PASSED`, 3 for any other final status, 2 for
   a configuration error or refusal (no provider for the default tier, unknown check set, no approved summary, a different check set than the task's, no configuration).
6. `hera task status T` prints the summary hash and state, the events and the current status.
7. `hera task judge T --verdict correct|wrong --by human:NAME` for each PASSED task once you have read its change (see "Judging a PASS"); `hera task continue T [--max-usd X]` after a stop that can continue; `hera dispute list|resolve`
   for disputes; `hera report` for the ledger (all described above).
