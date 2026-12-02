# DACP ledger

| Ticket | Status | Commit | Notes |
|---|---|---|---|
| T01 | done | f910806 | boundary tests pass vacuously for third-party/pure rules, as the ticket says |
| T02 | done | 05c199e | record codec; protocol.py gained aliases only; tests: 11 in test_dacp_records.py |
| T03 | done | da14bb7 | nine records. Ticket types `n_candidates` as SMALL while design 4.2 says 1..9: followed the ticket. Records use `kw_only=True` dataclasses because optional fields sit mid-list. |
| T04 | done | 1800cee | HDT1 codec; reference vector matches (112 bytes, expected SHA-256) |
| T05 | done | 1fbde15 | HTK1 codec in tensorfile.py; `select` also refuses negative positions (a negative index would wrap) |
| T09 | done, with questions | c7549c7 | `dacp/rounds.py`; 45 tests. Questions below. |
| T10 | done | b9e06ba | schema v15, `dacp/store.py`, 12 gc roots; 11 tests in test_dacp_store.py |
| T13 | done | 39648dc | `train` workload in `inference/__init__.py`; 6 tests in test_dacp_jobspec.py |
| T09a | done | 83e6312 | restart deadline for TRAINING, `EVAL1_DONE` guard, spot replacement as ACCEPTED attempt+1 `local`, `replaced()`; store needed no change; rounds/store tests updated and added |
| T17 | done, with questions | 9fc129d | `Job.pin_worker`/`expect_sizes`; `start`/`advance`/`censor`; `train` accepted and pin-required; size match before download; 17 tests in test_dacp_dispatch_hooks.py |
| T06 | done | 40327bd | `dacp/seeds.py`; 9 tests; all reference vectors match |
| T07 | done | 6b9f96f | `dacp/aggregate.py`; 9 tests; `test_bytes_are_stable` pins SHA-256 `c7bc6789...989b` (computed once here, to be confirmed equal on macOS CI) |
| T08 | done, with a question | f03f842 | `dacp/verify.py`, `dacp/gate.py`; 10 tests in test_dacp_verify.py |
| T11 | done, with a question | b3b2dcf | `dacp/labels.py`; 8 tests. See the scanner question below. |
| T16 | done | 6fd24e9 | worker `mirror` mode, protocol enum, scheduler validator; 7 tests in test_dacp_mirror_mode.py; test_worker_server, test_dhca_protocol, test_dhca_scheduler green |
| T12 | done, with a question | a4c370c | `dacp/trainer/{core,__main__,fake_backend}.py`, `TrainerBackend` in interfaces.py; 11 tests |
| T18 | done, with questions | 83d64ff | `dacp/checkpoints.py`; 14 tests |
| T21 | SKIPPED | | cannot pass as written: the job manifest can never be scanned clean (question 1 below). T22 onward depends on T21 |

## Questions (for the architect; one blocks T21)

- T09 / design 4.7: the table moves TRAINING -> SCREENING (`run_eval_1`) when every slot is terminal or DELIVERED or SCREENED, so `run_eval_1` can start while a slot still awaits its SCREEN verdict. Implemented literally. Is that intended, or should SCREENING wait until no slot is DELIVERED?
- T09: the tables give no action for RESTART, only "reload their leases". Used a new action string `reload_lease`, once per LEASED slot (the ticket's action list has no such string). RESTART is also exempt from the time-went-backward check (a restart starts a new monotonic clock) and does not touch `deadline_ms`; the caller must rebase it. Confirm.
- T09: log kinds for non-table cases. With `enforce=False`, a rejecting PROBE logs `slot_rejected_would, slot_accepted`; a rejecting GATE logs `round_rolled_back_would, round_committed`; a rejecting SPOT logs only `slot_replaced_would` (slot unchanged). The AGGREGATED transition and `LEASE_ENDED accepted` log nothing (the tables name no log kind). Confirm.
- T09: a `release` action is emitted once per LEASED slot dropped at the deadline; the caller finds which slots from the returned round.
- T03: the ticket types `n_candidates` as SMALL (0..65535) while design 4.2 says 1..9; followed the ticket.

T10 notes:
- Bumping `SCHEMA_VERSION` to 15 broke existing tests that hard-code 14 or list the tables of a stepped-back store. Updated them (expectation only, no check weakened): `== 14` became `== 15` in test_store, test_artifact_index, test_decisions, test_dhca_schema, test_experiments_store, test_toolpack_store, test_sessiona_integrate, test_sessionc_integrate; the "newer than this build" test now uses user_version 16; the stepped-back-store tests also drop the v15 tables (`_DROP_V15`, `_V15_TABLES` in test_store.py); the ledger gc-root test excludes the `dacp_*` roots from its ledger-only comparison.
- `tests/test_doctor.py::test_a_healthy_machine_is_all_ok` and `test_healthy_output_says_ready_and_json_has_counts_and_verdict` fail on this Linux box with and without my changes (checked with `git stash`); unrelated.
- Choices the ticket left open: `dacp_slots.worker_id`, `lease_job_id` and `round_spec` are nullable (an OPEN slot has none yet); `dacp_slots` and `dacp_spot_checks` have a foreign key `job_id -> dacp_jobs` like `dacp_rounds` (only `dacp_checkpoints.job_id` has none, per the ticket's note); `dacp_rounds.base_checkpoint` is NOT NULL; a slot's `excluded` is not a column, so `load_round` rebuilds it from the workers of the slot's earlier attempt rows plus its own worker when its state is OPEN or DROPPED-after-a-lease-fault. `deadline_ms` and `last_now_ms` are monotonic and are not stored.

T13 notes: `WORKLOADS` now has five entries, so `tests/test_inference_router.py` was updated (not weakened): the tuple check includes "train", `set(PREFERENCE) == set(WORKLOADS) - {"train"}` (the router has no preference list for `train`; no adapter declares it, so `route` refuses at step 2 with `no_adapter`), and the parametrized round-trip tests also run a `train` spec. Question: should `router.PREFERENCE` get a `train` entry, or is `train` meant to bypass the inference router entirely (T17 and T21 will say)? `train_spec(base_model=...)` takes the bare 64-hex hash and adds the `sha256:` prefix itself.

T17 notes and questions:
- `_pick` used to call `self.sleep` for its look-again pause; it now sets `run.pick_wait_ms` and `advance` returns it, so `advance` never sleeps and `run_job` sleeps the same value as before.
- Question: the worker (`_on_result`) lists record, stdout, stderr but drops duplicates by hash, so an empty stdout and stderr give two entries and `outputs[3:]` (the ticket's "beyond the first three") would then start one place early. The T15 worker should list the three slots even when two hashes are equal, or `_verify` should skip by hash. I followed the ticket literally (`outputs[3:]`); the tests give the command distinct stdout and stderr.
- `Job.expect_sizes` refuses 0 and non-integers (ValueError); the ticket did not say.
- The in-process worker refuses `train` specs (T15 not built), so the tests give it a stand-in `_plan`; behaviour tests for the three old `run_job` scenarios are the existing ones in test_dhca_dispatch.py, which pass unchanged through the split.

T19 question (implementation done, NOT committed; stopped on a ticket error): the ticket's first example `settings(8, 8000, 3000, 500)` -> mb 8 contradicts its own formula. The budget is 8000*80//100 = 6400, and for mb 8 the peak is 3000 + 7*500 = 6500 > 6400, so the formula gives mb 4 (the second example, (8, 6000, 3000, 500) -> 4, agrees with the formula). Which is wrong, the example or the rule? Options: change the example to e.g. mem_free 8200 (budget 6560), or change `mem_free_mb` in it to >= 8125. I did not change the rule or weaken the test. Also noted: test_resume_needs_three_minutes assumes the first eligible sample is at t=0 (since=0, RUN at 180 s), because `eligible_since_ms` is set at the first eligible sample after PAUSE.

## Architect review (2026-12-01, commits f910806..29df90f)

Verdicts: T01 ok. T02 ok. T03 fixed (`n_candidates`). T04 ok (reference vector pinned). T05 ok. T09 fixed
(`dispatch` action) and T09a opened. T10 ok. T13 fixed (`route` raised `KeyError` for a `train` spec when a snapshot
entry claimed the workload). The changes to existing tests for schema v15 and for the fifth workload are expectation
updates only: no check, list or trigger assertion was removed or loosened. The two `tests/test_doctor.py` failures
are environmental: this container sets `HTTPS_PROXY`, which adds a WARN row; with the proxy variables unset all 114
pass.

Fixed in the review commit (tests first):
- `rounds.step`: ASSIGN now returns the action `dispatch`, as the first slot row of design 4.7 says (it returned
  none).
- `records.EvalRequest.n_candidates` is `int_kind(1, 9)`.
- `inference.router.route` refuses a workload without a preference list (`train`) with `no_adapter` before it reads
  the snapshot.

## Architect answers

- **T09, TRAINING -> SCREENING while a slot is still DELIVERED: intended.** TRAINING ends when no slot is OPEN or
  LEASED. The layer-1 screen is the first step of the SCREENING phase (T23 step a). New rule (T09a): `EVAL1_DONE`
  while a slot is DELIVERED or SCREENED raises `RoundError`, so a slot can never be left without a verdict.
- **T09, RESTART: `reload_lease` per LEASED slot is right, and so is skipping the time-backward check. Leaving
  `deadline_ms` is not.** `load_round` returns `deadline_ms=None`, and a TICK never fires on a `None` deadline, so a
  restarted TRAINING round would have no deadline at all. Decision: RESTART on a TRAINING round sets
  `deadline_ms = now + round_deadline_ms` (T09a). Wall-clock time is never used to decide.
- **T09, calibration logging: confirmed as implemented.** PROBE `slot_rejected_would, slot_accepted`; GATE
  `round_rolled_back_would, round_committed`; SPOT `slot_replaced_would` with no state change; no
  `count_worker_fault` in calibration mode. SCREENING -> AGGREGATED and `LEASE_ENDED accepted` stay silent.
- **T09, one `release` per dropped LEASED slot: confirmed.** The caller compares the slots before and after.
- **T09, found in review: spot replacement.** T09 left a replaced slot REJECTED while T24 aggregates the evaluator's
  delta for it, so `accepted()` and the `min_accept` count would miss it. Decision: the worker's attempt is REJECTED
  (its row), and the slot becomes ACCEPTED as attempt + 1 with `worker_id = "local"` (T09a; T24 reworded).
- **T09, found in review: exclusion is per slot**, as the ticket and T22 say; the design's "for this round" was
  corrected.
- **T03, `n_candidates`: the design wins, 1..9** (the head plus at most eight slots; `scores` is capped at 9). The
  ticket was wrong and is corrected; code fixed.
- **T10: all four choices accepted.** Nullable `worker_id`, `lease_job_id`, `round_spec`; the `job_id` foreign keys
  on `dacp_slots` and `dacp_spot_checks`; `load_round` rebuilding `excluded` from attempt rows; `deadline_ms` and
  `last_now_ms` not stored (RESTART sets them again, T09a). Now written in design section 6.2. Noted, no action:
  `dacp_slots` has no replace guard, which is fine because its rows may be updated anyway.
- **T13: `train` bypasses the inference router.** No `PREFERENCE` entry. The DACP driver picks and pins the worker
  (T17, T22). `route` refuses `train` with `no_adapter`; the narrowed assertion in `tests/test_inference_router.py`
  (`set(PREFERENCE) == set(WORKLOADS) - {"train"}`) is the intended expectation.
- **T05: `select` refusing negative positions is right.** The ticket now says so.


- T19 example fix (orchestrator, 2026-12-02): the first `settings` example `(8, 8000, 3000, 500) -> 8` broke the design's own 80% rule (budget 6400 < 6500 needed); the example is now `(8, 8200, 3000, 500) -> 8` (budget 6560). Rule unchanged. Q2 (RUN at 180 s from the first eligible sample) and Q3 (strict `>` load, `<` memory floor) match the ticket text as written.


## Questions from the T06 to T21 batch (2026-12-02)

1. **BLOCKS T21 (and T11's use on a job manifest): `secret:generic_assignment` flags every real job manifest.** The
   default secret scanner (`privacy/scanners/secrets.py`, `_ASSIGN`) reads the key `tokens_train` as "token..." and the
   64-hex hash after it as a literal secret value. Only a hash made of one repeated character is let through, so
   salting (`records.encode_clean`, 4096 tries) cannot help: the key name is the cause, not the salt.
   `labels.put_record(job_manifest)` therefore always ends in `Unsendable`, and T21's `test_manifest_is_scanned_and_clean`
   (index row scanned, no findings) cannot pass. Options: rename the field (for example `train_tokens`; a record-format
   change, T03 and the design's 4.2 table), or change the scanner (forbidden by the ticket: "change anything in
   `privacy/`"). `tests/test_dacp_checkpoints.py` stores the manifest with `record_public` (no scan) to get on. The other
   records (checkpoint, head, round, receipt, eval) have no such key and scan clean.
2. T08 `round_gate`: the design says "`canary` as above". I used `canary_tol_e6` for the canary reason (and
   `round_tol_e6` for `probe`). If the round gate should use another tolerance for the canary, say so.
3. T08 `screen`: the cap checks compare exactly (`Fraction`) against `value_cap_e6 / 10^6` and `norm_cap_e6 / 10^6`; the
   reported `norm_e6` is `round(norm * 1e6)`. A receipt failure still reports `norm_e6`.
4. T12 `layout_for(job)`: the ticket gives it one argument but says it checks the state's layout, which only
   `state.hdt` holds. Implemented as `layout_for(job, state_layout)`; it returns the layout or raises.
5. T18 signatures. (a) `genesis` has no `at` but `insert_checkpoint` needs one: added keyword `at=None`, falling back to
   `gateway.clock()`. (b) The ticket says the bundle's parents include "each delta's `artifact:<hash>` label id, passed
   in", but `commit` has no parameter for them: added optional `delta_hashes` (slot to delta hash). (c) `job` in
   `commit` is the `JobManifest` record (the manifest hash is its `record_hash`). (d) In `genesis`/`commit`, `store` is
   the artifact store and `insert_checkpoint` is `dacp.store.insert_checkpoint(conn, ...)`.
6. T18 `verify_chain`: a round whose recompute fails ends the usable prefix (later rounds are not trusted); `evaluate`
   is then asked newest first within that prefix, genesis included. The returned count is the number of rounds in that
   prefix. `recompute` and `verify_chain` use only `store.get` (T30 wants that).
7. T16: with `mode = "mirror"` the `WorkerConfig` check for non-default settings covers only the serve keys, since the
   worker has no train settings yet (T15).
