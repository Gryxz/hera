# The pilot runbook (step S10)

This is the path from a fresh machine to the three pilot numbers. Each step is one command. After it, "you
should see" says what a good result looks like. Where the output was captured from the real tool it is pasted
(trimmed); where it could not be run in the environment the page was written in, the step says **not run here**
and gives the shape taken from the source code instead.

Companion files: `examples/pilot/` (a toy task you rehearse first, templates, and
`examples/pilot/GOLD_TASK_GUIDE.md` on choosing the eight tasks).

## Ground rules (from README.md, "Rules")

- **The API key lives in an environment variable and nowhere else.** Never in `hera.toml`, never in a
  repository, never in a note or chat that is saved. `hera.toml` holds only the NAME of the variable.
- **Public repositories only.** The pilot sends code to a model provider. Only use a repository that is
  public on the internet, and list it as `public` in your local policy file. A repository with no entry counts
  as sensitive and HERA will refuse to send it anywhere.
- **A person approves the requirements summary.** `hera summary approve` is run by you, after reading the
  screen. Do not let a model, a script or an assistant run it for you.
- **Nothing private goes into the repository.** `hera.toml`, `policy/` and any key stay in your own `~/.hera`.
- **Caps:** $3 per task, $4 per day, $45 per month (10% of the month is held in reserve, so sends stop at
  about $40.50). Hitting a cap is not a failure; the task ends as `BUDGET_CENSORED` and can be continued.

## Which machine

- **Mac (M1 Pro 16 GB):** supported. Uses Apple's `sandbox-exec`, which is already there. Note: the macOS
  sandbox has so far run only in the project's automated tests (`docs/SANDBOX.md`); you are its first
  hands-on user, so report anything odd.
- **Windows PC:** HERA's sandbox supports macOS and Linux only, so on Windows run everything inside **WSL2**
  (Ubuntu) and follow the Linux/Mac commands in that Ubuntu window. Do not run HERA from PowerShell.
- Needs Python 3.11 or newer and git. The core uses no extra Python packages.
- **Never use `--allow-unsandboxed` in the pilot.** It switches off isolation, and a verdict reached that way
  is not counted as "verified" in the report. It exists only for rehearsals on machines with no sandbox.

---

## Part A: set up (once)

### Step 1. Get Python and git

Mac: open Terminal and run:

```
python3 --version
```

You should see: `Python 3.11.x` or higher (3.12 or 3.13 is fine). If it prints 3.9 or 3.10, or asks to install
developer tools, install Python from python.org (or `brew install python@3.12`) and run `xcode-select --install`
for git; then run this step again. *Not run here (this page was written on Linux, Python 3.13.18, git 2.43.0).*

Windows: open PowerShell as administrator and run `wsl --install -d Ubuntu`, restart when asked, open the
**Ubuntu** app, then in Ubuntu run
`sudo apt update && sudo apt install -y git python3 python3-venv bubblewrap` and then the command above.
`bubblewrap` is the Linux sandbox. If a later step says the sandbox is unavailable, stop and send that message
to the developer (see "What to copy back"); recent Ubuntu releases restrict the feature bubblewrap needs and
there is a one-line fix, but it is not verified here. *Not run here.*

### Step 2. Download HERA and install it

```
git clone https://github.com/Gryxz/hera && cd hera && python3 -m venv .venv && . .venv/bin/activate && pip install -e ".[dev]"
```

You should see: a lot of lines ending in `Successfully installed hera-0.1.0.dev0 ...` (plus pytest and its
helpers). Your prompt now starts with `(.venv)`. Every new terminal window needs `cd hera && . .venv/bin/activate`
again before any `hera` command. (If the repository is private, the developer will give you a copy instead.)

### Step 3. Check that the tests pass on your machine

```
pytest -q
```

You should see: a column of dots and, at the end, `... passed` with no `failed`. On Linux as root with no sandbox
it once printed `1895 passed, 11 skipped in 409.49s (0:06:49)`, when there were fewer tests. The README now counts
about 4,900 tests, some of which skip where no sandbox mechanism exists, so on a Mac expect about `4,900 passed`
with few skips. It takes several minutes.
If anything says `failed`, stop and send the last 30 lines to the developer; do not start the pilot.

### Step 4. Create HERA's home folder

```
hera init
```

You should see: `initialised /Users/<you>/.hera` (Mac) or `initialised /home/<you>/.hera` (WSL2). Real output
(scratch home): `initialised /tmp/pilot-e2e/home`.

### Step 5. Create hera.toml from the example

```
cp config/hera.example.toml ~/.hera/hera.toml
```

You should see: nothing (no news is good news). Now open `~/.hera/hera.toml` in a plain-text editor
(`nano ~/.hera/hera.toml`; save with Ctrl+O, Enter; leave with Ctrl+X) and change **only** these:

1. Under `[providers.default]`, set `model = "..."` to the exact, dated model id from your provider's model list
   (copy it character for character). Keep `kind`, `url` and `extra_headers` as they are for Anthropic. For
   another provider, `kind = "openai_compat"` and its chat-completions `url`; see `docs/PROVIDERS.md`.
2. Keep `key_env = "ANTHROPIC_API_KEY"` (or whatever name you like). This is the NAME of a variable, not the key.
3. Under `[prices.tiers.default]`, set `input` and `output` to that model's price in US dollars per million
   tokens from the provider's pricing page today, and set `as_of` under `[prices]` to today's date. The numbers
   in the example are placeholders. HERA's dollar totals, and therefore every cap, are only as good as these.
4. Leave `[budget]` as it is ($3 / $4 / $45).

With only one provider, HERA skips the "strong model" rungs (diagnosis and escalation), as the events list will
show (`skipped rungs: diagnosis, escalation`). That is fine for the first pilot pass.

### Step 6. Put the key in your terminal session (not in a file)

Mac (zsh), Terminal. This form asks for the key without showing it and keeps it out of your command history:

```
read -rs "ANTHROPIC_API_KEY?Paste the key, press Enter: "; export ANTHROPIC_API_KEY
```

Windows: do this in the **Ubuntu** (WSL2) window, which uses bash, so the line is slightly different:

```
read -rsp "Paste the key, press Enter: " ANTHROPIC_API_KEY; export ANTHROPIC_API_KEY
```

If you start from PowerShell 7 instead, the form is `$env:ANTHROPIC_API_KEY = Read-Host -MaskInput`, but that
variable only reaches WSL if you also run `$env:WSLENV = "ANTHROPIC_API_KEY"` and then `wsl` from that same
window. The simplest correct way on Windows is the Ubuntu form above. (The bash `read` form was run here and
works; the zsh and PowerShell forms were **not run here**.)

You should see: nothing, then the cursor on a new line. The variable lasts until you close the window, so set
it again in each new window. Do not add it to `.zshrc`, `.bashrc` or any other file, and do not paste the key
anywhere else (a plain `export ANTHROPIC_API_KEY='...'` also works, but your shell saves that line in its
history file). HERA never prints the key.

### Step 7. Check HERA sees the provider and the key

```
hera providers list
```

You should see one line per provider, ending `key present: yes`. Real output (with a stand-in key):

```
default  kind=anthropic  tier=default  host=api.anthropic.com  key present: yes
```

If it says `key present: no`, the variable is not set in this window (redo Step 6). Note that this command does
not tell you whether `model` is filled in; the next step does.

### Step 8. Make the first real call (costs a fraction of a cent)

```
hera providers check default
```

You should see three lines (**not run here**: no key and no network by design; shape taken from `cli.py`):

```
reply: ready
tokens: 14 in, 5 out
cost: $0.000078
```

(The numbers will differ.) Then `hera status` should show `model calls: 1` and the spend. If it fails, see
"When something fails". Real outputs of the failure we could trigger here, with no key set:

```
error: provider 'default' is not available: environment variable ANTHROPIC_API_KEY is not set
```

### Step 9. Tell HERA the repository is public

```
cp config/policy.example.toml ~/.hera/policy/policy.toml
```

Open `~/.hera/policy/policy.toml` and make its one entry describe your task repository, for example:

```
[[repo]]
id = "some-public-lib"
path = "~/pilot/some-public-lib"
class = "public"
```

`path` is where you cloned the repository (Step 12). `class` must be `public`, and the repository must really be
public. Leave the deny-list part commented out. You should see: nothing now; Step 16 confirms it.

---

## Part B: rehearse on the toy task (no model, no money)

Do this once before any real task. It proves your install works and shows what each output looks like. It uses a
scratch home, so it touches nothing of yours.

### Step 10. Run the offline rehearsal

```
bash examples/pilot/offline_check.sh
```

On a Mac or in WSL2 with a working sandbox you should see, in order, `toy repository ready: ...`,
`initialised ...`, `approved 3d20c0429aa4... by human:rehearsal; text may leave the machine: no`, seven `check ...: valid`
lines, `check-set hash: 2298aaed14c5a9d1d2a565c4846a63930e7df6b32b2b487d8a27a622177c0ba1`, then
`verdict: PASS` for the correct candidate and `verdict: OVERFIT` for the wrong one. The two hashes are always
the same; commit hashes differ.

**Run here with `UNSANDBOXED=1`** (a root container with no sandbox; the only difference is extra `note:`
lines saying the run was not isolated). Real output, trimmed:

```
check chk-r1-basic: valid (missing_feature: errors because the feature does not exist yet)
check chk-r4-word-count: valid (regression_passes: passes before the change)
check hid-r1-digits: valid (fails_before_change: fails before the change)
summary: 3d20c0429aa4 (approved)
check-set hash: 2298aaed14c5a9d1d2a565c4846a63930e7df6b32b2b487d8a27a622177c0ba1
== hera verify: candidate correct (expect: PASS)
verdict: PASS
attribution: none
== hera verify: candidate overfit (expect: OVERFIT)
verdict: OVERFIT
  reason: requirement not satisfied in an unseen case: R-2
attribution: IMPL_OVERFIT (confidence high, rule unseen_case_failed)
```

Without `UNSANDBOXED=1`, the sandbox-dependent steps (`checks freeze` and `verify`) were **not run here**; on
this machine they stop with `error: SandboxUnavailable: no sandbox mechanism available; pass
allow_unsandboxed=True ...` (exit 2), which is exactly what you would see on a Linux box without bubblewrap.

---

## Part C: one real task (repeat for each of the eight)

Pick a task with `examples/pilot/GOLD_TASK_GUIDE.md`. Each gold task is run twice, once per arm, under two task
ids: `gold-01-bare` (`hera run --arm bare`: one attempt, no retry, no diagnosis, no escalation) and `gold-01-hera`
(`--arm hera`, the default: the whole ladder). A summary and a check set belong to one task id, so Steps 13 to 17
are done once per id: write the files once, copy `SUMMARY.toml` for the second id and change its `task =` line
to the new id (the hash changes, so it needs its own approval in Step 15), and pass the matching `--task`. Below,
`TASK`, `REPO`, `BASE`, `SUMHASH` and `CSHASH` are things you replace; `TASK` is the id of the arm you are on.

### Step 11. Make a folder for the task and copy the templates

```
mkdir -p ~/pilot/TASK && cp examples/pilot/SPEC.template.toml ~/pilot/TASK/SPEC.toml && cp examples/pilot/SUMMARY.template.toml ~/pilot/TASK/SUMMARY.toml
```

You should see: nothing.

### Step 12. Clone the public repository and note the base commit

```
git clone https://github.com/OWNER/REPO ~/pilot/REPO && git -C ~/pilot/REPO log -1 --format=%H
```

You should see: git's clone messages, then one line of 40 characters (letters a-f and digits). If you chose a
merged fix as the task, check out the commit just before it first (`git -C ~/pilot/REPO checkout PARENT`) and use
its full hash as `BASE`. Write `BASE` in your table. (The path must match Step 9.)

### Step 13. Write SPEC.toml, the check files and SUMMARY.toml by hand

Edit `~/pilot/TASK/SPEC.toml` and `~/pilot/TASK/SUMMARY.toml` and put the check files in the same folder. Use
`examples/pilot/SPEC.toml` and `examples/pilot/SUMMARY.toml` as the worked example; every field is explained in
its comments. The things people get wrong:

- `SPEC.toml` says `[[requirement]]` (singular); `SUMMARY.toml` says `[[requirements]]` (plural).
- Every requirement's `id` and `text` must be identical in both files.
- A check file holds checks of one visibility and one kind only (visible or hidden; pytest or contract).
- Put hidden checks in a `*.contract.toml` file where you can (`docs/ORACLE.md`); see the example.
- `SUMMARY.toml` `questions` must each have an `answer`, or approval is refused.

You should see: nothing yet; the next steps read these files.

### Step 14. Import the summary and read the screen

```
hera summary import ~/pilot/TASK/SUMMARY.toml
```

You should see the hash first and then one screen (real output for the toy task):

```
summary hash: 3d20c0429aa476b797f5363034cc672b8b1bee11b569341325043b1e8c4920c0
Requirements summary: toy-slugify
Outcomes        1. A piece of text can be turned into a clean web-address-style slug
...
Requirements    R-1    high    [outcome 1] slugify('Hello, World!') returns 'hello-world'
                R-4    medium  word_count is unchanged
hash 3d20c0429aa4 | NOT APPROVED
```

Copy the whole 64-character hash; it is `SUMHASH`. If a line is cut with `...` and the title says `(cut: --full)`,
shorten it or read it with `hera summary show SUMHASH --full`. Editing the file and importing again makes a new
hash and needs a new approval. An error here names the field (for example
`error: requirements[4]: confidence: must be 'high', 'medium' or 'low'`) and never echoes your text.

### Step 15. Approve the summary (you, a person, after reading it)

```
hera summary approve SUMHASH --by human:YOURNAME --may-leave-machine yes
```

You should see (real output):

```
approved 3d20c0429aa476b797f5363034cc672b8b1bee11b569341325043b1e8c4920c0 by human:connor; text may leave the machine: yes
```

`--may-leave-machine` has no default; for a public repository say `yes`. It is only recorded for now. `--by`
must be `human:` plus a name; `human:` alone or a bare name is refused (`error: decider: must be a person`).
If you do not agree with the screen, run `hera summary reject SUMHASH --by human:YOURNAME --note "why"`, edit,
and import again.

### Step 16. Freeze the checks

```
hera checks freeze --task TASK --repo ~/pilot/REPO --base BASE --spec ~/pilot/TASK/SPEC.toml --summary SUMHASH
```

This runs every check three times on the base commit, in the sandbox, and refuses checks that are flaky or
invalid. You should see (real output from the toy task, run with `--allow-unsandboxed` here, so **the sandboxed
run was not run here**):

```
check chk-r1-basic: valid (missing_feature: errors because the feature does not exist yet)
check chk-r4-word-count: valid (regression_passes: passes before the change)
check hid-r1-digits: valid (fails_before_change: fails before the change)
summary: 3d20c0429aa4 (approved)
check-set hash: 2298aaed14c5a9d1d2a565c4846a63930e7df6b32b2b487d8a27a622177c0ba1
```

Copy the check-set hash; it is `CSHASH`. What else can appear:

- `check ...: weak (... passes before the change)` and a line `check health: 1 weak ...`: a new check that already
  passes on the base commit proves nothing. Fix it unless you meant it.
- `check ...: invalid` or `flaky`, then `not frozen: the check set did not validate on the base commit` (exit 3).
  Fix the check.
- `note: requirement(s) with no check: R-3`: that requirement is not tested.
- `note: the repository is not in the privacy policy, so it counts as sensitive and no remote provider will be
  used for it` (real): Step 9 does not match `--repo`. Fix the policy path before going on.
- `error: ValueError: the approved summary and the spec disagree on requirement(s) R-4 (ids and texts must be
  exactly equal)` (real): make the two files identical. `error: ... the summary belongs to a different task`
  (real): the `task` in SUMMARY.toml differs from `--task`.

### Step 17. Run the task (once per arm)

```
hera run --task TASK --checkset CSHASH --arm bare|hera --objective "Make the change described in the requirements; keep it small." --max-usd 1
```

Use `--max-usd 1` for the first real run (the default cap is $3). The objective is sent to the provider: put
nothing private in it. `--arm hera` is the default and `--arm bare` makes exactly one attempt on the default
tier: no retry, no diagnosis, no second opinion, no escalation. The oracle, the privacy gate and the caps are the
same in both. The arm is recorded in the task's first `routing` event and a task keeps it: running the same task
id again without `--arm` reuses it and a different `--arm` is refused (exit 2); to try the other arm use the other
task id (Part C intro). You should see one numbered event line as each thing happens, then the result. Real
output of the same command against a scripted stand-in model on this machine (a real model will take longer and
cost more; the real model has never been called). First the bare arm, task `toy-slugify-bare`:

```
[1] routing: implementer runs on `default` (repository class public), skipped rungs: retry, diagnosis, escalation, arm bare, summary fc6881f9d74b
[2] fresh candidate 1 for attempt 1 on `default` (first candidate)
[3] attempt 1 started: candidate 1 on `default` (fresh)
[4] attempt 1 ended: submitted after 2 turn(s), $0.0060
[5] attempt 1 verified: PASS (receipt 007949c81e2a)
[6] stopped: PASSED
status: PASSED
verdict: PASS
attempts: 1
spent: $0.0060
in_process_only: R-4 (these requirements rest only on in-process checks, which a candidate can forge)
final commit: 40c179aac2511489f91d9e5ffc174a93743cfcb7
```

Then the HERA arm, task `toy-slugify-hera` (only the first line differs: no `arm bare`, and with a single
provider only the diagnosis and escalation rungs are skipped):

```
[1] routing: implementer runs on `default` (repository class public), skipped rungs: diagnosis, escalation, summary 645caa3753dc
```

(Those runs were unsandboxed, so each also printed a `note: verified WITHOUT sandbox isolation ...` line; in the
pilot you must not see that line.) The exit status is 0 for `PASSED` and 3 for any other final status. Other final
statuses: `FAILED` (the ladder ran out; in the bare arm, the one attempt did not pass), `BUDGET_CENSORED`,
`PROVIDER_ERROR`, `BLOCKED_PRIVACY`, `NEEDS_HUMAN` and `AWAITING_DISPUTE`; see "When something fails". Run each
task id **once**; a finished task is returned as stored if you run the same command again. To try again, use a
new task id (and freeze again).

### Step 18. Judge every PASS yourself (this is the false-pass count)

```
git --git-dir ~/.hera/work/TASK/repo.git diff BASE FINAL
```

`FINAL` is the `final commit:` line from Step 17. You should see the model's change as a normal diff (real, for the
toy: `textkit.py | 8 ++++++++`). Read it. Run the project's own full tests on it if you can. Then record what
you think, for every task that finished as `PASSED` (a task that did not pass cannot be judged):

```
hera task judge TASK --verdict correct|wrong --by human:YOURNAME [--note "why"]
```

You should see (real output, scripted stand-in model, toy task):

```
recorded: task toy-slugify-bare judged correct by human:connor (event 7); this is a person's opinion and changes no verdict
```

A PASS you judge `wrong` is a **false pass**. If you change your mind, judge again: the later judgement replaces
the earlier one in the report and both stay in the task's log (`hera task status TASK` lists them). Refusals,
all with exit 2 and nothing recorded: `error: by: must be a person, written human:<name>` (real) and
`error: the task has no final PASS: only a task that finished as PASSED can be judged`. If you are unsure, do not
record anything yet: an unjudged PASS is counted separately in the report (Step 19), not as right or wrong.

This records **your opinion and nothing else**. It does not change a verdict, an attribution, the cost ledger or
the task's status, and HERA never reads it to decide anything. Only you run it, at the command line, after
reading the change: do not let a model, a script or an assistant run it for you (the same rule as
`hera summary approve`).

### Step 19. See the ledger

```
hera report
```

You should see a block of lines (real output after the runs above and two judgements, trimmed to the three pilot numbers):

```
verdicts: PASS 2
UNKNOWN attribution rate: 0/0 (n<5)
dollars per verified task: n/a over 0 verified task(s) (n<5)  [verified = PASS reached with a sandbox; the dollars of every task are counted]
false-pass rate (PASS tasks a person judged wrong): 0/2 (0%) (n<5); PASS tasks not yet judged: 0 (of 2 PASS task(s))
```

(Those runs were unsandboxed, so "verified" was 0; with a sandbox it shows `$0.0060 over 1 verified task(s)`.)
Add `--task TASK` for one task, `--since 2026-11-01` for a date, `--json` for everything in machine form. The
last block of the report is **by pilot arm**: for each arm, tasks passed, first-attempt pass rate, `UNKNOWN`
rate and dollars per verified task (real output for the two toy tasks above):

```
by pilot arm (bare = one attempt, no retry, diagnosis or escalation; hera = the whole ladder):
  arm bare: 1 attempt(s) over 1 task(s)
    tasks passed: 1/1 (100%) (n<5)
    ...
  arm hera: 1 attempt(s) over 1 task(s)
    tasks passed: 1/1 (100%) (n<5)
    ...
```

---

## Reading the three pilot numbers

1. **False-pass rate.** The line `false-pass rate (PASS tasks a person judged wrong)`, overall and, in the by-arm
   block, per arm, for example `1/4 (25%) (n<5)`: PASS tasks you judged wrong in Step 18, divided by PASS tasks
   you have judged. The text after it, `PASS tasks not yet judged: N`, counts PASS tasks you have not judged: the
   rate is only final when N is 0. Lower is better; with eight tasks one false pass is already 1 in 8, so also
   read each case. `passes resting only on in-process checks` in the report is the warning that a pass could be
   forged by a candidate; high there means weak checks, not necessarily a false pass. `hera report --json` has
   it as `false_pass` (and under `by_arm`).
2. **Dollars per verified task.** The line `dollars per verified task`. It divides everything spent on all tasks
   in the report by the number of tasks that reached PASS with a sandbox, so failed tasks make passes look more
   expensive. `n/a` means no such task yet, or the runs were unsandboxed. Compare with $3 per task.
3. **UNKNOWN rate.** The line `UNKNOWN attribution rate`, for example `2/5 (40%)`. Among attempts that did not
   pass, it is the share HERA could not explain (for example, no results could be read). Every one is a failure
   HERA cannot learn from. Look at the verdicts (`OVERFIT`, `FAIL`, `TAMPER` ...) next to it.

Every rate shows its counts and carries `(n<5)` when it rests on fewer than five cases. Treat those as
anecdotes until you have eight tasks.

## Bare loop versus HERA loop

The eight tasks are run two ways, with `hera run --arm bare` and `hera run --arm hera` (Step 17), under two task
ids per gold task (`gold-01-bare`, `gold-01-hera`), each frozen and run on its own. `hera report` groups its
numbers by arm (Step 19), so no hand tracking of the arm is needed; the Arm column of your table is only for
your own reading. `docs/AGENT.md`, "The pilot arm", says exactly what each arm does.

## When something fails

Always copy the exact text; do not retype it. Nothing HERA prints contains your key. Most likely first-real-call
problems, in order:

| You see | Meaning | What to do |
|---|---|---|
| `error: provider 'default' is not available: environment variable ... is not set` (real) | key not set in this window | redo Step 6 |
| `error: provider 'default' is not available: no model id configured` | `model = ""` | fill in Step 5 |
| `error: provider failed (HTTP 401)` | key wrong or revoked | check the key, redo Step 6 |
| `error: provider failed (HTTP 404)` | wrong model id or url | check Step 5 |
| `error: provider failed (HTTP 400)` | the request shape is not what the provider expects; likely when tools are first used | stop; copy back (below). Expected on the first real call |
| `error: provider failed (HTTP 429)` or `5xx` | rate limit or outage | wait a few minutes and try again |
| `error: not sent, per-day cap reached` (or `per-month`, `per-task`) | a cap stopped a call, nothing was sent | wait until the cap resets (tomorrow, next month); do not raise a cap just to get a pass |
| `error: the request was blocked: ...` or final status `BLOCKED_PRIVACY` | privacy rule refused to send | the repository is not `public` in policy, or a scanner found something that looks private; check Step 9 and send the message |
| `[..] attempt N ended: provider_error` then `status: PROVIDER_ERROR` | the same call failed twice | usually the 400 case above; copy back |
| status `BUDGET_CENSORED` | a cap was reached; not a failure | `hera task continue TASK --max-usd 2` (per-task cap for this continuation only) once the day or month allows; never raise the caps just to get a pass |
| attempt ends `out_of_turns` or `no_progress` | the model looped or did not use its tools (turn limit 30, three replies without a tool call) | note which task, carry on; count it as a miss |
| verdict `UNVERIFIABLE`, status `NEEDS_HUMAN` | no check could run | check the freeze output for weak or invalid checks |
| `error: SandboxUnavailable: no sandbox mechanism available` | no sandbox on this machine | stop, send the message; do not use `--allow-unsandboxed` |
| `error: this task ran against another check set` | you froze a different check set under the same task id | use a new task id |

Only the first row above was seen live; the others are the messages the code prints (`cli.py`, `registry.py`).
A tool-call wire-format problem (the HERA side of a 400, or a reply HERA cannot read) is the likeliest thing to
need a code fix, as the project notes warn; it is not something you did wrong.

**What to copy back to the developer** (one message per problem, plain text, never a screenshot of a key):

1. The exact command you ran and its full output, including the `error:` line.
2. `hera task status TASK` output.
3. `hera status` output (spend and the transmission-log check).
4. `hera providers list` output.
5. `hera report --task TASK --json` (large; attach as a file).
6. Your OS (Mac or WSL2) and `python3 --version`.

Do not copy: your key, the contents of `~/.hera/hera.toml` beyond the `[providers]` section with the key name, or
anything from a repository that is not public.

## Stopping safely, and resuming

- **To stop**, press Ctrl+C once in the window running `hera run` and wait for the prompt. A crash or a closed
  window is treated the same way: the unfinished step is not recorded, and the task stays "running".
- **To resume**, run exactly the same `hera run ...` command again. It picks up mid-attempt and does not pay for
  a reply it already has. One small window remains: if it was stopped at the moment a paid reply arrived, that one
  call can be asked (and billed) again. Cost: a few cents at most.
- Only one `hera run` per task can be active; a second one refuses. Different tasks do not block each other.
- A task that **stopped** as `BUDGET_CENSORED` or `PROVIDER_ERROR` is continued with
  `hera task continue TASK [--max-usd X]`. `PASSED`, `FAILED`, `NEEDS_HUMAN` and `BLOCKED_PRIVACY` are final;
  `hera task continue` refuses them.
- `hera task status TASK` shows the events again, the summary and its approval, and the current status.
- To end the day safely: make sure no `hera run` is active, then close the terminal window. The key disappears
  with the window, as intended; set it again next time (Step 6).

## Differences from HANDOVER.md and the README (the code is right)

- HANDOVER step 4 and the README say `hera summary approve` and `hera checks freeze --summary HASH`; the exact
  forms are `hera summary approve HASH --by human:NAME --may-leave-machine yes|no` (both options required) and
  `hera checks freeze --task T --repo PATH --spec FILE --summary HASH` (all four required).
- HANDOVER names a "false-pass rate" among the numbers `hera report` measures. It does, from the judgements you
  record with `hera task judge` (Step 18); HERA cannot decide it itself, because it is a person's opinion.
- HANDOVER says eight gold tasks "each run with the bare loop and with the HERA loop": that is `hera run --arm
  bare` and `--arm hera`, one task id each (see above).
- `hera providers list` does not warn about an empty `model`; `hera providers check` and `hera run` do.
