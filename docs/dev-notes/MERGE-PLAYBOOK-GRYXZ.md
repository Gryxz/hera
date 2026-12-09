# Convergence playbook for gryxz

> **Executed.** F1 (1c5494c), F2 (13eadfc) and F3 (a2f3868) landed, the convergence merged to `main` as PR 20, and
> the claude branch took PR 20 in with the merge b26cdec. The plan below is kept as a record.

Merge `main`, PR Gryxz/hera#19 (`loop/20261202`), `origin/integration` and `claude/happy-maxwell-l62nng` into one
branch. gryxz runs this by hand or with an agent (D-MERGE in `OWNER-DECISIONS-2026-12-02.md`). The session that wrote
this playbook only analysed and dry-ran it. It did not merge, commit to or push any Codex branch.

## 0. Status of this plan

- The whole sequence (steps 0 to 2, then step 5, with the DACP-F section restored) was dry-run in a scratch worktree.
  The full suite gave **5 failed, 5649 passed, 49 skipped in 19:00**.
- All 5 failures are environment failures of that container:
  - `tests/test_dacp_cli.py` x3: no bwrap, so `SandboxUnavailable`.
  - `tests/test_doctor.py` x2: the container runs as root with an HTTPS proxy set.
- Follow-up commits F1 to F3 (step 4) were **not** built or tested.
- The Rust checks in step 6 were not run. The merge does not touch `rust/`.

Refs the plan was built on:

| Ref | Commit | Note |
|---|---|---|
| `origin/main` | 37ce94c | |
| `origin/loop/20261202` (PR #19) | 26f80aa | Alex's Codex loop. 15 commits on top of main. |
| `origin/integration` | cb8e88a | Codex replayed history. Diverged from main at 60e82f1 (Dec 1). 131 ahead, 106 behind main. 28 conflicting files with main. |
| `origin/claude/happy-maxwell-l62nng` | 8dad208 | Rust tickets, SANDBOX-3, R5 fixes, owner decisions. 0 conflicts with main. |
| `origin/integration-1202` | 658089a | Ancestor of main. Ignore it. |

## 1. Decisions

### 1.1 Per ticket

| Ticket | Winner | Reason |
|---|---|---|
| T15 | integration 8a6a748 | Loop C02 changes the hash-pinned `WorkerRuntime` protocol in `interfaces.py` and breaks two existing tests. Its "a `fake` job needs no model" rule contradicts design section 4 (preflight proves the base model is present). |
| T20 | integration d82b358 (with its T27 and T32 extensions). Loop's checks grafted later. | T27, T30, T32 and the DACP CLI need integration-only API (`measure_unindexed`, `EvalMeasurement`, `dataset_build`). Loop drops `--model-dir` for every tokenize run, which breaks real tokenizer backends. |
| T21 | integration 515aced, plus loop's four layout checks (F1) | Loop cannot store a real `created_ms` (bound 2**40 ms, late 2004). Integration accepts duplicate tensor names (reproduced: manifest says 3 tensors, genesis state holds 2). |
| T22 | integration 865978c | Loop sends worker-derived data to workers, and loops forever on a refused tree scan. Both were reproduced with probe tests. |
| T23 | integration 4b60d15, plus the `eval_every=0` guard (F2) | Attribution is bound to the accepted lease and receipt. Stale-round guard. 16 tests against loop's 5. |
| T24 | integration ad80942 | Never aggregates a broken evaluator delta. T25 depends on its verdict vocabulary and NULL shape. |
| T25, T26, T27, T30, T32, T36, `hera dacp`, UX-T05 | integration | Only implementation. |
| A1 (`test_continue`) | integration fa69738, with loop's B1 hunks from d7fd50b on top | fa69738 is a strict superset of loop's 23c28ed. |
| A2, B1, B2, B3 | loop | No integration code exists for these. B1 answers integration's two SKIPPED-UNCLEAR concerns on DATASET-1. |

Loop C01 to C06 do **not** land:

| Loop commit | Ticket |
|---|---|
| d18d023, 9aa7266 | C01 = T21 |
| 3cc6b8f | C02 = T15 |
| 682eb19 | C03 = T20 |
| af865f7 | C04 = T22 |
| 24a8fed | C05 = T23 |
| 26f80aa | C06 = T24 |

So PR #19 cannot be merged as it stands. Close it as superseded once the convergence PR is open. Name the 8 loop
commits that were carried over: 23c28ed, 670f402, 3a24706, 223a424, a7240b9, d7fd50b, b5fe0d6, 4e78913.

### 1.2 Evidence per DACP ticket (short form)

**T15.**
- Loop 3cc6b8f fails `test_inference_router.py::test_existing_protocols_unchanged_and_new_ones_added` (pinned hash)
  and `test_dacp_mirror_mode.py::test_a_mirror_never_runs_a_job_thread` (TypeError, no defaults on `_run_job`).
  Both still fail at the loop tip. Both pass at its parent 9aa7266.
- Loop's model-dir rule applied to integration's tip makes `test_worker_without_preflight_gets_no_slot` fail.
- Integration 8a6a748: 338 passed on the 12-file ticket set. Loop 3cc6b8f: 342 passed, 2 failed.
- Loop's `-I` launch flag also drops `PYTHONHASHSEED=0` and `PYTHONDONTWRITEBYTECODE`, which the sandbox sets on
  purpose. Do not port it.

**T20.**
- Same public surface on both. Neither edits an existing test or the schema.
- Loop is stricter in places (listed under step 4, "T20 grafts"). Each graft adds a check and removes none.

**T21.**
- Integration's tests on loop's code: 8 failed, 6 passed (2 on the `created_ms` bound).
- Loop's tests on integration's code: 14 passed, 4 failed (3 missing layout checks, 1 message mismatch).
- Integration widens only `JobManifest.created_ms` to a new kind `CREATED_MS = 0..2**53-1`. `COUNT` and every other
  field are unchanged.

**T22.** Probe tests against loop af865f7 (scratch only):

| Probe | Loop result |
|---|---|
| Tree scan refuses once, retry uses a new salt | Failed: both tries used salt 0 (`encode_clean` restarts at 0) |
| Tree scan always refuses, driver fails closed | Failed: 501 tries, 1 tree hash, would loop forever |
| Unverified checkpoint refused | Failed: accepted |
| Rerunning the same round refused | Failed: silently re-upserted |
| Train set derived from worker output is not sent | Failed: 4 offers sent, both slots DELIVERED |

Integration covers all five (`_check_job_provenance`, `start_salt`, verified-checkpoint check, rerun refusal,
`censor` in `finally`).

**T23.**
- Integration re-checks the accepted lease, the output tree and the round spec before it attributes a contribution.
  Loop attributes before screening, by index origin only.
- Integration refuses a round whose `base_checkpoint` is not the current head. Loop does not.
- Integration has one bug: `no % m.eval_every` raises ZeroDivisionError when `eval_every=0` (allowed by the SMALL
  kind). Fixed by F2.

**T24.** Integration never aggregates a broken evaluator delta. Its v16 migration is the one that lands (section 1.3).

### 1.3 Schema version plan

| Branch | `SCHEMA_VERSION` | Source |
|---|---|---|
| main | 15 | DACP milestone 1 |
| claude/happy-maxwell-l62nng | 15 | no `db.py` change |
| loop | 16 | C06 26f80aa: renames to `_v15`, keeps `rel_l2_e6 INTEGER NOT NULL` |
| integration | 16 | T24 ad80942: builds `dacp_spot_checks_v16`, `rel_l2_e6` nullable, `CHECK((evaluator_delta IS NULL) = (rel_l2_e6 IS NULL))` |

- Integration's v16 is the only v16 that reaches main. Loop's v16 never lands, so no existing version is edited and
  the sequence stays linear: 15 to 16 (hard rule 6).
- No v17 by default. Loop's v16 only ever ran on the dev store of someone who ran `loop/20261202`.
- **Ask Alex before merging.** If such a store exists, check it:
  ```
  sqlite3 <store db under that HERA_HOME> "SELECT sql FROM sqlite_master WHERE name='dacp_spot_checks'"
  ```
  If it shows `rel_l2_e6 INTEGER NOT NULL`, delete or rebuild that dev store. Integration's code would treat it as
  current and then fail on the first `unavailable` spot check.
- Only if Alex must keep that data: add a new v17 that rebuilds `dacp_spot_checks` into integration's shape.
  - Unavailable rows get NULL `evaluator_delta` and NULL `rel_l2_e6`.
  - Verdict `mismatch` becomes `spot`.
  - Add a migration test and bump the version assertions.
  - Never touch v16.

### 1.4 Method and order

- Build a convergence branch off main by **cherry-pick**, not a full-history merge of integration.
- Why: integration's 78cdba8 has the same tree as main's ancestor d08c7b1. So integration's 26 commits after 78cdba8
  carry everything it adds. A full-history merge would add 28 replay conflicts and 96 duplicate commits.
- What main has that integration lacks is docs plus the 2-line macOS `_count_user_procs` stub in
  `tests/test_dacp_sandbox_gpu.py` (658089a). Cherry-picking onto main keeps both.
- The claude branch goes in last, as a true merge, so its hashes survive.

### 1.5 Test-edit verdicts

| Edit | Commit | Verdict |
|---|---|---|
| `tests/test_dacp_dispatch_hooks.py`: `_plan` stub returns a 6-tuple | loop 4e78913 | **Revert.** It only fits loop's C02 `_plan`. Integration's `_plan` returns `(argv, tree, limits)`. |
| `tests/test_hunt8_certs.py`: OpenSSL no longer loads the malformed file | loop 4e78913 | **Tighten.** It drops the OpenSSL cross-check on the malformed file (coverage only; the product check is unchanged). Keep loop's version and add the block in F3. |
| `tests/test_worker_runtime.py::test_run_matches_the_worker_runtime_protocol` | integration 8a6a748 | **Owner sign-off needed (D-T15-PROTO).** Narrow and stricter per parameter: every protocol parameter must match exactly, and the only extras allowed are `gpu`, `read_only`, `limits_obj`, keyword-only with defaults None, (), None. Still an edit to an existing test. |
| `tests/test_modelhost.py`: zombie grandchild counts as exited | loop 4e78913 | Accepted (environment: container init does not reap). |
| `tests/test_setup_linux.py`: expects rc 1 and the refusal text when bwrap is blocked | loop 4e78913 | Accepted. It asserts the refusal; it does not skip. |
| `tests/test_hunt7_dataset.py`: strict xfail removed, assertion stronger | loop 3a24706 | Accepted (DATASET-1 fixed). |
| `tests/test_hunt8_promotion.py`: strict xfail removed | loop 223a424 | Accepted (PROMO-1 fixed). |
| `tests/test_dataset_cli.py`: `seeded` fixture writes `policy.toml` | loop 3a24706 | Accepted. A missing policy now means "sensitive", so the fixture must declare classes. |
| `tests/test_continue.py`: `default_alt` provider, B1 setup line and assertion | integration fa69738, loop d7fd50b | Accepted. Matches docs/AGENT.md (provider_error moves to `default_alt` if configured). |
| v15 to v16 `user_version` assertions in 9 test files; "newer schema refused" uses 17 | integration ad80942 | Accepted (mechanical). |
| `tests/test_dacp_round_commit.py`: stricter `heldout_n` assertion | integration cb8e88a | Accepted (stricter). |
| `tests/test_dhca_dispatch.py`, `tests/test_dacp_round_dispatch.py`, loop's v16 assertion bumps | loop af865f7, 24a8fed, 26f80aa | Gone with C01 to C06. |

### 1.6 Owner items to record in OWNER-DECISIONS before the PR merges

1. **D-T21-CREATEDMS.** Widen `JobManifest.created_ms` to 0..2**53-1. Integration's DACP-LEDGER claims owner approval.
   No entry exists in OWNER-DECISIONS.
2. **D-T15-PROTO.** The `test_worker_runtime` edit in 1.5.
3. **PROMO-1 scope.** Should a `human:` rollback, and a human override of a disputed HOLD, also be blocked while a
   dispute is open? B2 blocks rule-based actions only. The owner wording ("block promotion and rollback while one is
   open") suggests yes. Not a blocker. Keep it as an open question in CODEX-PROGRESS.md.

T23 attribution needs no new decision. Section 8 of `DACP-ARCHITECT-ANSWERS-2026-12-02.md` confirms 4b60d15, and
Connor may override it. That file is already on the claude branch, so it arrives in step 5. Its new work (T37/DACP-F4,
T25 input rooting, T31, T33/T34 plumbing) is queue work for after the merge.

## 2. Test environment (do this first)

The sandboxed trainer child drops `PYTHONPATH`. It imports `hera` from wherever the venv's editable install points.
If the venv's editable install points at another tree, integration's DACP tests fail for the wrong reason. (The "59
DACP failures from no bwrap" in an earlier audit were this artefact. With a correct venv, only the 3 CLI tests fail
on a host without bwrap.)

```
git clone <repo> hera-converge && cd hera-converge      # or a worktree of your own clone
python3 -m venv .venv && .venv/bin/pip install -e . pytest
env -i .venv/bin/python -c "import hera; print(hera.__file__)"   # must print this tree's src/
```

All pytest commands below mean `.venv/bin/python -m pytest -q -p no:cacheprovider <files>`.

Checklist:
- [ ] Fresh clone or worktree of your own.
- [ ] Venv editable install points at this tree's `src/`.

## 3. Steps

### Step 0: freeze and baseline

```
git fetch origin
git rev-parse --short origin/main origin/loop/20261202 origin/integration origin/claude/happy-maxwell-l62nng
# expect 37ce94c 26f80aa cb8e88a 8dad208 (the claude branch may be newer; that is fine)
git switch -c converge/20261203 origin/main
.venv/bin/python -m pytest -q -p no:cacheprovider
```

Baseline on main:
- Linux as root: 5 known failures. `test_continue` x2, `test_doctor` x2, and the SANDBOX-3 strict xfail XPASSing in
  `test_open_sandbox`.
- Normal non-root host: `test_continue` x2 only.

Checklist:
- [ ] Refs for main, loop and integration match. Otherwise stop (section 4).
- [ ] Baseline failures match the list above.

### Step 1: A1 from integration, then loop's 8 non-DACP commits

```
git cherry-pick fa69738                      # clean
git cherry-pick 23c28ed                      # conflict: tests/test_continue.py only
git checkout --ours tests/test_continue.py && git add tests/test_continue.py
git cherry-pick --continue                   # keeps the WORK-QUEUE.md part of 23c28ed
git cherry-pick 670f402 3a24706 223a424 a7240b9 d7fd50b b5fe0d6    # all clean
git cherry-pick -n 4e78913
git checkout HEAD -- tests/test_dacp_dispatch_hooks.py
git commit -C 4e78913
git commit --amend -m "$(git log -1 --format=%B)" \
  -m "Convergence: the tests/test_dacp_dispatch_hooks.py hunk was dropped; its 6-tuple _plan stub fits loop C02 only."
```

Pick fa69738 first. If 23c28ed is skipped, 670f402 conflicts in WORK-QUEUE.md. If 23c28ed is picked after
fa69738 without `--ours`, test_continue needs a hand-merge.

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_continue.py tests/test_dataset_cli.py \
  tests/test_hunt7_dataset.py tests/test_hunt8_promotion.py tests/test_cli_getting_started.py \
  tests/test_hunt8_certs.py tests/test_modelhost.py tests/test_setup_linux.py tests/test_dacp_dispatch_hooks.py \
  tests/test_policy.py tests/test_network_isolation.py tests/test_authority_isolation.py \
  tests/test_inference_router.py tests/test_dacp_mirror_mode.py
```

Checklist:
- [ ] Only conflict was `tests/test_continue.py` at 23c28ed.
- [ ] All green. No xfail left for DATASET-1 or PROMO-1.
- [ ] `grep -n "DELETE FROM repo_policy" tests/test_continue.py` finds B1's setup line.
- [ ] Reviewed B1 (`privacy/policy.py`, orchestrator, dataset, trajectory) as a privacy-path change under hard
      rule 1. The audit found every difference from the recipe to be stricter: `record_repo_class` is one atomic
      stricter-only UPSERT, and an unknown stored class is never replaced.

### Step 2: integration's remaining 25 commits

```
git cherry-pick fa69738..origin/integration
```

Exactly three stops, all in `docs/dev-notes/OPEN-BUGS.md`:

| Commit | Resolution |
|---|---|
| f15bcaa (DATASET-1 note) | `git checkout --ours docs/dev-notes/OPEN-BUGS.md && git add -u && git cherry-pick --continue` |
| 3550731 (PROMO-1 note) | Same as f15bcaa. Keeps loop's "Fixed" text and drops SKIPPED-UNCLEAR. |
| 32becd5 (T36) | Take ours, then paste integration's whole `## Found while designing DACP` section (DACP-F1 to F3) just above `## Workflow hunt`. `--ours` alone loses it. |

For 32becd5, the section text is in `git show 32becd5:docs/dev-notes/OPEN-BUGS.md`.

Checks after the range:
```
git diff --stat HEAD origin/integration -- src/hera/dacp src/hera/worker src/hera/store src/hera/ui   # must be empty
grep -c "version < 16" src/hera/store/db.py      # 1
grep -n "^SCHEMA_VERSION" src/hera/store/db.py   # 16
git diff origin/main HEAD -- src/hera/interfaces.py tests/test_network_isolation.py   # empty
grep -n "Found while designing DACP" docs/dev-notes/OPEN-BUGS.md                     # 1 hit
```

Run all `tests/test_dacp_*.py`, plus:
```
tests/test_worker_server.py tests/test_worker_runtime.py tests/test_dhca_dispatch.py tests/test_store.py
tests/test_artifact_index.py tests/test_decisions.py tests/test_dhca_schema.py tests/test_experiments_store.py
tests/test_sessiona_integrate.py tests/test_sessionc_integrate.py tests/test_toolpack_store.py tests/test_ui*.py
tests/test_network_isolation.py tests/test_authority_isolation.py tests/test_inference_router.py
```

Expect green with bwrap. Without bwrap, expect exactly these three `test_dacp_cli` failures (`SandboxUnavailable`):
- `test_run_two_rounds_then_status_shows_two_committed`
- `test_rollback_moves_the_head_and_starts_a_new_lineage`
- `test_rollback_needs_a_human`

Checklist:
- [ ] Only the three OPEN-BUGS stops.
- [ ] DACP-F1 to F3 section restored.
- [ ] All five checks as stated.
- [ ] Test result as stated.

### Step 3: docs tidy (one commit)

- CODEX-PROGRESS.md: DATASET-1 question closed by b5fe0d6. PROMO-1 rates closed by 223a424. The human-override
  question stays open (1.6 item 3).
- OPEN-BUGS.md: rename the "B3" row to NEW-8.
- DACP-LEDGER.md: note that loop C01 to C06 were superseded and not merged.
- DACP-LEDGER.md: check every "owner approved" line against OWNER-DECISIONS (section 5, first risk). List any
  without an entry in 1.6.

Checklist:
- [ ] One commit, message names DATASET-1, PROMO-1 and NEW-8.
- [ ] Every "owner approved" claim checked.

### Step 4: follow-up commits

New code and new tests only. One commit each. Ticket ID in the message. No existing test is edited.

**F1 (T21).**
- In integration's `create_job`, at the start of the transaction, add loop's four checks:
  1. `at` is finite.
  2. No duplicate names in `a_layout` or in `b_layout`.
  3. `tensorfile.expected_size(...) <= tensorfile.MAX_BYTES`.
  4. B state names end in `.b`.
- Add loop's three tests, rewritten on the `World` helper as new tests:
  - `test_create_job_refuses_duplicate_tensor_names`
  - `test_create_job_refuses_a_state_name_the_trainer_cannot_read`
  - `test_create_job_rolls_back_checkpoint_if_experiment_is_refused` (through an invalid `code_commit`, not a
    monkeypatch)

**F2 (T23).**
- In `src/hera/dacp/coordinator.py`, near line 1052:
  ```
  measure_heldout = (m.eval_every and no % m.eval_every == 0) or no == m.rounds_max
  ```
- Add a new test with `eval_every=0` that commits a round.

**F3 (certs test).**
- After the line that writes the malformed file in `test_fingerprint_matches_the_certificate_ssl_loads`, add:
  ```
  ctx2 = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
  try:
      ctx2.load_verify_locations(cafile=str(crt))
  except ssl.SSLError:
      pass
  else:
      assert ctx2.get_ca_certs(binary_form=True) == [der]
  ```
- This was not run on the host where the original test failed. If it fails there, HERA and OpenSSL disagree. Stop
  and ask an owner. Do not loosen it.
- This adds to a test that 4e78913 already edited. It restores coverage that edit removed, so it tightens; mention
  that in the commit message.

Queue these in WORK-QUEUE.md as the first items after the merge. They are additions over a correct base, not merge
blockers. Both must land before the D-OPERATIONAL real-hardware DACP job.

- **T15 hardening from loop C02:**
  - self-cleaning temp dir inside `models_root` for model staging (integration's fixed `<dir>.tmp` leaves a model
    refused as `unsupported` after a crash mid-copy);
  - control files created with `O_CREAT|O_EXCL`, mode 0600, in a 0700 directory, under a lock (integration's
    `open(path, "a")` follows symlinks);
  - `check_id` on the model tree;
  - `train_backends` stored as a tuple;
  - tests for exact argv, stale flags removed at `__init__`, and non-boolean `train_enabled` refused.
  - Do **not** port `-I`.
- **T20 grafts from loop C03:**
  - `evaluate` refuses when `records.encode(manifest)` differs from the stored job bytes;
  - `labels.require_public` on `manifest.a_file` and `manifest.eval_sets`;
  - `LocalConfig` validation (backend, `wall_s` 1..86400, `allow_unsandboxed` a bool) and entry validation against
    `TRAIN_ENTRIES`;
  - refuse output files with `st_nlink != 1`;
  - `realpath` of the model dir;
  - a `local_cfg()` test helper so tests use the real sandbox where one exists.
  - Keep `--model-dir` for tokenize.

Checklist:
- [ ] F1, F2, F3 each committed with their ticket ID and green targeted tests.
- [ ] T15 hardening and T20 grafts queued at the top of WORK-QUEUE.md.

### Step 5: merge the claude branch

```
git fetch origin && git merge --no-ff origin/claude/happy-maxwell-l62nng
```

If the claude branch has moved past 8dad208, first run:
```
git merge-tree --write-tree --name-only HEAD origin/claude/happy-maxwell-l62nng
```
Expect the same two files. (Upcoming R4 and R7 touch `gateway.py` and `doctor.py`, which neither Codex stream
changes.)

Exactly two conflicts:

**`src/hera/cli.py`.** Keep the dict dispatch (D-DISPATCH), add dacp to it, and keep integration's
`from .dacp import cli as dacp_cli; dacp_cli.add_parser(sub)`:
```
early = {"doctor": _doctor, "dacp": dacp_cli.run, "setup": setup_wizard.run, "watch": ui_watch.run,
         "bench": bench_mod.main}
if a.cmd in early:
    return early[a.cmd](a)
```
Putting `dacp` in `early` keeps integration's behaviour: dacp is handled before the native-Windows sandbox check.
Confirm there is a single `if __name__ == "__main__":` and that it is at the end of the file (B3). A mid-file guard
raises NameError because the dict is built when `main()` runs.

**`docs/dev-notes/OPEN-BUGS.md`, "Left open".** Use:
```
- SANDBOX-1, SANDBOX-4, TOOLPACKS-3: left for owner/Mac (macOS-only).
- DATASET-1 and PROMO-1 were approved 2026-12-02. Both fixes are listed above.
```
Keep the SANDBOX-3 fixed-table row (it merges cleanly), the DACP-F section and the AGENTTOOLS-5 paragraph.

Record D-T21-CREATEDMS and D-T15-PROTO in OWNER-DECISIONS in this merge or right after it.

Checklist:
- [ ] Exactly two conflicts.
- [ ] `grep -c '__name__ == "__main__"' src/hera/cli.py` prints 1, and it is the last statement.
- [ ] `.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_cli_getting_started.py` green.
- [ ] Owner decisions recorded (or the merge waits).

### Step 6: final verification

```
.venv/bin/python -m pytest -q -p no:cacheprovider          # about 19 to 28 min
.venv/bin/python -m hera.cli --help && .venv/bin/python -m hera.cli dacp --help
cd rust && cargo fmt --check && cargo clippy --workspace --all-targets --locked -- -D warnings \
  && cargo test --workspace --locked && cargo test --workspace --locked --features hera-ipc/test-seams \
  && cargo deny check
```

Expected Python result:

| Host | Expected failures |
|---|---|
| Root, no bwrap, proxy set (the dry-run container) | 5: `test_dacp_cli` x3, `test_doctor` x2 |
| Normal Linux (non-root, bwrap, no proxy) | 0 |
| macOS | Run it too. 658089a's `_count_user_procs` stub comes in through main. |

F1 to F3 add tests, so the totals rise slightly. The cargo checks were not run in the dry run; the merge does not
touch `rust/`.

Checklist:
- [ ] Full suite on a bwrap Linux host: 0 failures.
- [ ] Full suite on macOS run, results noted in the PR.
- [ ] Both CLI help commands work.
- [ ] Cargo checks green.

### Step 7: land

- Push `converge/20261203`. Open a PR to main.
- Merge with a merge commit, not a squash, so the Codex and Claude authorship and the claude-branch hashes survive.
- Close PR #19 as superseded. Name the 8 carried-over commits.
- Leave `origin/integration` and `origin/loop/20261202` in place as read-only references until the first full run
  after the merge has passed on both owners' machines.
- Tell Alex directly that loop C01 to C06 and the C04 test harness were dropped, and why (section 1.1).

Checklist:
- [ ] PR open, merge-commit strategy.
- [ ] PR #19 closed with the superseded note.
- [ ] Alex told before the PR closes.

## 4. Stop conditions

Stop and ask an owner if any of these happens:

- A ref in step 0 differs for main, loop or integration (someone restarted a loop). Re-run the audits on the new
  commits first.
- A cherry-pick conflict other than `test_continue.py` at 23c28ed and `OPEN-BUGS.md` at f15bcaa, 3550731, 32becd5.
- A step-2 check is not as stated: a non-empty diff against integration in dacp, worker, store or ui; two
  `version < 16` blocks; or any change to `interfaces.py` or the isolation tests.
- A failure outside the stated baseline, or a fix that would need an existing test edited or a safety, privacy,
  tamper, sandbox or budget check loosened. Write it under "Questions" in CODEX-PROGRESS.md.
- Alex reports a store migrated by loop's v16 that he must keep. Build the v17 (1.3) before merging.
- An owner refuses D-T21-CREATEDMS or D-T15-PROTO. Stop before step 7.
  - Refusing the `created_ms` widening blocks real `hera dacp job create`.
  - Refusing the test edit means T15 needs a redesign, not loop's C02.
- F3 fails on any host.
- The step-5 merge shows more than the two expected conflicts.

## 5. Risks

- **Unreviewed owner claims in integration's ledger.** `created_ms` is one. Check every other "owner approved" line
  in DACP-LEDGER.md against OWNER-DECISIONS in step 3.
- **Sandbox not exercised.** No dry run had bwrap. Live sandbox behaviour of T15 and T20 is unverified on every
  branch. Run step 6 on a bwrap host before calling it done.
- **Known gaps that land with integration** until the queued work is done:
  - `set_control` follows symlinks;
  - `evaluate` trusts the passed manifest;
  - `measure_unindexed` (T27) stores an EvalRequest with no label row;
  - T26/T27 aliasing (DACP-F4/T37 in the architect answers).
- **T24 fails open per round.** A broad `except` turns a tampered stored tree into `unavailable` for that sampled
  round. This matches the spec's intent. Add one ledger line saying so.
- **PROMO-1.** Human paths stay open until the owner answers.
- **Discarded loop work.** C03 to C06 tests and the C04 harness are dropped. Nothing on main depends on them.

## 6. What this playbook did not verify

- F1, F2 and F3 were not written or run.
- F3 was not run on the host where the original certs test failed.
- No run had bwrap. Every DACP sandbox path ran unsandboxed.
- No run was on macOS, and no run was non-root.
- The cargo checks in step 6 were not run.
- The claude branch was checked at 8dad208 only. A newer tip needs the `merge-tree` check in step 5.
- Whether any dev store ran loop's v16 is unknown until Alex answers.
- The other "owner approved" lines in integration's DACP-LEDGER were not all checked.
- One per-ticket audit saw 4 `test_dacp_cli` failures at integration's tip (`cli.main` returns 3). The final dry run
  saw 3, all `SandboxUnavailable`. The fourth was not investigated; it should be gone on a bwrap host.
