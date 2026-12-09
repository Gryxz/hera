# Codex progress

Phase: B (DACP and convergence)

## Done

| ID | Change | Tests |
|---|---|---|
| AGENTTOOLS-5 follow-up | Preserved automatic escalation and exercised a real provider-error stop and crash recovery with scripted providers. | 96 passed across continuation, orchestrator, agenttools and network-isolation tests. 62 passed across ladder and authority-isolation tests. |
| T15 | Worker-owned train configuration, execution, output slots and control files. | 270 passed across T15, worker, runtime, isolation, mirror, dispatch and inference tests; 393 passed, 1 skipped, 2 xfailed and one protocol-pin failure in the earlier consumer batch, resolved and verified in the 270-test run; 12 decide-wiring tests passed. |
| T20 | Local sandboxed evaluation and recomputation with bounded output collection. | 59 passed across local runner, DACP boundaries, network and authority isolation. |
| T21 | Added public-input and worker validation, scanned manifest creation, experiment/job registration, and a pinned genesis checkpoint. Widened only `JobManifest.created_ms` to `2**53-1` after owner approval. | 38 passed in test_dacp_job_create.py and test_dacp_records.py; 303 passed across DACP, network-isolation and authority-isolation tests excluding the known sandbox GPU fixture failure. |
| T22 | Dispatches capped, pinned training to preflighted workers. Persists attempts, excludes base model objects and worker-origin inputs, and releases leases at the round deadline. | 15 targeted passed. DACP, network and authority isolation: 329 passed, 1 skipped and the documented macOS CUDA mock failure reproduced. |
| T23 | Screens, evaluates and gates delivered updates. Records lease-bound contributions without changing artifact ownership. Commits a verified checkpoint and updates the pin atomically. | 16 workflow tests passed. DACP, experiment ledger, reliability, network and authority isolation: 444 passed, 1 skipped and 1 deselected for the known macOS CUDA mock failure. |
| T24 | Added local spot checks, replacement and calibration handling, and a v16 migration for unavailable measurements. | 40 focused tests passed. 563 passed, 1 skipped, 1 deselected across DACP, migrations and isolation. |
| T25 | Restartable job loop; exact lease and candidate recovery; shared run/GC lock; final held-out gate and integer metrics. | 21 focused run and artifact CLI tests passed. Broader DACP, dispatch, experiment and isolation suite: 530 passed, 1 skipped, 1 deselected (known macOS CUDA mock). |
| T26 | Replicates public scanned checkpoint objects to blob-only mirrors after durable round commits, catches up missed checkpoints, and writes per-mirror results to the experiment ledger. Worker-origin aliases fail closed without affecting the round. | 8 mirror integration tests passed; 162 passed across mirror, round, network, authority-isolation and tier-2 checks. |
| T27 | Imports verified mirror chains through local recomputation and evaluation, retains a locally generated and validated Handover, and resumes with the importer's identity and lineage. | 153 passed across nine takeover cases, DACP workflow and boundary tests, and network and authority isolation. |
| T28 | Added the `hera dacp` CLI for the supported coordinator workflow, with safe configuration, explicit local backend selection, and path-free errors. | 12 CLI/getting-started tests passed. |
| T30 | Simulated checkpoint verification, poisoned-tail walkback, and continuation by an independent coordinator. | 81 passed across simulation, checkpoints, DACP boundaries, network and authority isolation. |
| T32 | Builds deterministic training/evaluation datasets and held-out ID artifacts through the local sandbox. | Final relevant runs: 114 passed and 45 passed. |
| T36 | Documents the supported DACP workflow and its current limits; adds the three design findings to OPEN-BUGS. | `tests/test_docs_paths.py`: 3 passed; all 11 source/test paths named in `docs/DACP.md` exist. |
| UX-T05 | Read-only watch panel and per-job HTML report with DACP counts and ledger charts. | 206 passed across UI, DACP workflow and store, network and authority isolation. |

## Owner decisions

- 2026-12-02, AGENTTOOLS-5: automatically escalate to the configured strong provider when no alternate is configured, subject to the existing checks.
- 2026-12-02, DATASET-1: record the repository class at run time and use the stricter of the recorded and current classes for dataset export.
- 2026-12-02, PROMO-1: exclude open disputes from the rollback rate and block promotion and rollback while a dispute is open.
- T23: use the accepted worker lease and worker receipt to attribute identical deltas, retaining the immutable output-origin check.

## Questions

- DACP checkpoint provenance | How should zero SGD momentum be represented when it is byte-identical to genesis state? After two commits its accumulated label ancestry includes worker outputs, and the original round-three preflight rejects that lineage. T27 was verified on legitimate Nesterov rounds with distinct worker deltas. Answered (DACP-ARCHITECT-ANSWERS-2026-12-02.md section 10): both refusals stay; new ticket T37 (no-alias rule) reuses the predecessor's momentum when its tensors are unchanged and gives each job its own genesis object, after a strict-xfail test for OPEN BUG DACP-F4. Not built yet.

- T33 | Which preflight result contract should carry the A/B layouts? The strict report constructor rejects extra fields and the ticket does not define an alternate path. Answered (section 2): `PreflightReport` and `preflight()` stay strict; a separate header-only `TrainerBackend.layout` runs behind `hera dacp preflight --emit-layout`. Built in 9d16951.
- T34 | The CUDA/CPU backend inherits the T33 preflight layout requirement. Confirm the layout transport for both backend paths before implementing. Answered (section 3): one contract covers `mlx`, `torch-cuda` and `torch-cpu`. Built in 3cd21f7.

- T31 | What approved dependency path can connect the worker monitor to the capability sampler and DACP eligibility policy while preserving the worker import allowlist? T31 requires both dependencies, which the existing allowlist excludes. Answered (section 1): a sibling monitor process (`python -m hera.dacp.yieldmon`) reaches the worker only through control files and a heartbeat, so the allowlist is unchanged. Built in 45bb607.
- PROMO-1 | Should an open dispute also block a human rollback or a human override of a disputed HOLD?

- GC-5 | Should gc's oversize-manifest refusal (ARTIFACTS-3: an object over 64 MiB whose first 12 bytes are
  `{"entries":[` stops gc with `GcError`) still apply to objects gc reaches only through an accepted job's output
  record, that is the record's tree and the files in it? Since 62d9544 these are roots for as long as the record, and
  `job_results` is append-only, so one such object stops every later `hera artifact gc` for good. A remote worker can
  send one, and a repository file can bring one in through `hera verify --worker`. Options:
  1. Keep the refusal everywhere and add an owner override that marks one object as not a tree.
  2. Treat such an object below a record's tree as a leaf, without the refusal: no over-limit manifest can be parsed
     anyway. Keep the refusal for pinned, referenced and fresh objects and the trees they reach. A wider variant skips
     the refusal for every object with a `worker:` origin, which also covers `dacp_slots.delta_hash`. The GC-5 test
     follows this option.
  3. Refuse only when the object also ends as a canonical manifest does (`],"format":"hera-tree/1"}`). This stops
     honest data files from matching, but not a crafted object.
  4. In the dispatcher, also cap the tree at `MAX_TREE_MANIFEST_BYTES` when the worker lists it among its outputs.
     This closes the record-tree case for new results only.

  See OPEN-BUGS.md GC-5 and `tests/test_open_gc.py`.
- GC-2 | gc now keeps what an accepted command output record names (62d9544, refined by GC-4): the record's tree, read
  like any other root tree, and its stdout and stderr, kept as byte streams and never read (the module docstring of
  `src/hera/artifacts/gc.py`). The roots in docs/ARTIFACTS.md section 8, the owner-approved W1 spec, do not list this
  yet, and `job_results.output_manifest_hash` holds the record (docs/INFERENCE.md section 5), not a tree manifest as
  its name suggests. Confirm the rule and add it to section 8's roots, or say how a job result's outputs should stay
  rooted instead.

## Log

- Convergence replay on macOS: 1,117 targeted tests passed and 6 skipped before the Claude merge. F1
  passed 47 checks, F2 passed 22, and F3 passed 8. The two Claude merge conflicts were resolved and 64
  CLI, DACP, and isolation checks passed on the combined tree.
- On the Claude source snapshot, the literal workspace command with `hera-ipc/test-seams` failed the
  gateway's release-field refusal test. Dependency-only feature unification makes the IPC parser accept
  test fields while the gateway still builds in release mode. The default workspace suite passed, including
  the release-field refusal test. The workspace suite with `hera-gateway/test-seams`, which also enables
  the IPC feature and runs the gateway's seam tests, passed. The Rust source and tests were identical to
  the Claude branch.
- Convergence carries DATASET-1 from loop B1, including the atomic stricter-only policy write and attempt-classification evidence in `b5fe0d6`. Loop B2 (`223a424`) closes PROMO-1's rate question and blocks rule-based actions during an open dispute.
- 2026-12-02, T30: takeover simulation tests were written and failed before implementation. Verified the honest, corrupted-state and poisoned-tail cases, with B proceeding only from an adopted head. A and B use elapsed round numbers; verified rounds count committed checkpoints.
- 2026-12-02, T24: seven tests failed and the no-draw control passed before implementation. Verified a fresh driver can recover the same original slot tree, and a v15 database migrates with prior results, artifact foreign keys and append-only protections intact. The known macOS CUDA mock was deselected in the broader check.

- 2026-12-02, T33: confirmed the strict preflight constructor succeeds with its existing fields and raises `TypeError` when A/B layouts are supplied. Recorded the contract question without changing the backend, record or tests.
- 2026-12-02, T34: confirmed that step 3 inherits T33's preflight contract. No backend code was added.

- 2026-12-02, recipe verification: full suite on detached `67773b9` (same source and tests as `72f87e4`), macOS, Python 3.12, proxy and live-test opt-in variables unset: 5511 passed, 13 skipped, 5 xfailed, 11 failed in 35:49. The ten hostcheck, models-lock and runtime failures all passed when rerun on that same commit from a checkout path without spaces. `test_dacp_sandbox_gpu.py::test_ld_library_path_is_set_only_with_wsl_cuda` failed independently because its `Popen` mock intercepted the macOS process-count probe, which has no `env` keyword.

- 2026-12-02, T31: wrote five mocked capability and monitor tests first. The initial run showed five failures for the missing T31 functionality. Before production edits, identified the conflicting worker import allowlist and removed the incomplete tests. T31 is SKIPPED-UNCLEAR.
- 2026-12-02, T30: inspected the ticket against the existing verifier and design. The tampered state is caught by the whole-chain hash check before a trusted head can be adopted; skipped the ticket pending the missing no-head and result contract.
- 2026-12-02, T20: six tests failed first because the local runner did not yet exist. Verified fake evaluation and worker-identical recomputation, cleanup, output bounds and isolation after implementation.

- 2026-12-02, AGENTTOOLS-5: reproduced both handover failures before editing the tests. Verified the updated tests on macOS with Python 3.12 and scripted loopback providers.
- 2026-12-02, DATASET-1: reproduced the strict-xfail test (1 xfailed). Stopped before edits after identifying unknown-class downgrade and a concurrent-update race in the approved recipe.
- 2026-12-02, PROMO-1: reproduced the strict-xfail test (1 xfailed). Stopped before edits because the approved recipe does not implement the approved rate-reporting and human-override behavior.
- 2026-12-02, T21: confirmed `created_ms` is an explicit params field before coding. The first test run reproduced the `COUNT` bound failure. The owner approved widening only that field to `2**53-1`; the job-creation and record tests now pass.
- 2026-12-02, T15: tests failed before implementation; a separate safe-path regression also failed before the train-only environment fix. Preserved the existing WorkerRuntime protocol and updated the concrete signature test for the three added keyword-only arguments. Live-device check remains pending.
- 2026-12-02, integration verification: 95 passed across continuation, worker training, local runner, DACP, network and authority boundaries, and both runtime signature checks. The branch diff leaves the privacy modules, sandbox and budget implementation, public WorkerRuntime protocol and isolation tests unchanged.

- 2026-12-02, T22: wrote and ran nine red dispatch scenarios before adding the driver, then verified scan retries,
  missing labels, the shared deadline, input provenance and verified checkpoint admission. The fifth-item full
  suite on detached `7fb6a3b` ran 249 test files in four processes from a checkout path without spaces on
  macOS with Python 3.12: 5574 passed, 13 skipped, 5 xfailed and 1 failed in 12:42. The sole failure was the
  existing `test_dacp_sandbox_gpu.py::test_ld_library_path_is_set_only_with_wsl_cuda` mock, which intercepts
  the macOS process-count subprocess.

- 2026-12-02, T23: before production edits, exercised two T22 fake workers from `test_dacp_round_dispatch`.
  Both slots were DELIVERED, with distinct workers and the same delta hash. Calling `add_contribution` once per
  slot with that delta accepted the first write and raised `LedgerError` for the second due to the origin check
  (one failed reproduction). Removed the temporary test after recording the unresolved contract. The dispatch,
  experiment-record, reliability, network-isolation and authority-isolation test files then had 120 passes.

- T23 follow-up: 14 round-finish scenarios failed before implementation because the round driver had no finish path.
  Implemented lease-bound attribution and the screening, gating and commit steps. The 16 final workflow tests
  pass, including shared local-origin data, mismatched leases and receipts, and retry after failed evaluation.

- T25: red workflow checks established the missing run loop, GC exclusion and scoped scan measurement.
  A separate grace-zero GC plan then showed that restarting workers' original tree and spec would be
  collectable after a crash. Assignment now retains both and terminal rounds release the temporary pins.

- 2026-12-02, T27: eight takeover tests failed at the missing APIs before production edits. A separate red case
  established that a malformed foreign report in a rejected tail also needs strict decoding. The takeover tests
  use two local stores and fake workers, including six replicated source rounds and three importer rounds.

- 2026-12-02, T28: the first eight CLI tests failed at the absent `dacp` parser before production edits. The final
  CLI file has eleven passing command tests for imports, job creation, status, fake-worker run and preflight,
  rollback to a new local lineage, mirror import wiring, and export. The combined CLI, round, mirror, checkpoint,
  record, label and network-isolation run passed 106 tests before the final empty-status regression; the final
  `test_cli_getting_started.py` plus CLI tests passed 12.
- Scheduled full-suite baseline on detached `cf6ca8a` (T27, macOS/Python 3.12, 254 test files in four pytest
  processes from a no-spaces checkout): 5626 passed, 13 skipped, 5 xfailed, 1 existing failure
  (`tests/test_dacp_sandbox_gpu.py::test_ld_library_path_is_set_only_with_wsl_cuda`), 14:17 wall.

- 2026-12-02, T32: six dataset CLI tests failed at the missing command before production edits. A separate red regression caught draft tokenizer input that could skip the existing worker job-manifest requirement. Only the local sandbox runner supplies the explicit dataset-build flag. Final relevant runs passed 114 and 45 tests, with 149 passing in the earlier broader DACP run. The fake trainer used the sandbox seam without a live device check.

- 2026-12-02, T36: added the DACP user guide, documented the current T32 command and JSON result keys, listed actual record and verification layers, and marked backends/hardware and skipped tickets as unverified. Added DACP-F1 to F3 to OPEN-BUGS, each marked no test yet. `tests/test_docs_paths.py` passed; all source and test paths named in `docs/DACP.md` were checked to exist.

- 2026-12-02, UX-T05: three CLI and view tests failed before the panel was implemented. The final run verified
  per-job totals, closed rejection reasons, HTML charts, and that SQLite never reads the spot-key column from
  the watch and report collectors.
- Scheduled full suite for UX-T05 (macOS, Python 3.12, 257 files across four pytest processes in a checkout
  without spaces): 5652 passed, 13 skipped, 5 xfailed, 1 existing failure, 13:58 wall.
  `tests/test_dacp_sandbox_gpu.py::test_ld_library_path_is_set_only_with_wsl_cuda` still fails when the
  `Popen` mock intercepts the macOS `/bin/ps` call, which supplies no `env` argument.

BLOCKED: T31 needs an approved worker dependency path, and T33/T34 need the strict preflight layout contract. Live checks remain pending opt-in.
