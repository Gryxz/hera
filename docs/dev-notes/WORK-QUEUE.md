# Work queue (long-pass loop)

`scripts/agent-loop.sh` works through this list, one unchecked item per iteration and from the top down. It follows
[AGENT-LOOP.md](AGENT-LOOP.md).

Item markers:
- `[ ]` open
- `[x]` done (add the commit hash)
- `[?]` blocked (add the reason, and the question under "Questions" below)
- `[-]` refuted or not needed (add why)

Lines starting with `HW` need real hardware or the owner. The loop skips them unless it is told it is on that machine
(see AGENT-LOOP.md). In this queue every HW item's id starts with `HW` and carries `[HW=mac]`, `[HW=wsl]` or
`[HW=both]` after it. `HW=wsl` means any Linux machine where bwrap works as a normal user (the WSL2 machine, or
another Linux box).

Rewritten on 2026-12-03 for Alex's Codex loop (see [HANDOVER-ALEX-2026-12-03.md](HANDOVER-ALEX-2026-12-03.md)).
Conventions for the items below:
- `pytest` means `.venv/bin/python -m pytest -q -p no:cacheprovider`.
- "Isolation set" means `tests/test_network_isolation.py tests/test_authority_isolation.py
  tests/test_dacp_boundaries.py tests/test_ui_boundaries.py`. Run it with every item (AGENT-LOOP step 5).
- `after: X, Y` means: skip this item, the same way as an HW line, until X and Y are `[x]`.
- An item whose checks end `WAITING-OWNER` (CODEX-LIVE-DEVICE-LOOP.md) is marked `[?]`, with the owner step under
  "Questions", never `[x]`.
- **Read** is the spec to read first, **Files** the only files the item may change, **Accept** the commands that must
  pass, and **Source** where the item comes from.
- Never edit `tests/test_network_isolation.py` or the import allow-list tests (AGENTS.md rule 3). Never weaken a
  check (rule 1). If an item seems to need either, mark it `[?]` and ask.

## A. Fix what is red
The full suite at b26cdec (2026-12-03) gave 6 failed, 6035 passed, 59 skipped. No failure came from the merges; see
the handover. Two items follow from it.
- [x] A3 (265494c) Make the two "healthy" doctor tests independent of an ambient `HTTPS_PROXY`.
  - Read: `src/hera/doctor.py` around line 205 (the ambient-proxy WARN), `tests/test_doctor.py` fixture `healthy`
    (line 29).
  - Files: `tests/test_doctor.py` (the `healthy` fixture only: `monkeypatch.delenv` of `HTTPS_PROXY`,
    `https_proxy`, `ALL_PROXY`, `all_proxy`, with `raising=False`). Do not change `doctor.py` or its warning.
  - Accept: `pytest tests/test_doctor.py tests/test_final_review_cli_setup.py tests/test_open_doctor.py
    tests/test_review_followups.py` gives 0 failures twice: with `HTTPS_PROXY=http://127.0.0.1:9` set and with the
    proxy variables unset. The tests that assert the proxy WARN and OK (`tests/test_final_review_cli_setup.py` lines
    60-74, `tests/test_review_followups.py` line 93 on) are unchanged and still pass.
  - Source: integration report 2026-12-03 (failures 4 and 5); RUST-SESSION-HANDOVER.md "Known failures now".
- [x] A4 (46269f9 (OPEN BUG TEACHER-1; fix the count, not the documented resend)) Teacher-review flake: try to reproduce, refute first.
  - Read: `tests/test_teacher_review_recording.py` line 61 (`7 == 8` on `model_calls`); `docs/HANDOVER-NEXT.md` line
    173 (suspected silent retry after a transport failure).
  - Files: a new `tests/test_open_teacher_review.py` and `docs/dev-notes/OPEN-BUGS.md`, only if it reproduces.
  - Accept: if a deterministic trigger is found (for example a forced transport failure), a strict-xfail test
    `OPEN BUG TEACHER-1` that fails on current code plus an OPEN-BUGS row. If not, run the file 20 times
    (`for i in $(seq 20); do pytest tests/test_teacher_review_recording.py || break; done`), note the count under
    "Log", and mark this `[-]` with why. No fix in this item.
  - Source: integration report 2026-12-03 (failure 6); `docs/HANDOVER-NEXT.md:173`.

## B. Docs left open by the merges and the architect answers (docs only)
- [x] B4 (032a66c) Remove stale statements from the handover and design docs.
  - Read: RUST-SESSION-HANDOVER.md "Remaining" item 7 and "Known failures now"; DR-CLI-PROVIDERS.md section 12
    (last paragraph) and section 13 rows P6 and P9; MERGE-PLAYBOOK-GRYXZ.md section 3.
  - Files: `docs/dev-notes/RUST-SESSION-HANDOVER.md`, `docs/dev-notes/DR-CLI-PROVIDERS.md`,
    `docs/dev-notes/MERGE-PLAYBOOK-GRYXZ.md`.
  - Do: RUST-SESSION-HANDOVER no longer says `python -m hera.cli` crashes (B3, 14b9baf fixed it) or that
    `test_continue.py` has 2 known failures (A1, 51fdd44). In its "Still open" list, decisions 1, 2, 5 and 8 are
    marked taken, naming D-SIGN, D-DEFAULT, D-C1 and D-DISPATCH (OWNER-DECISIONS-2026-12-02.md).
    DR-CLI-PROVIDERS section 12 and the P6 and P9 acceptance say "`tests/test_continue.py` with no failures".
    MERGE-PLAYBOOK-GRYXZ gets a top line: executed (F1 1c5494c, F2 13eadfc, F3 a2f3868; PR 20 plus the
    claude-branch merge b26cdec).
  - Accept: `.venv/bin/python -m hera.cli --help` and `pytest tests/test_continue.py` exit 0; `grep -n "known A1"
    docs/dev-notes/DR-CLI-PROVIDERS.md` prints nothing; `pytest tests/test_docs_paths.py` passes.
  - Source: inventory HANDOVER-DOCS and I6 (2026-12-03).
- [x] B5 (b5f923d) Apply the ledger and doc edits that DACP-ARCHITECT-ANSWERS-2026-12-02.md assigns.
  - Read: DACP-ARCHITECT-ANSWERS-2026-12-02.md sections 1-3 ("Ledger"), 8 ("Docs"), 9, 11, 12-14, 15, 16-17, 18 and 19.
  - Files: `docs/dev-notes/DACP-LEDGER.md`, `DACP-TASKS.md`, `DACP-MILESTONE-1.md`, `CLEANUP-LATER.md`,
    `CODEX-PROGRESS.md`, `docs/DACP.md`.
  - Do: the T31, T33 and T34 rows no longer say SKIPPED-UNCLEAR and point at answers sections 1-3. Replace the
    refs ef6fddd, 52b2d96 and 2132855 (they do not exist in the repository) with 5414805 (T31), e480cad (T33) and
    df18f96 (T34), the same patches as they landed on this branch. T09, T17, T08, T11, T12 and T18 drop "with
    questions". The T03 note says "design wins, 1..9". The "Questions for the architect" bullets are marked
    answered. CLEANUP-LATER.md gets the reliability-estimator limit (section 9). DM1 6.1, 6.3 and 7.2 and TASKS T23,
    T28, T29, T31 and T33 carry the sentences the answers quote. CODEX-PROGRESS "Questions" on T31, T33, T34 and zero
    SGD momentum are marked answered (sections 1, 2, 3, 10).
  - Accept: `grep -n "SKIPPED-UNCLEAR\|ef6fddd\|52b2d96\|2132855" docs/dev-notes/DACP-LEDGER.md` prints nothing;
    `pytest tests/test_docs_paths.py` passes.
  - Source: inventory I8 and DACP-LEDGER-DOCS.
- [x] B6 (4824a65) Correct the R7 acceptance text and the stale R7-A docstring.
  - Read: DR-RUST-2.md section 9 "### R7" Accept line (line ~492); `.github/workflows/ci.yml` job `native-parity`;
    RUST-SESSION-HANDOVER.md "Remaining" item 3 and "R7-A integration review" second bullet.
  - Files: `docs/dev-notes/DR-RUST-2.md`, `tests/test_gateway_native.py` (the docstring of
    `assert_each_transport_ran`, line ~409, wording only).
  - Accept: the R7 line reads `cd rust && cargo build --locked --features test-seams --target-dir target/seams` and
    says the six existing files run against the plain build and only `tests/test_gateway_native.py` against the
    seams build. `grep -n "OPEN BUG R7-A\|Until the row names" tests/test_gateway_native.py` prints nothing.
    `git diff` of the test file touches only the docstring. `pytest tests/test_gateway_native.py` passes (it skips
    without the binaries; CI's `native-parity` job runs it).
  - Source: inventory C-R7DOC, R7-ACCEPT-TEXT, CLEANUP-R7A-DOCSTRING.
- [x] B7 (3821eca) Record the doctor test-build hint as a cleanup, not a change.
  - Read: RUST-SESSION-HANDOVER.md "Questions from the builders", R7 second bullet.
  - Files: `docs/dev-notes/CLEANUP-LATER.md`.
  - Accept: CLEANUP-LATER.md has a line: `doctor.check_gateway` finds the test-seams hint by substring; a
    `test_build` key in `native.describe()` would be sturdier. No code change.
  - Source: inventory CLEANUP-DOCTOR-KEY.

## C. DACP tickets (DACP-TASKS.md; all CI-provable with the `fake` backend)
T15 hardening and T20 grafts must land before the real-hardware DACP job (gate 2).
- [x] C18 (d706265, Alex) T15 hardening grafted from loop C02.
  - Read: MERGE-PLAYBOOK-GRYXZ.md section 3 step 4, "T15 hardening from loop C02"; DACP-TASKS.md "## T15".
  - Files: `src/hera/worker/runtime.py`, `src/hera/worker/server.py`, new tests in `tests/test_worker_runtime.py`
    and `tests/test_dacp_worker.py` (new tests only).
  - Do: staging in a self-cleaning temp dir inside `models_root`; control files with `O_CREAT|O_EXCL`, mode 0600,
    in a 0700 dir, under a lock, a symlinked control path refused; `check_id` on the model tree; `train_backends`
    as a tuple; tests for exact argv, stale flags removed at `__init__`, non-bool `train_enabled` refused. Do NOT
    port the `-I` launch flag.
  - Accept: `pytest tests/test_worker_runtime.py tests/test_dacp_worker.py` plus the isolation set.
  - Source: inventory A-T15H; old queue line "T15 hardening from loop C02".
- [x] C19 (f5ca4c1, Alex) T20 grafts from loop C03 (local evaluation validation).
  - Read: MERGE-PLAYBOOK-GRYXZ.md section 3 step 4, "T20 grafts from loop C03"; DACP-TASKS.md "## T20".
  - Files: `src/hera/dacp/localrun.py`, `src/hera/dacp/coordinator.py`, new tests in `tests/test_dacp_localrun.py`.
  - Do: `evaluate` refuses when `records.encode(manifest)` differs from the stored job bytes;
    `labels.require_public` on `manifest.a_file` and `eval_sets`; `LocalConfig` validation (backend, `wall_s`
    1..86400, `allow_unsandboxed` a bool) and entries checked against `TRAIN_ENTRIES`; output files with
    `st_nlink != 1` refused; `realpath` of the model dir; a `local_cfg()` test helper that uses the real sandbox
    where one exists. Keep `--model-dir` for tokenize. One failing-first test per change.
  - Accept: `pytest tests/test_dacp_localrun.py tests/test_dacp_run.py tests/test_dacp_cli.py` plus the isolation
    set. (Three `test_dacp_cli.py` run tests need a working sandbox; see the Log.)
  - Source: inventory A-T20G.
- [x] C20 (815058f) DACP-F4: strict-xfail reproduction and OPEN-BUGS row (a negating delta poisons the shared genesis label).
  - Read: DACP-ARCHITECT-ANSWERS-2026-12-02.md section 10 ("DACP-F4, reproduced").
  - Files: new `tests/test_open_dacp.py`, `docs/dev-notes/OPEN-BUGS.md`.
  - Accept: `pytest tests/test_open_dacp.py` shows `test_negating_delta_cannot_poison_genesis_lineage` as xfailed,
    marked `xfail(strict=True, reason="OPEN BUG DACP-F4: ...")`. The OPEN-BUGS row under "Found while designing
    DACP" says the impact is every job on that layout created before the fix. If it does not reproduce on this
    branch, record the refutation and mark `[-]`.
  - Source: inventory A-F4 / DACP-F4-T37.
- [x] C21 (674a48d) T37 no-alias rule: fresh salts for derived files, per-job genesis, predecessor reuse. after: C20
  - Read: DACP-ARCHITECT-ANSWERS-2026-12-02.md section 10, "Exact changes (ticket T37)".
  - Files: `src/hera/dacp/labels.py`, `src/hera/dacp/checkpoints.py`, `src/hera/dacp/coordinator.py`,
    `tests/test_dacp_mirror.py`, `tests/test_dacp_checkpoints.py`, `tests/test_open_dacp.py`,
    `docs/dev-notes/DACP-MILESTONE-1.md`, `docs/dev-notes/OPEN-BUGS.md`.
  - Do: the DACP-F4 test XPASSes; remove its marker in the same commit. New tests:
    `test_two_jobs_on_one_layout_have_distinct_genesis_states`, `test_identical_deltas_under_nesterov_replicate`,
    `test_sgd_momentum_is_reused_and_round_three_preflights`, `test_recompute_accepts_a_salted_state`. Rewrite
    `test_worker_owned_checkpoint_object_refuses_replication_after_commit` to build its worker-origin object
    directly, keeping every refusal assertion (the architect answer sanctions this rewrite; it is not a
    loosening; say so in the commit). `mirror._prepare`, `_public_local_label`, `_check_job_provenance`,
    `index.record` and `privacy/` are unchanged. No schema change.
  - Accept: `pytest tests/test_open_dacp.py tests/test_dacp_mirror.py tests/test_dacp_checkpoints.py
    tests/test_dacp_mirror_mode.py tests/test_dacp_takeover.py tests/test_dacp_labels.py` plus the isolation set.
  - Source: inventory A-T37.
- [x] C22 (be28e73) T25 follow-up: root `eval_sets` and `a_file` as experiment input links.
  - Read: DACP-ARCHITECT-ANSWERS-2026-12-02.md section 15; DACP-LEDGER.md "Questions for the architect", T25.
  - Files: `src/hera/dacp/coordinator.py`, `tests/test_dacp_job_create.py`, `tests/test_dacp_run.py` (new tests
    only), `docs/dev-notes/DACP-MILESTONE-1.md`.
  - Do: `create_job` links `('eval-sets', eval_sets)` and `('lora-a', a_file)` inside its `_atomic` block;
    `run_job` back-fills the links for older jobs and refuses with a `ValueError` naming the hash when an input
    is gone. `REFERENCING_TABLES`, gc and the triggers are unchanged; no schema change.
  - Accept: new tests `test_job_inputs_survive_gc_past_grace`, `test_run_refuses_when_an_input_was_collected`,
    `test_run_links_inputs_of_a_pre_fix_job` pass with `pytest tests/test_dacp_job_create.py tests/test_dacp_run.py
    tests/test_dacp_store.py` plus the isolation set.
  - Source: inventory A-T25R / DACP-T25-LINKS.
- [x] C23 (1eaf43a) T28: pin the refusal of rollback after finish.
  - Read: DACP-ARCHITECT-ANSWERS-2026-12-02.md section 11.
  - Files: `tests/test_dacp_cli.py` (new test only), `docs/dev-notes/DACP-MILESTONE-1.md`,
    `docs/dev-notes/DACP-TASKS.md`.
  - Accept: `pytest tests/test_dacp_cli.py -k rollback_refuses_a_finished_job` passes: exit 3, and the head pin,
    lineage, experiment events and job status are unchanged. The DM1 6.3 "Manual" bullet gets the sentence about
    finished and stopped jobs. No code change. The test needs a working sandbox; if Codex's own sandbox blocks
    `sandbox-exec`, record "needs a run outside Codex" under Questions and mark `[?]`.
  - Source: inventory A-T28 / DACP-T28-TEST.
- [x] C24 (a1d1134) T29: test the keyed spot draw configuration.
  - Read: DACP-ARCHITECT-ANSWERS-2026-12-02.md section 12.
  - Files: `tests/test_dacp_sim.py` (new test only), `docs/dev-notes/DACP-TASKS.md`.
  - Accept: `pytest tests/test_dacp_sim.py` with `test_keyed_spot_draw_keeps_every_safety_property`
    (`spot_draw=True`): honest and churn promote with no rejection; corrupt rejects only w3, reasons within
    {probe, canary, norm_cap, spot}, a second `state_sha256` constant pinned; mixed unchanged; calibration has at
    least one `slot_replaced_would` and no applied spot. Tolerances, `spot_num/den`, the honest hash and the
    default `spot_draw=False` are unchanged.
  - Source: inventory A-T29a / DACP-T29-TESTS.
- [x] C25 (6cf139a) T29: refuse overlapping duplicate worker entries and unknown faults in the simulator.
  - Read: DACP-ARCHITECT-ANSWERS-2026-12-02.md sections 13 and 14.
  - Files: `src/hera/dacp/sim.py`, `tests/test_dacp_sim.py` (new tests only), `docs/dev-notes/DACP-TASKS.md`.
  - Do: `_Run.__init__` raises `ValueError` on overlapping or empty `fault_rounds`, differing profiles, or a fault
    not in `FAULTS`; `simulate_takeover` raises too. Update the docstring and TASKS T29 steps 2, 5 and 6.
    `SimTrainWorker` fields are unchanged.
  - Accept: `pytest tests/test_dacp_sim.py` with `test_duplicate_worker_entries_must_be_disjoint` and
    `test_unknown_fault_is_refused`; existing tests unchanged and green.
  - Source: inventory A-T29b.
- [x] C13 (45bb607, Alex: 173 passed, 6 skipped; live checks are HW4) T31 capability fields and the yield monitor as a sibling process.
  - Read: DACP-ARCHITECT-ANSWERS-2026-12-02.md section 1 "Exact changes" first, then DACP-TASKS.md "## T31".
  - Files: `src/hera/capability.py`, `docs/CAPABILITY.md`, new `src/hera/dacp/yieldmon.py`,
    `src/hera/worker/server.py` (no new import statement), new `tests/test_dacp_yield.py`.
  - Accept: `pytest tests/test_dacp_yield.py tests/test_capability.py tests/test_hunt7_capability.py
    tests/test_worker_runtime.py tests/test_worker_server*.py` plus the isolation set. `test_dacp_yield.py` holds
    the ticket tests plus `test_train_worker_without_a_live_monitor_refuses_train_offers` (no monitor file, or one
    31 s old, gives busy), `test_yieldmon_imports_only_capability_and_eligibility` and the two subprocess import
    checks. The existing capability, allow-list and boundary tests are unchanged. The `pmset therm` and
    `nvidia-smi` live checks are opt-in.
  - Source: old queue C13; inventory A-T31.
- [x] C16 (9d16951, Alex; live checks are HW4m) T33 shared layout plumbing (`--emit-layout`) and MLX backend code with opt-in tests.
  - Read: DACP-ARCHITECT-ANSWERS-2026-12-02.md section 2, then DACP-TASKS.md "## T33".
  - Files: `src/hera/interfaces.py`, `src/hera/dacp/records.py`, `src/hera/dacp/trainer/core.py`,
    `src/hera/dacp/trainer/__main__.py`, `src/hera/dacp/trainer/fake_backend.py`, `src/hera/dacp/localrun.py`,
    `src/hera/dacp/cli.py`, new `src/hera/dacp/trainer/mlx_backend.py`, `pyproject.toml` (extra `dacp-mlx` only),
    `tests/test_dacp_trainer.py`, `tests/test_dacp_cli.py` (new tests only), new `tests/test_dacp_mlx_backend.py`.
  - Accept: `pytest tests/test_dacp_trainer.py tests/test_dacp_cli.py tests/test_dacp_mlx_backend.py` plus the
    isolation set: the five section-2 tests in test_dacp_trainer and the four in test_dacp_cli pass with the fake
    backend; `test_preflight_uses_configured_backend_and_selected_worker` is unchanged and green; with the extra
    absent, `test_dacp_mlx_backend.py` is fully skipped. `pyproject.toml` keeps `dependencies = []`; mlx is imported
    only inside methods. `PreflightReport`, `ENTRIES`, `TRAIN_ENTRIES`, the worker files and the allow-lists are
    unchanged. The live half is HW4m.
  - Source: old queue C16; inventory A-T33.
- [x] C17 (3cd21f7, Alex: 32 passed, 3 skipped on CPU; CUDA live checks are HW4w) T34 torch backend code (CUDA/CPU) with CPU tests. after: C16
  - Read: DACP-ARCHITECT-ANSWERS-2026-12-02.md section 3, then DACP-TASKS.md "## T34" (where they conflict on CUDA
    `compute_dtype`, the ticket text wins).
  - Files: new `src/hera/dacp/trainer/torch_backend.py`, `pyproject.toml` (extra `dacp-cuda` only), new
    `tests/test_dacp_torch_backend.py`.
  - Accept: `pytest tests/test_dacp_torch_backend.py tests/test_dacp_trainer.py` plus the isolation set.
    `layout()` reads safetensors headers only; torch-cpu preflight makes no `torch.cuda` call and returns exactly
    nine keys with `compute_dtype` fp32. The four CPU tests pass where torch is installed and skip elsewhere. No
    module-level torch import. The live half is HW4w.
  - Source: old queue C17; inventory A-T34.
- [x] C26 (f6b10ee) DACP-F1: strict-xfail test (hex hashes in a tree manifest trip the card or tracking rule).
  - Read: OPEN-BUGS.md "Found while designing DACP", row DACP-F1; `dhca/transfer.py` `scan_artifact`.
  - Files: `tests/test_open_dacp.py` (new test), `docs/dev-notes/OPEN-BUGS.md` (name the test in the row).
  - Accept: `pytest tests/test_open_dacp.py` shows the new test xfailed under `strict=True`, reason
    `"OPEN BUG DACP-F1: ..."`, or a recorded refutation. No fix: the fix touches the privacy path (Question Q5).
  - Source: inventory A-DACPF; OPEN-BUGS.md line 25.
- [x] C27 (4deb8b3) DACP-F2: strict-xfail test (the worker `store_root` grows without collection).
  - Read: OPEN-BUGS.md row DACP-F2; `worker/runtime.py` `put_tree`, `put`.
  - Files: `tests/test_open_dacp.py` (new test), `docs/dev-notes/OPEN-BUGS.md`.
  - Accept: as C26, reason `"OPEN BUG DACP-F2: ..."`. No fix (Question Q6).
  - Source: inventory A-DACPF; OPEN-BUGS.md line 26.
- [-] C28 (a28741e: refuted. No product path reaches the expiry under the default LeaseConfig; recorded in OPEN-BUGS. Q6 still asks for the intended margin) DACP-F3: strict-xfail test (a command job with `wall_s` near 1800 is expired in COLLECTING).
  - Read: OPEN-BUGS.md row DACP-F3; `dhca/leases.py` lines 39 and 201-204; `worker/server.py` line 127.
  - Files: `tests/test_open_dacp.py` (new test), `docs/dev-notes/OPEN-BUGS.md`.
  - Accept: as C26, reason `"OPEN BUG DACP-F3: ..."`. No fix (Question Q6).
  - Source: inventory A-DACPF; OPEN-BUGS.md line 27.
- [ ] C29 T35 script and its two tests (no hardware run). after: C13, C16, C17, HW3
  - Read: DACP-TASKS.md "## T35"; DACP-ARCHITECT-ANSWERS section 19 (the runbook starts the monitor with the worker).
  - Files: new `scripts/dacp_live.py`, new `docs/dev-notes/DACP-LIVE.md`, new `tests/test_dacp_live.py`.
  - Accept: `pytest tests/test_dacp_live.py` with `test_report_marks_pass_and_fail_from_fixture_numbers` and
    `test_calibrate_refuses_an_enforced_job` passing as pure or skipped tests. The script never lowers a tolerance,
    never starts an enforced job, never stops the model server. The run itself is human step H12.
  - Source: inventory HW-T35.
- [x] C30 (c3c7440) T19 (optional, low priority): the resume-wait anchoring assertion.
  - Read: DACP-ARCHITECT-ANSWERS-2026-12-02.md section 5 "Exact changes".
  - Files: `tests/test_dacp_eligibility.py` (new test only).
  - Accept: `pytest tests/test_dacp_eligibility.py`: from `State('PAUSE', None)` with the first eligible sample at
    10_000, the state is PAUSE at 180_000 and RUN at 190_000. `eligibility.py` is unchanged.
  - Source: inventory A-T19.

## R. Gateway and Rust follow-ups (no owner decision needed)
- [x] R11 (7b7dedf) GATEWAY-PROXY-1: strict-xfail test and OPEN-BUGS row (a malformed model URL with `HERA_HTTPS_PROXY` set
  gets a "sent" row, then `ValueError` escapes `Gateway._post`).
  - Read: RUST-SESSION-HANDOVER.md "R7-A integration review (2026-12-03)", first bullet; `gateway.py`
    `remote_proxy_for` (lines ~88-104) and its call in `_post` (~1144); `tests/test_native_client.py:571` for the
    native side, which is already safe.
  - Files: new `tests/test_gateway_proxy_url.py`, `docs/dev-notes/OPEN-BUGS.md`.
  - Accept: `pytest tests/test_gateway_proxy_url.py` shows one strict xfail, reason `"OPEN BUG GATEWAY-PROXY-1:
    ..."`: with `HERA_GATEWAY=python`, `HERA_HTTPS_PROXY=http://127.0.0.1:9`, `Destination('bad',
    'https://[::1/v1', ...)` and a public-labelled segment, `gw.send(...)` raises nothing, returns `sent=False`,
    writes exactly one row consistent with the result, and `translog.verify` passes. Before adding a row, compare
    with the refuted GATEWAY-3 in OPEN-BUGS.md.
  - Source: inventory GW-PROXY-URL; inventory 1 A-D notes.
- [x] R12 (f52bd97) GATEWAY-PROXY-1 fix. after: R11
  - Read: as R11.
  - Files: `src/hera/privacy/gateway.py`, `tests/test_gateway_proxy_url.py` (remove the marker only),
    `docs/dev-notes/OPEN-BUGS.md` (row to "Fixed").
  - Do: the handover's first option: catch the `ValueError` in `_post` as `transport error: ValueError` with
    `may_have_arrived=False`. If that cannot keep the row consistent with the result, mark `[?]` and ask whether to
    refuse such URLs in `add_destination` instead (Q10).
  - Accept: `pytest tests/test_gateway_proxy_url.py tests/test_gateway.py tests/test_gateway_tool.py
    tests/test_gateway_worker.py tests/test_open_gateway.py tests/test_native_client.py tests/test_gateway_native.py
    tests/test_translog.py` plus the isolation set.
  - Source: inventory GW-PROXY-URL step 2.
- [x] R13 (25794bd) NATIVE-1 (R4 finding a): strict-xfail test. On Python 3.9.5+ `urlsplit` strips tab, CR and LF, so the
  native transport sends to the cleaned path where urllib raises `InvalidURL`.
  - Read: RUST-SESSION-HANDOVER.md "Unresolved review findings", R4 (a); `native.py` module docstring "Not
    reproducible exactly".
  - Files: new `tests/test_native_bugs.py`, `docs/dev-notes/OPEN-BUGS.md`.
  - Accept: `pytest tests/test_native_bugs.py` shows the strict xfail `"OPEN BUG NATIVE-1: ..."` (same row and
    result expected from both transports). Use `tests/fixtures/fake_gateway_child.py` if it can show the
    difference; if the real binary is needed, mark `[?]` with "needs HW6 first".
  - Source: inventory R4-A-URL-WHITESPACE.
- [x] R14 (d622638) NATIVE-1 fix: native refuses exactly like python. after: R13
  - Files: `src/hera/privacy/native.py`, `tests/test_native_bugs.py` (remove the marker), OPEN-BUGS.md.
  - Accept: `pytest tests/test_native_bugs.py tests/test_native_client.py tests/test_gateway_native.py`, under
    `HERA_GATEWAY=rust` and `HERA_GATEWAY=python`, plus the isolation set.
  - Source: inventory R4-A-URL-WHITESPACE.
- [x] R15 (77b9f89) NATIVE-2 (R4 finding b): strict-xfail test. `_Child.write` and the client lock have no timeout.
  - Read: RUST-SESSION-HANDOVER.md R4 (b).
  - Files: `tests/test_native_bugs.py` (new test), a new fixture file or a new mode in a new fixture (do not change
    the existing fake child's behaviour), OPEN-BUGS.md.
  - Accept: strict xfail `"OPEN BUG NATIVE-2: ..."`: with a fake child that stops reading stdin, a send returns a
    transport error within the destination deadline instead of blocking (bounded by a thread join).
  - Source: inventory R4-B-WRITE-TIMEOUT.
- [x] R16 (6bbf172) NATIVE-2 fix: bounded write and lock acquisition. after: R15
  - Files: `src/hera/privacy/native.py`, `tests/test_native_bugs.py` (remove the marker), OPEN-BUGS.md.
  - Accept: `pytest tests/test_native_bugs.py tests/test_native_client.py` plus the isolation set.
  - Source: inventory R4-B-WRITE-TIMEOUT.
- [x] R17 (d04b110) NATIVE-3 (R4 finding c): strict-xfail test. `_REFUSED` caches a transient hello failure for the life of
  the process.
  - Read: RUST-SESSION-HANDOVER.md R4 (c); R7-A note (e) ("rust means rust").
  - Files: `tests/test_native_bugs.py` (new test), new fixture, OPEN-BUGS.md.
  - Accept: strict xfail `"OPEN BUG NATIVE-3: ..."`: a fake child that fails hello once and then succeeds; a later
    send in the same process uses the native transport.
  - Source: inventory R4-C-REFUSED-CACHE.
- [x] R18 (bf0565f) NATIVE-3 fix. after: R17
  - Files: `src/hera/privacy/native.py`, `tests/test_native_bugs.py` (remove the marker), OPEN-BUGS.md.
  - Do: a permanently refused binary (hash or version mismatch) stays refused, and `HERA_GATEWAY=rust` never falls
    back to python. If telling transient from permanent needs a rule the docs do not give, mark `[?]`.
  - Accept: `pytest tests/test_native_bugs.py tests/test_native_client.py` plus the isolation set.
  - Source: inventory R4-C-REFUSED-CACHE.
- [?] R19 (6c50dce: doc comment written and checked by hand; its cargo fmt/clippy/test/doc Accept waits for HW6) Fix the hera-ipc `Resolve` doc comment: a model destination answers `invalid_request` at `check`.
  after: HW6
  - Read: RUST-SESSION-HANDOVER.md "Questions from the builders", R3 first bullet.
  - Files: `rust/crates/hera-ipc/src/message.rs` (doc comment of `Resolve`, line ~241, only).
  - Accept: `cd rust && cargo fmt --check && cargo clippy --workspace --all-targets --locked -- -D warnings &&
    cargo test --workspace --locked && cargo doc --no-deps -p hera-ipc`. Codex's sandbox has no network: run
    `cargo fetch` in `rust/` before starting the loop.
  - Source: inventory R-RESOLVE-DOC.

## D. Second bug-hunt pass (after C, or whenever C is blocked)
For each area below, look for new bugs.
- Record each real one as a strict-xfail test (`OPEN BUG <AREA>-<n>`) plus a row in OPEN-BUGS.md, then fix it in a
  later item.
- Use the same refute-first rule as the original hunt. List refutations under "Refuted" in OPEN-BUGS.md.
- Files: new `tests/test_open_<area>.py` (or new tests in the existing one) and `docs/dev-notes/OPEN-BUGS.md` only.
- Accept: `pytest tests/test_open_<area>.py` shows each new test as a strict xfail; the item is `[x]` with a commit.
- Source: old queue section D; LANES.md rule 2 (hunt then fix).
- [x] D1 (19256f7, Alex: SCANNERS-7, fixed in ff62b9b) scanners
- [x] D2 (6bb09b0, Alex: PROVIDERS-7, fixed in 2f0171e) providers. Do not record the truncated Content-Length case (R7) here; it waits for Q15.
- [x] D3 (5f604f7, Alex: TOOLPACKS-6, fixed in 8c395d6) toolpacks
- [x] D4 (b70a6dd, Alex: ARTIFACTS-6, fixed in 3d7681e) artifacts
- [x] D5 (efbbcc8, Alex: CLI-7, fixed in 50dd816 and a68b850) cli
- [x] D6 (33c93f0, Alex: DACP-1, fixed in 41e673c) the new `src/hera/dacp/` code (records, tensorfile, rounds, aggregate, checkpoints, labels)
- [x] D7 (1b2f92b, Alex: UI-1, fixed in ac9173f) the new `src/hera/ui/` code and `hera bench`

## P. CLI fallback (DR-CLI-PROVIDERS.md section 13)
P1 is merged (08cee72, review fix 6230dff). P2, P3 and P4 need Linux with bwrap, so they are in the HW section as
HW-P2, HW-P3, HW-P4a and HW-P4 (`HW=wsl`). The items below run anywhere but come after HW-P3.

AGENTS.md rule 3, D-CLI exception: only `privacy/vendorcli.py`, called from `Gateway.send`, may start a vendor model
CLI. Tests use the fake CLI fixture only. **No real vendor CLI is run, installed or signed in to by the loop,
ever**; real use waits for P4's logged relay (OD-3) and is the owner's P8 (H13). HERA never opens the vendor's
credential (OD-4).
- [?] P5 (blocked: needs HW-P2/HW-P3, Linux with bwrap; see Q7) CliProvider, vendor profiles as data, strict reply parser, classifier, `_error_for` hook, cooldown,
  `LocalUnavailable`, registry build. after: HW-P3
  - Read: DR-CLI-PROVIDERS.md sections 5.1-5.3, 8.4, 12 ("Provider" and "Static isolation" rows), 13 row P5.
  - Files: new `src/hera/providers/cli.py`, `src/hera/providers/base.py`, `src/hera/providers/registry.py`,
    `src/hera/agent/loop.py`, new `tests/test_cli_provider.py`, new `tests/test_cli_isolation.py`.
  - Accept: `pytest tests/test_cli_provider.py tests/test_cli_isolation.py tests/test_providers*.py
    tests/test_ledger*.py tests/test_sandbox.py` plus the isolation set. Claude enabled; Codex and Kimi disabled
    with `unverified` lists and `checked="2026-12-02"`.
  - Source: inventory C-P5 / P5.
- [?] P6 (blocked: needs HW-P2/HW-P3, Linux with bwrap; see Q7) FALLBACK role, start-of-task local probe, route line, `hera cli` commands, doctor, `providers check` skip,
  wizard option. after: P5
  - Read: DR-CLI-PROVIDERS.md sections 4.1-4.3, 11, 12 ("Routing" row), 13 row P6.
  - Files: `src/hera/agent/orchestrator.py`, `src/hera/cli.py` (one parser-registration line plus its dict entry,
    nothing else), new `src/hera/vendor_cmd.py`, `src/hera/doctor.py`, `src/hera/providers/check.py`,
    `src/hera/setup_wizard.py`, new `tests/test_cli_fallback_routing.py`, new `tests/test_cli_commands.py`.
  - Accept: `pytest tests/test_cli_fallback_routing.py tests/test_cli_commands.py tests/test_doctor*.py
    tests/test_setup_wizard.py tests/test_continue.py tests/test_sandbox.py` plus the isolation set, with no
    failures. `git diff` of `src/hera/cli.py` is the one registration line and its dict entry.
  - Source: inventory C-P6 / P6.
- [?] P7 (blocked: needs HW-P2/HW-P3, Linux with bwrap; see Q7) Subscription cap set (`[budget.subscription]`, shadow price, `shadow` labels). after: P5
  - Read: DR-CLI-PROVIDERS.md sections 8.1-8.3, 13 row P7; OWNER-DECISIONS-2026-12-02.md D-CLI-2 OD-5 ($10 per task,
    $30 per day, 90 calls per hour, 300 per day).
  - Files: `src/hera/config.py`, `src/hera/ledger.py`, the report views (`src/hera/report.py`, a separate hunk), new
    `tests/test_cli_budget.py`.
  - Accept: `pytest tests/test_cli_budget.py tests/test_ledger*.py tests/test_cli_config.py tests/test_budget_guards.py`
    plus the isolation set. Shadow spend is excluded from real-money totals; no existing budget check is loosened.
  - Source: inventory C-P7 / P7.
- [?] P9 (blocked: needs HW-P2/HW-P3, Linux with bwrap; see Q7) Mid-task hop to FALLBACK and first-call `LocalUnavailable`, off by default (`[fallback]
  on_local_failure = false`). after: P6
  - Read: DR-CLI-PROVIDERS.md section 13 row P9; OWNER-DECISIONS D-CLI-3 OD-6.
  - Files: `src/hera/agent/policy.py`, `src/hera/agent/orchestrator.py`, `tests/test_cli_fallback_routing.py` (new
    tests only).
  - Accept: `pytest tests/test_cli_fallback_routing.py tests/test_policy_ladder.py tests/test_continue.py` plus the
    isolation set, with no failures. Never under `local_only`, never for private repositories; the default changes
    nothing.
  - Source: inventory C-P9 / P9.

## E. Follow-ups found by the 2026-12-08 reviews
- [x] E1 (SANDBOX-5, work/workspace-sandbox) SANDBOX-5: strict-xfail test, OPEN-BUGS row, then the fix. A child run through `sandbox.run` on macOS reads
  unified-log files under `/private/var/db/diagnostics` (the HW1 review read the first 4 KB of 825 `.tracev3` files,
  exit 0, as an admin-group user). Those logs can hold other apps' private data. The fix denies file-read of
  `/private/var/db/diagnostics` and `/private/var/db/uuidtext` in `_sbpl_profile`. Check that nothing legitimate a
  child needs reads them.
  - Files: `src/hera/sandbox.py`, `tests/test_open_sandbox.py`, OPEN-BUGS.md. [HW=mac]
- [x] E2 (NATIVE-5, work/providers-oracle) NATIVE-2 follow-up: one deadline for the lock wait and the exchange. `Client._request` gives
  `lock.acquire` and `_once` each the full `deadline + REPLY_GRACE_S`, so a send can take about 2x its budget. Compute
  one monotonic end time and pass the remaining time to each phase. Test first, with a bound tighter than 2x. Also
  correct the NATIVE-2 Fixed row ("can no longer be held past its deadline").
  - Files: `src/hera/privacy/native.py`, a new test in `tests/test_native_bugs.py`, OPEN-BUGS.md.
- [x] E3 (TOOLPACKS-7, work/workspace-sandbox) TOOLPACKS-3 follow-up: on macOS `readable_path_problem` still accepts `/.nofollow/...`, `/.resolve/...` and
  `/.vol/...`, which can name the home directory and HERA_HOME. Refuse those prefixes. Test first. Add the macOS
  data-volume and special-prefix refusals to docs/TOOLS.md section 8.
  - Files: `src/hera/toolpacks/runtime.py`, `tests/test_open_toolpacks.py`, `docs/TOOLS.md`, OPEN-BUGS.md.
- [x] E4 (TEACHER-1 fixed, work/test-fixes) TEACHER-1 fix: `tests/test_teacher_review_recording.py` counts `implement:transport_error:estimated` rows
  as model calls. Leave such estimate rows out of the count (do not drop the row or the documented resend), then
  remove the TEACHER-1 marker. Tie the xfail to the line-61 count only.
  - Files: `tests/test_teacher_review_recording.py`, `tests/test_open_teacher_review.py`, OPEN-BUGS.md.
- [?] E5 R18 trade-off (owner): under `HERA_GATEWAY=auto`, a binary that hangs in hello every time now costs up to
  `HELLO_TIMEOUT_S` (5 s) on every Gateway build, because only hello answers that identify the binary are cached as
  refused. Accept this, or cache a hang for a limited time?

## HW. Real hardware (see CODEX-LIVE-DEVICE-LOOP.md; record results in LIVE-DEVICE-LEDGER.md)
Codex `--full-auto` can break nested `sandbox-exec` and loopback servers on the Mac (CODEX-LOOP.md, Q8). If it does,
record "needs a run outside Codex" under Questions and mark `[?]`; never edit a test or the sandbox to get past it.
- [?] HW1 (2d63cf6: code fix and tests/test_sandbox_mach.py done; the strict-xfail marker stays until the owner runs L1 with HERA_TEST_REAL_KEYCHAIN=1; recipe step 6, docs/SANDBOX.md, is still to do) [HW=mac] SANDBOX-1 fix (keychain via securityd under sandbox-exec, high) and the real-keychain check (L1).
  - Read: CODEX-FIX-RECIPES.md "## SANDBOX-1"; CODEX-LIVE-DEVICE-LOOP.md L1; `tests/test_open_sandbox.py:30`.
  - Files: `src/hera/sandbox.py`, `tests/test_open_sandbox.py` (remove the marker), OPEN-BUGS.md,
    `docs/dev-notes/LIVE-DEVICE-LEDGER.md`.
  - Accept: `HERA_TEST_REAL_KEYCHAIN=1 pytest tests/test_open_sandbox.py tests/test_sandbox.py` on the M1, with the
    SANDBOX-1 test passing and its marker removed. LIVE-DEVICE-LEDGER L1 = PASS with date and commit.
  - Source: old queue HW1; inventory HW1. Blocks HW3, HW-P2b, P10 and gate 2.
- [x] HW2 (8dddec0 SANDBOX-4, a0cf998 TOOLPACKS-3, 3d878e3 L2 PASS; SANDBOX-3 already fixed and passes as a normal user) [HW=mac] SANDBOX-4 and TOOLPACKS-3 fixes, and SANDBOX-3 as a normal user (L2).
  - Read: CODEX-FIX-RECIPES.md "## SANDBOX-4"; OPEN-BUGS.md rows SANDBOX-4 and TOOLPACKS-3.
  - Files: `src/hera/workspace.py`, `src/hera/toolpacks/runtime.py`, `tests/test_open_sandbox.py`,
    `tests/test_open_toolpacks.py` (remove markers), OPEN-BUGS.md, LIVE-DEVICE-LEDGER.md. One commit per bug.
  - Accept: on APFS, `pytest tests/test_open_sandbox.py tests/test_open_toolpacks.py tests/test_workspace*.py
    tests/test_toolpack*.py` with both former xfails passing; `test_private_tmp_removed_even_if_child_locks_it`
    passes as a normal user. L2 recorded.
  - Source: old queue HW2; inventory HW2.
- [x] HW5 (bac0b30, 2026-12-08; see Log) [HW=mac] Full suite on the Mac at the branch tip, default and under `HERA_GATEWAY=python`.
  - Read: MERGE-PLAYBOOK-GRYXZ.md section 6; RUST-SESSION-HANDOVER.md "Remaining" item 4.
  - Files: `docs/dev-notes/WORK-QUEUE.md` (Log only), `docs/dev-notes/RUST-SESSION-HANDOVER.md` (test baseline).
  - Accept: `env -u HTTPS_PROXY -u https_proxy -u HTTP_PROXY -u http_proxy pytest` and the same with
    `HERA_GATEWAY=python`, as a normal user. Both summary lines go under "Log". Counts match; every failure is a
    known one, named.
  - Source: inventory I9 and R4-FULLSUITE-PY.
- [ ] HW6 [HW=mac] Rust workspace build and the native-parity suite on the Mac.
  - Read: RUST-SESSION-HANDOVER.md "Remaining" item 6; `.github/workflows/ci.yml` jobs `rust` and `native-parity`.
  - Files: `docs/dev-notes/LIVE-DEVICE-LEDGER.md`, `docs/dev-notes/RUST-SESSION-HANDOVER.md` (results only).
  - Accept: `cd rust && cargo fmt --check && cargo clippy --workspace --all-targets --locked -- -D warnings &&
    cargo test --workspace --locked && cargo deny check --disable-fetch`; then build as ci.yml does (`cargo build
    --locked -p hera-gateway -p hera-gpu -p hera-nvml-stub` and `cargo build --locked -p hera-gateway --features
    test-seams --target-dir target/seams`) and run ci.yml's two `native-parity` pytest lines with `HERA_REQUIRE_NATIVE=1`
    and the three `HERA_*_BIN` paths, under `HERA_GATEWAY=rust` and `python`, with no skip. Codex's sandbox has no
    network, so before the loop run `cargo install cargo-deny --locked --version 0.22.2` (the version ci.yml
    installs) and, in `rust/`, `cargo fetch && cargo deny fetch`. The fresh `setup-mac.sh` run is human step H9.
  - Source: inventory HW-RUST-MAC / R-MAC. Half of D-DEFAULT.
- [ ] HW3 [HW=mac] T14b: the two Seatbelt lines for Metal (`gpu='metal'`). after: HW1
  - Read: DACP-TASKS.md "## T14b"; CODEX-LIVE-DEVICE-LOOP.md L6.
  - Files: `src/hera/sandbox.py`, `tests/test_dacp_sandbox_gpu.py` (new tests only), LIVE-DEVICE-LEDGER.md,
    DACP-LEDGER.md.
  - Accept: `HERA_LIVE_GPU=1 pytest tests/test_dacp_sandbox_gpu.py tests/test_sandbox.py`: `GPU_MODES` admits
    `metal` with exactly the two rules; L6 records Metal failing without them and working with them. The
    DACP-LEDGER T14 row says T14b done.
  - Source: old queue HW3; inventory HW3.
- [ ] HW-P2b [HW=mac] P2's `sandbox.py` part: `_default_deny` gains `HERA_HOME/cli`. after: HW1, HW-P2
  - Read: DR-CLI-PROVIDERS.md sections 6.2 and 7.2; LANES.md (sandbox.py order).
  - Files: `src/hera/sandbox.py` (the deny-list entry in `_default_deny` only), `tests/test_cli_jail.py` (new test).
  - Accept: `pytest tests/test_cli_jail.py tests/test_sandbox.py tests/test_open_sandbox.py` on the Mac, plus CI
    Ubuntu green. New test: a `sandbox.run` candidate cannot read `HERA_HOME/cli`. Its own small PR.
  - Source: inventory P2b.
- [ ] HW4m [HW=mac] Mac half of HW4: Metal in `sandbox-exec`, the T33 live check, `hera bench --json`.
  after: HW3, C16, C18, C19, C21
  - Read: DACP-TASKS.md T33 "Live-device check"; CODEX-LIVE-DEVICE-LOOP.md L6.
  - Files: `docs/dev-notes/LIVE-DEVICE-LEDGER.md`, `docs/dev-notes/DACP-TASKS.md` ("## Live results").
  - Accept: `HERA_TEST_REAL_GPU=1 pytest tests/test_dacp_mlx_backend.py` passes; `hera dacp preflight` runs through
    the sandbox (steps_per_ks and peak_mem_mb recorded); `hera bench --json` output in the ledger; the `pip freeze`
    versions raised as a pin question (Q18).
  - Source: old queue HW4; inventory HW4.
- [ ] HW9 [HW=wsl] L3: bwrap under WSL2. First of the `HW=wsl` items: HW7, HW-P2 and HW4w need it.
  - Read: CODEX-LIVE-DEVICE-LOOP.md L3.
  - Files: LIVE-DEVICE-LEDGER.md.
  - Accept: L3 holds PASS or FAIL-* with date and commit. If L3 is WAITING-OWNER, mark this item `[?]` (header).
  - Source: inventory HW-LAN.
- [ ] HW7 [HW=wsl] Full suite as a normal user with working bwrap, default and under `HERA_GATEWAY=python`.
  after: HW9
  - Read: MERGE-PLAYBOOK-GRYXZ.md section 6 (no run so far had bwrap or a non-root user).
  - Files: WORK-QUEUE.md (Log only), RUST-SESSION-HANDOVER.md (test baseline).
  - Accept: `pytest` and `HERA_GATEWAY=python pytest`, proxy variables unset: 0 failures expected apart from the
    known flake (A4); identical counts. Both summary lines under "Log".
  - Source: inventory I9 and R4-FULLSUITE-PY.
- [ ] HW8 [HW=wsl] Native-parity suite on the Linux member machine (the other half of D-DEFAULT).
  - Read: as HW6; OWNER-DECISIONS D-DEFAULT.
  - Files: LIVE-DEVICE-LEDGER.md (results only).
  - Accept: the same commands as HW6 pass under `rust` and `python` with `HERA_REQUIRE_NATIVE=1`. Which machine
    counts is Q7.
  - Source: inventory R-LINUX-MEMBER.
- [ ] HW-P2 [HW=wsl] CLI P2 without the `sandbox.py` line: bwrap jail and runner with no network. after: HW9
  - Read: AGENTS.md rule 3 (D-CLI exception); DR-CLI-PROVIDERS.md sections 6.2, 7.2, 7.3, 12 ("Jail" and "Store"
    rows), 13 row P2, 15 row P2.
  - Files: new `src/hera/privacy/vendorcli.py`, new `tests/test_cli_jail.py`, new `tests/fixtures/fake_cli*`. Not
    `src/hera/sandbox.py` (that is HW-P2b).
  - Accept: `pytest -rs tests/test_cli_jail.py tests/test_authority_isolation.py tests/test_sandbox.py` plus the
    isolation set, with the jail tests run, not skipped: planted `CLAUDE.md`, HOME and the HERA db unreadable; no
    `/bin/sh`, `python*` or `curl` in view; a direct TCP connect fails; `RLIMIT_CORE == 0`; argv has `--unshare-all`
    and no `--share-net`; sentinel key variables absent; stray store files removed; a planted `settings.json`
    refuses the run; mechanism `none` refused. No existing test file edited. If the isolation tests reject
    `vendorcli.py`, mark `[?]` (never edit them).
  - Source: inventory C-P2 / P2a.
- [ ] HW-P3 [HW=wsl] CLI P3: gateway branch for CLI destinations. after: HW-P2
  - Read: DR-CLI-PROVIDERS.md sections 6.1, 6.4-6.6, 8.3, 12 ("Gateway" row), 13 row P3.
  - Files: `src/hera/privacy/gateway.py`, new `tests/test_gateway_cli.py`.
  - Accept: `pytest tests/test_gateway_cli.py tests/test_gateway.py tests/test_gateway_tool.py
    tests/test_gateway_worker.py tests/test_gateway_native.py tests/test_sandbox.py` plus the isolation set:
    `payload_hash` equals the sha256 the fake CLI read; personal content without a grant, sensitive content, a
    scanner hit and hidden-check bytes each give one blocked row and zero spawns; a grant for `default` does not
    cover `cli:x`; `send_tool` refuses; urllib is never reached; a non-sentinel URL is refused; exactly one
    handoff row per call. Refused under `HERA_GATEWAY=rust` (OD-9).
  - Source: inventory C-P3 / P3.
- [ ] HW-P4a [HW=wsl] CLI P4 spike: listening-socket handoff under bwrap; nested bwrap (a) or a static helper (b).
  after: HW-P3
  - Read: DR-CLI-PROVIDERS.md section 6.3 and section 15 row P4.
  - Files: `docs/dev-notes/DR-CLI-PROVIDERS.md` (a dated note in 6.3), scratch code outside `src/`.
  - Accept: the note records evidence for each P4 unverified item (loopback comes up in the new netns; a listening
    socket passed out accepts under bwrap; nested bwrap works where user namespaces are limited) and shows, from
    inside the jail, no `/bin/sh`, `python*` or `curl`, and a failing direct TCP connect. If only one option meets
    6.3's acceptance, the note names it. If both do, mark `[?]` and ask which (Q22).
  - Source: inventory P4-SPIKE.
- [ ] HW-P4 [HW=wsl] CLI P4: the logged CONNECT relay with the exact host allow-list. after: HW-P4a
  - Read: AGENTS.md rule 3 (D-CLI exception); DR-CLI-PROVIDERS.md sections 6.3, 12 ("Relay" row), 13 row P4.
  - Files: `src/hera/privacy/gateway.py`, `src/hera/privacy/vendorcli.py`, new `tests/test_gateway_cli_relay.py`;
    `rust/crates/hera-gateway/**` only if option (b) was chosen.
  - Accept: `pytest tests/test_gateway_cli_relay.py tests/test_gateway_cli.py tests/test_sandbox.py` plus the
    isolation set: non-allowed CONNECT gives 403 and a blocked tunnel row and the run continues; allowed CONNECT
    gives open and close rows with bytes; non-global address and SNI mismatch refused; split ClientHello handled;
    a second fd or a non-socket fd refused; the upload cap kills the run; a CLI that ignores the proxy has no
    route; `translog.verify` passes with concurrent model and CLI sends; refused under `rust` (OD-9).
  - Source: inventory C-P4 / P4.
- [ ] HW4w [HW=wsl] WSL2 half of HW4: CUDA in bwrap (L7), the T34 live check, `hera bench --json`.
  after: HW9, C17, C18, C19, C21
  - Read: DACP-TASKS.md T34 "Live-device check"; CODEX-LIVE-DEVICE-LOOP.md L7.
  - Files: LIVE-DEVICE-LEDGER.md, DACP-TASKS.md ("## Live results").
  - Accept: the torch opt-in GPU tests pass; `hera dacp preflight` runs through bwrap with `wsl-cuda`; L7 = PASS;
    `hera bench --json` output in the ledger; `pip freeze` versions raised as a pin question (Q18).
  - Source: old queue HW4; inventory HW4. Needs the GPU machine (Q7).

## W. Waiting on the owner or a human step (the loop skips `[?]`)
- [?] P10 [HW=mac] macOS Seatbelt jail for the CLI, loopback relay with a per-run token. Waits for H13 (P8) and HW1.
  Source: DR-CLI-PROVIDERS section 13 row P10; OD-7.
- [?] R10 HERA_HTTPS_PROXY support in the Rust gateway child. Waits for HW-P4 and a protocol amendment for the proxy
  setting (Q10). Source: DR-RUST-2 "### R10"; D-PROXY.
- [?] P11 Rust port of the CLI relay into `hera-gateway`. Waits for H13 (P8) and R10. Source: DR-CLI-PROVIDERS P11.
- [?] P12 Enable Kimi; P13 enable Codex CLI. Wait for H13 (P8), the owner and a terms check (OD-8). Source:
  DR-CLI-PROVIDERS P12, P13.
- [?] R20 NATIVE-4 (R4 finding d): seam guessing in `_choose` and `_most_permissive` when tools share a host and
  port. Needs a protocol or seam decision (Q13). Source: RUST-SESSION-HANDOVER R4 (d).
- [?] C-DEFAULT Flip the `HERA_GATEWAY` default to `rust`, update COMPATIBILITY.md. Waits for HW6, HW8 and the
  owner (Q17 item 4); the required-job change is H5. Source: OWNER-DECISIONS D-DEFAULT.
- [?] R9 Rust trainer backend on a real GPU. Deferred until Q21 is answered. Source: DR-RUST-2 "### R9".

## Human steps (the loop skips these)
Not loop items; Alex or Connor does them by hand. Step 0 order is in HANDOVER-ALEX-2026-12-03.md.
- H1 Merge PR 20 (`converge/20261203`, head 7489181) to `main` with a merge commit. Required test jobs are green;
  `windows-experimental` is continue-on-error. Source: MERGE-PLAYBOOK-GRYXZ.md step 7; inventory I1.
- H2 Push `claude/happy-maxwell-l62nng`, open its PR to `main`, review the lane-I hunks (ci.yml jobs `rust`,
  `native-parity`, `no-go`; setup scripts; pyproject package data; `.gitignore`; COMPATIBILITY.md), wait for green
  CI, merge with a merge commit. Source: inventory I3 / MERGE-CLAUDE.
- H3 Close PR 19 as superseded. The comment names the 8 carried commits (23c28ed, 670f402, 3a24706, 223a424,
  a7240b9, d7fd50b, b5fe0d6, 4e78913) and the dropped C01-C06 commits and C04 harness, with MERGE-PLAYBOOK 1.1's
  reasons. Source: inventory I2.
- H4 Start the loop branch from the merged `main` (AGENT-LOOP.md). Source: AGENT-LOOP.md.
- H5 Branch protection on `main`: require the four `test (ubuntu-latest|macos-latest, 3.11|3.13)` checks and
  `no-go`; `rust` and `native-parity` become required at the D-DEFAULT flip. Source: inventory I5.
- H6 Delete dead branches (list in the handover), timed per Q2. Source: inventory I4 / BRANCH-CLEANUP.
- H7 Update the two pointer lines in AGENTS.md (line 4 and rule 9) to AGENT-LOOP.md and `loop/<date>`. The owner
  approves any AGENTS.md edit; the other hard-rule text stays byte-identical. Source: inventory AGENTS-POINTER.
- H8 Record the 2026-12-03 reassignment (all lanes to Alex, Alex merges, Connor owner and designer) in
  OWNER-DECISIONS. Source: inventory HANDOVER-DOCS.
- H9 Fresh `scripts/setup-mac.sh` on the Mac and `scripts/setup-linux.sh` on a Linux box (they install packages and
  write `~/.hera`): binaries land in `src/hera/_native/`, `hera doctor` says `transport: rust`, `git status` shows
  `_native` ignored. Source: inventory R8-SETUP-LINUX, HW-RUST-MAC.
- H10 Real public-CA trust: one real provider send under `HERA_GATEWAY=rust` and under `python` on each machine;
  rows say the transport. Needs live credentials. Source: inventory R-CA-TRUST; DR-RUST-2 section 11.
- H11 Gate 1 (D-OPERATIONAL): a real end-to-end `hera run` on a second toy task with the local model, summary
  approved by a person; record date, commit, task, outcome. Source: OWNER-DECISIONS D-OPERATIONAL.
- H12 Gate 2 (D-OPERATIONAL): one DACP job on real hardware (HW4m or HW4w) with SANDBOX-1 fixed (HW1), using the
  T35 runbook (C29), after T37 (C21: a negating delta poisons the shared genesis label); `report` prints PASS for
  M2-M10 or the failing rows. Source: D-OPERATIONAL; DACP-TASKS T35.
- H13 P8: live acceptance of the Claude Code fallback on Linux with the owner's own sign-in, after P4, P6 and P7.
  `hera cli check fallback` passes with only allow-listed hosts and no tool event; settle section 15's P8 items;
  set `exercised`; full suite. HERA never reads the credential. Source: DR-CLI-PROVIDERS P8; OD-4, OD-8.
- H14 Two-machine checks L4a-d, L5, L8a/b (pairing, a job across the LAN, throughput, sleep), formerly HW10. They
  need owner actions between steps on both machines (pairing, the Windows firewall rule, putting the PC to sleep),
  so one loop on one machine cannot do them. Run them by hand, one L-check at a time, after L2 (HW2) and L3 (HW9)
  PASS. LIVE-DEVICE-LEDGER gets PASS or FAIL-* with date and commit, plus the measured T1, the MiB/s figure and the
  sleep timings. Source: CODEX-LIVE-DEVICE-LOOP.md L4, L5, L8; inventory HW-LAN.

## Questions (for the owner)
- Q1 Merge authority: confirm Alex now merges every PR to `main` (LANES.md rule 4 named gryxz). Source: LANES.md.
- Q2 Branch deletion timing: right after the merges (old LANES.md) or after the first full run on both owners'
  machines (MERGE-PLAYBOOK step 7)? Source: inventory I4.
- Q3 PROMO-1 scope: should an open dispute also block a `human:` rollback and a human override of a disputed HOLD?
  B2 blocks rule-based actions only. Source: MERGE-PLAYBOOK 1.6 item 3; CODEX-PROGRESS Questions.
- Q4 Connor's override points: T31 monitor as a sibling process; rollback of a `stopped` job resumes it; T37 does not
  repair aliased jobs made before the fix. Source: DACP-ARCHITECT-ANSWERS section 19.
- Q5 DACP-F1 fix approach (privacy path, rule 1): salt tree manifests and specs as for control headers (W4.G), or a
  decision record for a structured-scan exemption? Source: OPEN-BUGS DACP-F1.
- Q6 DACP-F2 (no gc on the worker store) and DACP-F3 (`max_lease_total_ms` equals the default `max_wall_s`): what is
  the intended design? Source: OPEN-BUGS DACP-F2, DACP-F3.
- Q7 Which Linux machine runs the `HW=wsl` items (HW-P2 to HW-P4, HW4w, HW7, HW8, L3), and when? Does its kernel allow
  unprivileged user namespaces? Source: HANDOVER-CONNOR "Later: hardware"; DR-CLI-PROVIDERS section 15.
- Q8 Codex sandbox mode: is `--sandbox danger-full-access` approved for this trusted local repo, or are the nested
  `sandbox-exec` and loopback tests recorded as "needs a run outside Codex"? Source: CODEX-LOOP.md.
- Q9 Who runs gate 1 and P8 (H11, H13): Connor or Alex? P8 needs one person's own subscription login on a Linux box
  with bwrap. Source: old LANES.md lane O; OD-8.
- Q10 Who is the architect for the Rust protocol questions now? R1A: should an `exchange` naming an earlier `open`
  with nothing held fail with `invalid_request` at `check` (most urgent)? R1A: confirm aa472f3's strict
  `peer_cert_sha256` on `response` and `opened`. R10: the protocol amendment for the proxy setting. GATEWAY-PROXY-1:
  refuse in `add_destination` if R12's first option fails. Source: RUST-SESSION-HANDOVER "Questions from the
  builders"; DR-RUST-2 R10.
- Q11 R2: add `Http1Error::Overflow` and a failure code for chunk sizes below -2^63, or keep the documented reason
  difference? Source: RUST-SESSION-HANDOVER R2.
- Q12 R3 known differences: `ConnectionAbortedError` mapped to stage codes; scoped IPv6 literals refused for every
  kind; the 64 KiB head and 16 MiB frame limits; TLS close without close_notify as EOF. Accept? Source:
  RUST-SESSION-HANDOVER R3.
- Q13 R4: accept that rare `(code, stage)` pairs map to the class Python would raise at any stage; and which
  protocol or seam fix for finding (d)? Source: RUST-SESSION-HANDOVER R4.
- Q14 R6 API sign-off: `python_exception` returning `Option`, `fsum` taking `IntoIterator`, `Example::new` range
  checks, `select` taking `&[usize]`, `#[cfg(test)]` helpers with `dead_code` allowed. Source:
  RUST-SESSION-HANDOVER R6.
- Q15 R7: the tool and worker paths accept a truncated Content-Length body (100 announced, 3 sent) as a successful
  delivery under both transports. Record it as an OPEN BUG? Source: RUST-SESSION-HANDOVER R7.
- Q16 R8: should `setup-windows.ps1` build a native `.exe`? Accept `RUSTUP_AUTO_INSTALL=0` only working on rustup
  1.28+? Confirm deleting old `_native` binaries on each setup run. Should `setup-mac.sh` stop building `hera-gpu`?
  Source: RUST-SESSION-HANDOVER R8.
- Q17 Rust "still open" decisions: (3) signing and notarising macOS binaries and where releases are hosted; (4) drop
  the "CI passes without a Rust toolchain" rule at the flip; (6) the unused `Usage` import and 5 unreferenced
  constants; (7) `dispatch.py` using the shared `_canonical`; (10) clippy panic and indexing exemptions in tests;
  (11) PyYAML in the dev extra; and when to start the C1 `cli.py` split deferred by D-C1. Source:
  RUST-SESSION-HANDOVER "Still open".
- Q18 T33 and T34: approve the mlx, mlx-lm, torch, transformers and safetensors pins after the first passing live
  check. Source: DACP-TASKS T33, T34 step 1.
- Q19 Build DR-CLI-PROVIDERS P15 (`key_ref` through a `SecretSource` Protocol)? It is optional. Source:
  DR-CLI-PROVIDERS section 13 row P15.
- Q20 The decision-models section 8 owner decisions are still pending; nothing is built on them until made. Source:
  HANDOVER-ALEX.md "Also on main"; HANDOVER-CONNOR queue item 1.
- Q21 R9: which real NVIDIA machine, and cudarc or candle? Source: DR-RUST-2 section 10 item 5.
- Q22 If the P4 spike shows both nested bwrap (a) and the static helper (b) meet section 6.3, which is built?
  Source: DR-CLI-PROVIDERS section 6.3.

<details>
<summary>Done before 2026-12-03 (do not redo)</summary>

- A1 (51fdd44) `test_continue.py` escalation tests. A2 (cf6001a, 2a2d22c) rechecked the handover failures.
- B1 (4614011, dd6b843, 562f8a6) DATASET-1. B2 (fe81527) PROMO-1. B3 (14b9baf) `python -m hera.cli` starts (NEW-8).
- F1 (1c5494c) T21 layout validation. F2 (13eadfc) T23 periodic held-out evaluation. F3 (a2f3868) certificate
  cross-check.
- C01 T21 (54395d0), C02 T15 (e0fad4d), C03 T20 (49e9dd0), C04 T22 (f90362c), C05 T23 (31049a4), C06 T24 (aabed15),
  C07 T25 (848765a), C08 T26 (4b5ebbe), C09 T27 (dae2950), C10 T28 (086ed29), C11 UX-T05 (f99720f), C12 T30
  (135d66f), C14 T32 (a847fdb), C15 T36 (247b61f).
- Rust R1A, R2, R3, R4, R6, R7, R8, the R1 audit (aa472f3) and R7-A (45fe4d3, 50cd3e1); see RUST-SESSION-HANDOVER.md.
- CLI P1 (6230dff, merged as 08cee72). Converge merged into the claude branch as b26cdec.
- Not to be revived: PR 19's C01-C06 commits, the C04 harness, the loop's v16 migration, the `-I` trainer flag,
  the `audit/C` revert of C1's dict dispatch (D-DISPATCH).
</details>

## Log

- Full Linux suite at `9aa7266` reported 5,520 passed, 43 skipped, 1 xfailed and 3 failed. The failures involved an OpenSSL trust-store enumeration assumption, an unreaped but exited grandchild, and the expected refusal when this container blocks Bubblewrap. The corrected checks and dispatcher hooks then passed together (94 tests).
- Full Linux suite at `b26cdec` (2026-12-03, root container, no bwrap, proxy variables set): 6 failed, 6035 passed, 59 skipped in 1356 s. Three `test_dacp_cli.py` run tests fail with `SandboxUnavailable` (no bwrap); two `test_doctor.py` tests fail on the ambient-proxy WARN (A3); `test_teacher_review_recording.py::test_a_failing_recorder_changes_nothing_about_the_task` is the known flake (A4).

- 2026-12-08 consolidation (branch `consolidate/20261208`). Alex's `alex/dacp-t35-preparation` was built against the
  2 Dec queue. Items marked "(…, Alex)" above were done there; each was checked against the older item text, not
  this file's Accept lines, so the first loop pass re-runs each one's Accept commands. Also done on that branch:
  - A3 (old numbering; dc34598): the DACP CLI adapter-export fixture uses a fixed job ID and seed (180 Linux repeats).
  - T35 preparation (05a22a5, 32c2a96): read-only qualification report and offline calibration-manifest check. C29's
    script and the live calibration remain open.
  - [?] F3 follow-up: the malformed-PEM cross-check sees extra certificate-store entries on the cloud OpenSSL. It
    needs a strict certificate-loading ticket, or it waits for device verification.
- HW5, 2026-12-08, M1 Pro, macOS, Python 3.12, normal user, proxy variables unset, branch tip `bac0b30`, four pytest
  shards and a venv installed from that checkout:
  - default gateway: 6121 passed, 186 skipped, 5 xfailed, 0 failed.
  - `HERA_GATEWAY=python`: 6120 passed, 186 skipped, 5 xfailed, 1 failed. The failure was
    `tests/test_never_leaving_labels.py::test_verdict_output_is_byte_identical_with_and_without_minting`
    (`minted == plain` differs at index 8). It passed 10 of 10 runs alone under both gateways, so it is load
    dependent. The verdict output appears to carry something timing-dependent; this is to be investigated as a
    flake, not counted as a gateway difference.
- Batch 4, 2026-12-09: the second workflow bug hunt confirmed 15 bugs, each with a reproduction. Each one is in
  OPEN-BUGS.md with a strict-xfail test, and the fix is in the same lane unless marked otherwise. Fixed: DACP-5, -6,
  -7, -10, -11; WORKSPACE-1, -2; DHCA-4; TASKLOG-1; PROVIDERS-8; ORACLE-6; GC-4; LABELS-5 (a test timing flake).
  Waiting on the owner: DACP-9 (eval report salt; the lane recommends option b, re-evaluate under the next clean
  salt, which needs no format change), GC-5 (a large object that starts like a manifest stops gc), and GC-2 (list
  record outputs among the gc roots in ARTIFACTS.md). Full suite at `dd853d0` on macOS: 6288 passed, 186 skipped,
  6 xfailed, 0 failed.
