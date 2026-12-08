# DACP ledger

Convergence carries integration's T15 and T20–T24 implementations. The loop's C01–C06 implementations
were superseded. Its T15 and T20 hardening is tracked in the work queue.
T15 hardening uses private staging directories, exclusive control flag creation, and immutable backend configuration.
T24 records an unreadable or tampered sampled recomputation input as unavailable for that round.
No replacement is taken from an unavailable local recomputation.

| Ticket | Status | Commit | Notes |
|---|---|---|---|
| T01 | done | f910806 | boundary tests pass vacuously for third-party/pure rules, as the ticket says |
| T02 | done | 05c199e | record codec; protocol.py gained aliases only; tests: 11 in test_dacp_records.py |
| T03 | done | da14bb7 | nine records. Ticket types `n_candidates` as SMALL while design 4.2 says 1..9: design wins, 1..9 (fixed in the 2026-12-01 review). Records use `kw_only=True` dataclasses because optional fields sit mid-list. |
| T04 | done | 1800cee | HDT1 codec; reference vector matches (112 bytes, expected SHA-256) |
| T05 | done | 1fbde15 | HTK1 codec in tensorfile.py; `select` also refuses negative positions (a negative index would wrap) |
| T09 | done | c7549c7 | `dacp/rounds.py`; 45 tests. Its four questions below are answered ("Architect answers", 2026-12-01; T09a 83e6312). |
| T10 | done | b9e06ba | schema v15, `dacp/store.py`, 12 gc roots; 11 tests in test_dacp_store.py |
| T13 | done | 39648dc | `train` workload in `inference/__init__.py`; 6 tests in test_dacp_jobspec.py |
| T09a | done | 83e6312 | restart deadline for TRAINING, `EVAL1_DONE` guard, spot replacement as ACCEPTED attempt+1 `local`, `replaced()`; store needed no change; rounds/store tests updated and added |
| T17 | done | 9fc129d | `Job.pin_worker`/`expect_sizes`; `start`/`advance`/`censor`; `train` accepted and pin-required; size match before download; 17 tests in test_dacp_dispatch_hooks.py. Three fixed output slots: "Architect answers, review 2", item 2. |
| T06 | done | 40327bd | `dacp/seeds.py`; 9 tests; all reference vectors match |
| T07 | done | 6b9f96f | `dacp/aggregate.py`; 9 tests; `test_bytes_are_stable` pins SHA-256 `c7bc6789...989b` (computed once here; confirmed equal on macOS by several full runs, architect answers 2026-12-02 section 18) |
| T08 | done | f03f842 | `dacp/verify.py`, `dacp/gate.py`; 10 tests in test_dacp_verify.py. Tolerances confirmed: "Architect answers, review 2", item 3. |
| T11 | done | b3b2dcf | `dacp/labels.py`; 8 tests. The scanner question below is answered ("Architect answers, review 2", item 1: fields renamed, scanner untouched). |
| T16 | done | 6fd24e9 | worker `mirror` mode, protocol enum, scheduler validator; 7 tests in test_dacp_mirror_mode.py; test_worker_server, test_dhca_protocol, test_dhca_scheduler green |
| T12 | done | a4c370c | `dacp/trainer/{core,__main__,fake_backend}.py`, `TrainerBackend` in interfaces.py; 11 tests. `layout_for(job, state_layout)` confirmed: "Architect answers, review 2", item 3. |
| T18 | done | 83d64ff | `dacp/checkpoints.py`; 14 tests. Signatures and `verify_chain` confirmed: "Architect answers, review 2", item 3. |
| T15 | done | 773a870 | Worker-local train planning, limits, controls, output slots and fake-backend tests. Train invokes Python with `PYTHONSAFEPATH=1` so the workspace cannot shadow the trainer. The public WorkerRuntime protocol remains byte-pinned; its concrete signature test checks its existing parameters plus the three T15 options. Live device check remains pending. |
| T20 | done | d529a80 | Sandboxed local evaluation and recomputation; output file bounds and types checked. Safe Python path prevents the input tree from shadowing the trainer. Fake recomputation matches the worker delta. |
| T21 | done | 19f1b1d | `dacp/coordinator.py` creates a scanned job manifest, experiment, job row and pinned genesis checkpoint after public-input and worker validation. `JobManifest.created_ms` now accepts 0..`2**53-1` using its own field kind; `COUNT` is unchanged. Tests: test_dacp_job_create.py, test_dacp_records.py. |
| T22 | done | 7fb6a3b | Round dispatch with pinned preflighted workers, persisted slot attempts, capped downloads and deadline release. 15 in-process fake-worker tests. |
| T23 | done | this commit | Screens and measures delivered deltas, gates the aggregate, and writes round accounting and verified checkpoints. Uses a lease-bound worker receipt to attribute a delta with another immutable origin. 16 fake-workflow tests. |
| T24 | done | see T24 commit | Spot checks rebuild the original local input tree from persisted hashes. Local recomputation supplies replacements under enforcement. Schema v16 records unavailable checks without an evaluator artifact or measurement and preserves existing ledger rows and guards. |
| T25 | done | this commit | Restartable job loop and final held-out gate, exact lease recovery, run-wide GC exclusion, and integer timing and work metrics. |
| T26 | done | this commit | `dacp/mirror.py` uploads public, scanned checkpoint objects through DHCA, catches up strict bounded chains, and announces the head last after a durable commit. Transfer failures are ledger notes and do not roll back the round. Eight in-process tests cover success, catch-up, retries, no-offer behavior, privacy and transaction ownership. |
| T27 | done | this commit | Finds local mirror heads, re-hashes and recomputes the checkpoint chain, and evaluates candidates locally before publishing an adopted prefix. Persists the importer identity and lineage through a local Handover. |
| T28 | done | this commit | Adds the `hera dacp` CLI for artifact imports, job creation and operation, preflight, manual rollback, mirror import, and adapter export. Uses the configured privacy policy, worker destination helper, and explicit local backend. |
| T30 | done | see commit | In-memory checkpoint verification and simulated takeover. A hash-corrupt object returns no adopted head and B stops. A verified prefix is resumed by B's own two workers on lineage 1. |
| T31 | done, live checks pending | 45bb607 | The architect answers (DACP-ARCHITECT-ANSWERS-2026-12-02.md section 1) resolved the question of 5414805 with a sibling monitor. Train offers require a fresh heartbeat and no control flags. |
| T32 | done | this commit | Builds deterministic train and evaluation HTK1 artifacts and the held-out ID list. Validates distinct class tokens and tokenized row metadata. Raw text stays in the temporary local tree, and dataset tokenization uses the sandbox. |
| T33 | done, live checks pending | 9d16951 | Header-only layout emission and MLX backend, as the architect answers (section 2) decided for the question of e480cad. The strict worker preflight record remains unchanged. |
| T34 | done, live checks pending | 3cd21f7 | PyTorch CPU and CUDA share device-independent layout emission and return measurement-only preflight reports, as the architect answers (section 3) decided for the question of df18f96. |
| T35 | partial, hardware pending | this commit | Read-only M2–M10 report and calibration manifest check. Missing measurements stay ungraded and operator evidence is bound to the current checkpoint. |
| T36 | done | this commit | Adds the DACP user guide, current command and data-build reference, explicit verification layers and unverified hardware/backend status; adds the DACP findings with no test yet to OPEN-BUGS. |
| T14 | split | | T14a (bwrap, `wsl-cuda`): done, 748462d (tests/test_dacp_sandbox_gpu.py, 11 pass + 1 skip without bwrap; live check not run). T14b (Seatbelt, `metal`): waits for SANDBOX-1 on a real Mac |
| T29 | done, with questions | 3efb612 | `dacp/sim.py`; 14 tests in test_dacp_sim.py; observed numbers match the ticket (see question 1 below) |

## T21 implementation decision (2026-12-02)

The ledger confirmed before implementation that `created_ms` is required in `params`; the caller supplies it and
`create_job` does not read a clock or draw randomness. The owner then approved widening only
`JobManifest.created_ms`. Its field kind now accepts 0..`2**53-1`, the largest exactly interoperable JSON integer;
`COUNT` and every other record field keep their existing bounds. Existing `experiments.store.create` continues to
assign its own experiment id and creation timestamp, as required by the ticket's helper call. The job and checkpoint
helpers receive the caller's `at`.

## T22 implementation notes (2026-12-02)

- The driver checks the lineage of the initial job inputs and refuses worker-origin artifacts anywhere in that
  lineage. It also refuses direct outbound worker objects. Only a verified, public checkpoint can supply the
  coordinator state for a later round, as described in DR6 and sections 4.7 and 6.1a. Dispatch still checks every
  upload through the existing transfer and gateway rules. Base model tree and member hashes are excluded from
  uploads before dispatch.
- A seeded window determines which examples belong to a shard. HTK1 serializes them by ascending id, matching T29.
  Equal fake deltas share the first immutable artifact origin; the slot and its receipt identify the lease that
  supplied each result.
- Round-spec retries start above the rejected tree's salt and retain the raw and quoted-digest scanner checks.
  Exhaustion raises a refusal. Worker results that arrive after the round deadline stay out of the round.

## T23 implementation notes

- The owner approved per-delivery attribution through the accepted lease and each worker's receipt. For an
  indexed delta owned by the worker, the contribution uses the delta hash. Otherwise it uses that worker's
  receipt, after checking the lease's task, worker, accepted epoch, and result tree, as well as the receipt's
  round specification, state, slot and delta. The slot record always retains the delivered delta hash and
  the contribution recorder still requires the output's immutable origin to match the worker.
- A delivered slot with an unverified receipt is audited without an attributed output. If the accepted lease
  and result tree cannot be bound to the slot, its contribution omits the lease reference as well and no
  fault is assigned to that lease. The slot is rejected even in calibration mode.
- Round accounting, diagnostics, checkpoint and pin updates are transactional. Checkpoint ordinals count
  committed checkpoints, while accounting and training use the scheduled round number.
- The round driver appends a screening or enforcement FAULT for a verified transport delivery when required.
  The existing reliability reader excludes later faults for an epoch with an accepted result, so this event
  exists for audit while the transport estimator still counts the epoch as accepted.

## T25 implementation notes

- The run and CLI GC apply hold the same exclusive lock for their whole operation. Each assigned lease also
  pins its indexed inference spec and input tree while the round remains unfinished, so an offline GC plan
  cannot remove the exact replay files after a crash. Terminal round persistence removes only those pins.
- Restore reads the persisted spec binding and does not rely on a new backend choice for an existing lease.
  A pre-T25 lease without a binding can resume only when exactly one matching indexed spec is still available.
  Recovered active leases are polled before new workers' preflights. The optional `backend_for` mapping
  selects future worker jobs, with the local backend as the default for a homogeneous worker set.
- The scoped observer in `dacp/labels.py` records inclusive scan calls made inside evaluation and commit
  helpers without double-counting embedded scans. Unscanned evaluation candidates stay excluded from the
  scan timer. Timing entries are additive across training, finishing and the final held-out evaluation.
  Older checkpoints without the steps summary are read from the trusted local artifact store.
- The run cap limits the work done by one invocation and leaves an unfinished job resumable. A final gate
  writes its advisory result and an adapter link. It does not write a decision row.

## Questions for the architect

- T25 follow-up: the existing job's eval-set hash is stored in its manifest, which GC does not traverse
  as an artifact tree. An offline GC past grace can collect an unpinned eval set. Job-input rooting across
  long idle periods is separate from the exact leased-worker replay files protected here.
  Answered by the architect answers (section 15): root `eval_sets` and `a_file` with append-only experiment
  `input` links (`eval-sets`, `lora-a`) written by `create_job`, as the takeover import already does; not with
  pins. Not built yet.
- T33: resolved by the architect answers (section 2). The local sandbox emits and validates a separate layout file.
- T34: resolved by the architect answers (section 3). CUDA and CPU share the same header-only layout and strict measurement contract.
- T31: resolved by the architect answers (section 1). The sibling process samples capability and publishes control files and a heartbeat.
- T30: resolved by coordinator instruction. A failed whole-chain integrity check returns no adopted head and B stops. The typed result records verified rounds, adopted head and round, initial and final losses, continuation count, and lineage. B resumes only a verified prefix. A simulated poison tail requires a prior honest round.
- T09 / design 4.7: the table moves TRAINING -> SCREENING (`run_eval_1`) when every slot is terminal or DELIVERED or SCREENED, so `run_eval_1` can start while a slot still awaits its SCREEN verdict. Implemented literally. Is that intended, or should SCREENING wait until no slot is DELIVERED? Answered: intended ("Architect answers" below; T09a 83e6312).
- T09: the tables give no action for RESTART, only "reload their leases". Used a new action string `reload_lease`, once per LEASED slot (the ticket's action list has no such string). RESTART is also exempt from the time-went-backward check (a restart starts a new monotonic clock) and does not touch `deadline_ms`; the caller must rebase it. Confirm. Answered: `reload_lease` and the skipped check are right; RESTART on a TRAINING round now sets the deadline ("Architect answers" below; T09a 83e6312).
- T09: log kinds for non-table cases. With `enforce=False`, a rejecting PROBE logs `slot_rejected_would, slot_accepted`; a rejecting GATE logs `round_rolled_back_would, round_committed`; a rejecting SPOT logs only `slot_replaced_would` (slot unchanged). The AGGREGATED transition and `LEASE_ENDED accepted` log nothing (the tables name no log kind). Confirm. Answered: confirmed ("Architect answers" below).
- T09: a `release` action is emitted once per LEASED slot dropped at the deadline; the caller finds which slots from the returned round. Answered: confirmed ("Architect answers" below).
- T03: the ticket types `n_candidates` as SMALL (0..65535) while design 4.2 says 1..9; followed the ticket. Answered: the design wins, 1..9 ("Architect answers" below).

T10 notes:
- Bumping `SCHEMA_VERSION` to 15 broke existing tests that hard-code 14 or list the tables of a stepped-back store. Updated them (expectation only, no check weakened): `== 14` became `== 15` in test_store, test_artifact_index, test_decisions, test_dhca_schema, test_experiments_store, test_toolpack_store, test_sessiona_integrate, test_sessionc_integrate; the "newer than this build" test now uses user_version 16; the stepped-back-store tests also drop the v15 tables (`_DROP_V15`, `_V15_TABLES` in test_store.py); the ledger gc-root test excludes the `dacp_*` roots from its ledger-only comparison.
- `tests/test_doctor.py::test_a_healthy_machine_is_all_ok` and `test_healthy_output_says_ready_and_json_has_counts_and_verdict` fail on this Linux box with and without my changes (checked with `git stash`); unrelated.
- Choices the ticket left open: `dacp_slots.worker_id`, `lease_job_id` and `round_spec` are nullable (an OPEN slot has none yet); `dacp_slots` and `dacp_spot_checks` have a foreign key `job_id -> dacp_jobs` like `dacp_rounds` (only `dacp_checkpoints.job_id` has none, per the ticket's note); `dacp_rounds.base_checkpoint` is NOT NULL; a slot's `excluded` is not a column, so `load_round` rebuilds it from the workers of the slot's earlier attempt rows plus its own worker when its state is OPEN or DROPPED-after-a-lease-fault. `deadline_ms` and `last_now_ms` are monotonic and are not stored.

T13 notes: `WORKLOADS` now has five entries, so `tests/test_inference_router.py` was updated (not weakened): the tuple check includes "train", `set(PREFERENCE) == set(WORKLOADS) - {"train"}` (the router has no preference list for `train`; no adapter declares it, so `route` refuses with `no_adapter` before it reads the snapshot), and the parametrized round-trip tests also run a `train` spec. Question: should `router.PREFERENCE` get a `train` entry, or is `train` meant to bypass the inference router entirely (T17 and T21 will say)? Answered: `train` bypasses the router and gets no `PREFERENCE` entry ("Architect answers" below; architect answers 2026-12-02, section 7). `train_spec(base_model=...)` takes the bare 64-hex hash and adds the `sha256:` prefix itself.

T17 notes and questions:
- `_pick` used to call `self.sleep` for its look-again pause; it now sets `run.pick_wait_ms` and `advance` returns it, so `advance` never sleeps and `run_job` sleeps the same value as before.
- Question: the worker (`_on_result`) lists record, stdout, stderr but drops duplicates by hash, so an empty stdout and stderr give two entries and `outputs[3:]` (the ticket's "beyond the first three") would then start one place early. The T15 worker should list the three slots even when two hashes are equal, or `_verify` should skip by hash. I followed the ticket literally (`outputs[3:]`); the tests give the command distinct stdout and stderr. Answered: the T15 worker lists all three slots, a repeated hash twice ("Architect answers, review 2", item 2).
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


## Architect review 2 (2026-12-02, commits 83bcc43..3e3ba04)

Verdicts. T09a (83e6312) ok. Merge of codex-fixes (36c5ec2) ok: it brings DHCA-1/2/3, SANDBOX-2, ARTIFACTS-1 to 5,
LOOP-1 and SCANNERS-5; the one change under `privacy/` (`scanners/pii.py`, SCANNERS-5) is the owner's own bug-fix
loop and makes the card rule stricter, not looser. T17 (9fc129d) fixed (short `train` result). T19 (bb9e3cb) ok.
T06 (40327bd) ok, vectors match. T07 (6b9f96f) ok. T08 (f03f842) fixed (`spot_verdict` could raise). T11 (b3b2dcf)
ok, one keyword added. T16 (6fd24e9) ok. T12 (a4c370c) fixed (field names; `steps_h` check). T18 (83d64ff) ok; its
tests fixed (manifest stored unscanned; the genesis test never reached the `A` check). No ticket broke a README
rule: `dacp/` is standard library only, opens no connection, never imports `hera.worker`, and `verify.py` and
`gate.py` import no model code.

Fixed in the review commit (tests first):
- Records: `tokens_train` -> `train_set`, `label_tokens` -> `label_ids`, `TrainReceipt.tokens` -> `tok_count`,
  `tokens_per_s` -> `tok_per_s`, `tokenizer_probe` -> `vocab_probe`; `records.CREDENTIAL_WORDS` and
  `check_field_names`, called by `register`.
- `records.example_job`: `canary_tol_e6` 1000 -> 50,000 (answer 6).
- `verify.spot_verdict` fails closed (`REL_L2_MAX_E6`) instead of raising on a layout mismatch, a non-finite value
  or a float32 overflow.
- `trainer/core.py`: a `round.json` whose `steps_h` differs from the manifest's is bad input (exit 2).
- `dispatch._verify`: a `train` result with fewer than three outputs is a mismatch before any download.
- `labels.put_tensors(..., scan=False)` for files that never leave the coordinator (answer 5).
- tests/test_dacp_checkpoints.py stores the manifest with `labels.put_record`; the genesis test now builds a whole
  chain whose manifest names an `A` from another seed. (The file has 13 tests; the "14" in the table is a miscount.)

## Architect answers, review 2 (2026-12-02)

1. **T21 blocker: rename the fields; the scanner is not touched.** The rule `secret:generic_assignment` matches
   any key that *contains* `password`, `passwd`, `secret`, `token`, `api_key`, `apikey` or `api-key`, followed by a
   value of 8 or more characters. So not only `tokens_train` + hash was hit: `label_tokens` with real token ids,
   `tokens` and `tokens_per_s` from 8 digits up, and `tokenizer_probe` + hash would all have been flagged, some of
   them only on real data. All five are renamed (list above). New rule, design section 4.2: no record field may
   contain one of those words; `records.register` refuses it; `tests/test_dacp_labels.py` fails if the scanner's
   word list and ours differ. This keeps the privacy path strictest: nothing in `privacy/` changes, no exemption
   exists, and a record that trips a scanner is still unsendable. Tree manifests and `train` job specs were
   checked too (file names such as `out/tokens.tok` and the entry `tokenize` do not match; tested). DACP-F1 (hex
   hashes against the card and tracking rules) is unchanged and still handled by salts. Never store a record with
   `record_public` to get around a finding. T21 can proceed.
2. **T17, three leading slots: the T15 worker always lists them.** For a `train` job the reply is record, stdout,
   stderr (all three, a repeated hash listed twice), then the output files in the fixed order of design section
   4.6. `_verify` now also refuses a `train` reply with fewer than three outputs. Chosen over "skip by hash"
   because the stdout and stderr hashes are only known after the record is downloaded, and the size check must
   come before any download. `command` jobs are listed as today. T15 step 5, T17 step 5 and T22 are updated.
   `Job.expect_sizes` refusing 0 and non-integers: confirmed.
3. **T08:** `round_gate` uses `round_tol_e6` for `probe` and `canary_tol_e6` for `canary`; `probe_tol_e6` belongs
   to `probe_verdict` only. Exact `Fraction` comparison of the caps and reporting `norm_e6` on a `receipt` failure:
   confirmed. **T12:** `layout_for(job, state_layout)` confirmed. **T18:** `genesis(..., *, at=None)`,
   `commit(..., delta_hashes=None)` (the round driver always passes it), `job` = the stored, salted `JobManifest`:
   confirmed. `verify_chain`: the first round that does not recompute ends the trusted prefix, the evaluator is
   asked newest first inside it, the count is the prefix length: confirmed and written into design section 6.4.
   **T16:** the mirror check covering only the serve settings is right for now; T15 step 2 adds the train half and
   a test for it.
4. **T14 is split.** T14a = bwrap half (`gpu="wsl-cuda"`, the two binds, `LD_LIBRARY_PATH`), provable here with the
   argv list; `GPU_MODES = (None, "wsl-cuda")`, so `"metal"` is refused by code until T14b. T14b = the two Seatbelt
   lines, after SANDBOX-1 is fixed and checked on a Mac. No sandbox rule the owner approved in DR3 changes; DR3
   point 5 now names T14b (a note was added inside DR3: the owner should see it). T15 and T20 depend on T14a.
   T29 needs only finished tickets and is pulled to the front. Order: T29, T14a, T21, T15, T20, T30, T22, T23,
   T24, T25, T26, T27, T28, T31, T32, T36. Waiting on hardware: T14b, the live checks of T33 and T34, T35.
5. **Scan cost and base weights (orchestrator's question).** The base model never passes the gateway in M1: the
   owner installs it on each machine with `hera dacp model import`, jobs name it by tree hash, a worker without it
   refuses. This was already the design (4.6, DR1, DR6); it is now a tested rule in T22. No worker-side download
   (rule 3) and no raw-binary scan exemption (a `privacy/` policy change needs its own decision record). Per
   round, only what is sent is scanned (about 14 s per 2.75 MB tensor file at the measured 0.2 MB/s); evaluation
   candidates are stored unscanned and cannot be sent. `scan_wall_ms` is a new metric (T25, T35). The scanner is
   the first RS-T02 candidate on these numbers, behind its own decision record and a byte-identical-findings
   test; M1 does not wait for it. Design section 6.1a.
6. **Found in review: the example canary tolerance stalled every honest toy run.** With `canary_tol_e6 = 1000`
   all three honest deltas were rejected as `canary` from round 5 on (26 of 30 rounds abandoned): an honest delta
   that corrects a momentum overshoot lowers the toy's canary loss by up to 7,897 millionths. T29, and every
   coordinator test from T23 on, would have gone STUCK. `example_job` now has 50,000, pinned by
   `test_example_tolerances_fit_the_honest_toy_run`. With it the real code reproduces the T29 expectations
   (honest: one rollback in round 2, loss 321,816 -> 0; `flip10` rejected in rounds 1, 2, 3, 5, 6; restart rule
   off: 29 rollbacks); T29's text now carries these numbers, and its `scale10` assertion also allows `canary`.
   Design risk 7 records the effect as something the real calibration run must look for.

Not decided here, for the owner: nothing blocks. To note: the note added inside DR3 (answer 4), and that a Mac
worker before T14b can only train with `train_gpu = ""`, which relies on today's open Seatbelt profile
(SANDBOX-1); nothing measured that way counts for the milestone.


## Questions from the T29 batch (2026-12-02)

1. **T29, the spot draw.** The ticket says the spot draw uses a fixed test key (32 bytes of 0x11) and that all
   scenarios use `example_job` (`spot_num/spot_den = 1/4`). With the keyed draw on in every scenario, `dacp-corrupt`
   gives: `w3` rejected `probe` in rounds 1, 2, 3, 5, 6 and 26, `spot` in round 12, `canary` in rounds 18 and 30, final
   loss 1. The ticket's own expected numbers (probe in 1, 2, 3, 5, 6 only, final loss 2) and its assertion "every
   rejection reason is `probe` or `norm_cap`" are reproduced exactly only WITHOUT any spot draw outside `dacp-lazy`.
   Implemented: `dacp-lazy` (`enforce_spot_all`) checks every delivered slot every round (the ticket's "spot in all 30"
   cannot come from a draw that picks one slot of three); other scenarios run no spot check by default; the keyed draw
   is `simulate(..., spot_draw=True)` and has a test. Which is meant: no spot check outside `dacp-lazy`, or the keyed
   draw everywhere with the corrupt assertions widened? Nothing was tuned.
2. **T29, `dacp-mixed` needs a per-round fault, but `SimTrainWorker` has one `fault`.** Implemented without changing
   the dataclass: the cycling worker is four `SimTrainWorker("w3", fault, fault_rounds=...)` entries with the same
   `worker_id` and disjoint `fault_rounds`; a worker takes the entry whose `fault_rounds` holds the round (empty =
   every round), honest if none; the first entry's `profile` counts. Confirm, or give the field you want.
3. T29 `Result` also has `losses_e6_initial` (the test text uses that name) and `spots` (round, worker, evaluator's
   norm_e6, rel_l2_e6, ok), which the lazy-worker assertion needs.
4. T29 timing: a lease starts at the round start (or at the re-assignment), the worker delivers at `end - 1`, TICK at
   `end`; a worker that falls asleep in `(lease start, end)` loses the lease at that time (`expired`) and the slot is
   re-offered to any awake worker holding no slot and not excluded (none, with 3 workers and 3 slots).

## T26 replication note (2026-12-02)

The mirror path refuses any artifact whose indexed origin starts with `worker:`. In the fake-worker fixture,
default Nesterov with identical worker deltas makes round-one momentum byte-identical to a raw worker delta, so
that committed round is retained locally and the mirror result records `worker-owned artifacts cannot be replicated`.
No metadata is relabeled and no bytes are sent. The successful replication and catch-up fixtures use the supported
SGD setting with a non-unit learning rate, where the persisted checkpoint objects do not alias worker outputs.
This origin collision is an operational limitation of byte-identical artifacts under the current global index; any
future change must preserve the prohibition on transmitting worker-origin outputs. The architect answers (section 10)
keep this refusal; new ticket T37 (no-alias rule) gives derived files a fresh salt so they stop aliasing worker
outputs. Not built yet.


## T27 takeover notes (2026-12-02)

- Adoption requires locally held, publicly labelled inputs. The importer copies objects by expected hash, decodes
  foreign records, recomputes the chain, and applies the round gate against a fresh local genesis measurement.
  Only the adopted prefix is indexed and marked verified. The Handover keeps the announced and adopted checkpoint
  hashes, the number of recomputed rounds, and the importer's own adopted-state evaluation report.
- The existing evaluator's sandbox and output checks also process the staged objects. The typed measurement binds
  the requested candidate order and report. Verified rows, the new experiment, the local handover and the head pin
  are published in one transaction under the DACP/GC lock. The experiment roots the handover and evidence so a
  new process can resume from the adopted checkpoint with its own coordinator identity and a higher lineage.
- The six-round fake source uses Nesterov with two legitimate workers completing different step counts. This
  avoids the T26 identical-delta alias and a separate SGD alias found in the red fixture. When zero SGD momentum
  shares the genesis hash, committing it again adds predecessor ancestry to that hash, and the existing
  worker-origin lineage check refuses round-three preflight. Both origin checks remain in force. The architect
  answers (section 10) keep both checks; T37 reuses the predecessor's momentum when its tensors are unchanged and
  gives each job its own genesis object (OPEN BUG DACP-F4 first). Not built yet.

## T28 CLI notes (2026-12-02)

- The test-first CLI run failed all eight initial command cases because `hera` had no `dacp` parser. After adding
  the command, eleven CLI tests pass, including a fake-worker run and preflight, manual rollback into a new lineage,
  and import wiring to `find_heads`, `import_chain`, and `measure_unindexed` with a new spot key.
- `local_head` honors a manually pinned verified checkpoint and its descendant lineage while retaining
  `dstore.canonical_head` for generic verified-chain ordering. It verifies the experiment ledger, validates the
  human actor and sole head pin, and walks at most `checkpoints.MAX_CHAIN` predecessor links. Rollback holds the
  coordinator run lock across head validation and the atomic note/pin/status write. It refuses finished jobs
  because their experiment output links are final; supporting rollback after finish needs a defined experiment
  fork contract.
- The run fixture uses one fake worker, no mirrors, and compatible Nesterov settings. All existing provenance,
  privacy, scanner, and worker-origin checks remain enabled.

## T20 convergence validation (2026-12-04)

- Validate local runner backend, entry, sandbox flag and wall time before launch. Resolve the configured model
  directory and retain the tokenizer's model-directory argument.
- Evaluation verifies canonical manifest bytes and public input labels before starting the subprocess.
  Both local runners accept only single-link regular output files.
- Ten regression cases reproduced the gaps. The 89 focused local runner, takeover, coordinator, boundary,
  network isolation and authority isolation tests passed after the fixes.

## T31 sibling monitor (2026-12-04)

- Capability schema 2 reports optional thermal state and the highest NVIDIA temperature. The cheap load
  sampler uses battery, thermal, logical cores, load and available memory only.
- A separate monitor publishes yield or throttle flags and an owner-only heartbeat. The worker refuses
  train offers without a fresh heartbeat or while a flag is present. Preflight and the worker import
  allowlist retain their existing behavior.
- Focused verification reported 173 passed and 6 skipped. A Linux CLI smoke test observed the heartbeat;
  recorded probe samples cover the temperature mappings pending real-device checks.

## T33 local layout and MLX backend (2026-12-04)

- The coordinator validates layout requests and outputs against the exact layer range and target names.
  Layout emission requires a public model tree, no worker connection and a CPU-only sandbox.
- Added the MLX backend with frozen base weights and A matrices, trainable B matrices, and strict
  measurement-only worker preflight. Header and fake backend tests run without Metal.
- Three existing CLI workflows require a usable OS sandbox and report SandboxUnavailable on this cloud
  instance. The same failures reproduced on the convergence base. The real Metal tests await HW4.

## T34 PyTorch backend (2026-12-04)

- The backend uses local safetensors and frozen base weights. It trains B with AdamW in PEFT orientation,
  keeps A frozen, and uses the same header-only layout for CPU and CUDA. CPU preflight reports float32
  and Linux memory counters; CUDA reports float16 and CUDA memory counters.
- The focused run in an isolated CPU environment passed 32 tests with 3 skips. The tiny locally generated
  model verified zero-B logits, frozen weights, layout, training, evaluation, and the nine preflight fields.
  CUDA sandbox and numerical-noise measurements await HW4.

## T31 constructor compatibility (2026-12-04)

- Retain optional defaults for callers constructing CapabilityRecord directly.
  The full-suite collection had exposed four fixtures using the previous constructor. The capability,
  runtime, model CLI, lock, session, worker and isolation regression run passed 338 tests.

## T33 MLX arithmetic follow-up (2026-12-04)

- A tiny fake model exercising real MLX CPU arithmetic caught two problems in MLX gradient
  checkpointing. The checkpoint helper lives in `mlx.nn.utils` and discrete prompt indices
  need an explicit stop-gradient at the checkpoint boundary.
- The optional MLX CPU run covered the zero-B identity, frozen parameters, training loss,
  and evaluation. It used synthetic device memory counters. Metal and the production model
  remain live checks.
