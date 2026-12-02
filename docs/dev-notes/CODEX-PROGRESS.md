# Codex progress

Phase: B (integration handover queue, with DATASET-1 and PROMO-1 recorded under Questions)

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

## Skipped / refuted

- DATASET-1 | SKIPPED-UNCLEAR | The approved recipe's old-class-unrecognized branch would replace an unknown repo_policy.class (which existing export tests treat as unlabelled) with a current public class. Its SELECT and UPDATE are separate autocommit statements and can overwrite a concurrent stricter class with a weaker one. Existing xfail reproduction remains unchanged.
- PROMO-1 | SKIPPED-UNCLEAR | The approved recipe leaves `_rate` counting disputed verdicts in the rates recorded by `rollback_result`. It also leaves human promotion overrides for a disputed HOLD and human rollbacks during an open dispute, though the approved behavior says to block both actions. Existing xfail reproduction remains unchanged.

## Owner decisions

- 2026-12-02, AGENTTOOLS-5: automatically escalate to the configured strong provider when no alternate is configured, subject to the existing checks.
- 2026-12-02, DATASET-1: record the repository class at run time and use the stricter of the recorded and current classes for dataset export.
- 2026-12-02, PROMO-1: exclude open disputes from the rollback rate and block promotion and rollback while a dispute is open.
- T23: use the accepted worker lease and worker receipt to attribute identical deltas, retaining the immutable output-origin check.

## Questions

- DACP checkpoint provenance | How should zero SGD momentum be represented when it is byte-identical to genesis state? After two commits its accumulated label ancestry includes worker outputs, and the original round-three preflight rejects that lineage. T27 was verified on legitimate Nesterov rounds with distinct worker deltas.

- T33 | Which preflight result contract should carry the A/B layouts? The strict report constructor rejects extra fields and the ticket does not define an alternate path.
- T34 | The CUDA/CPU backend inherits the T33 preflight layout requirement. Confirm the layout transport for both backend paths before implementing.

- T31 | What approved dependency path can connect the worker monitor to the capability sampler and DACP eligibility policy while preserving the worker import allowlist? T31 requires both dependencies, which the existing allowlist excludes.
- DATASET-1 | Can the recipe preserve unknown existing classes as blocked and perform the stricter-only repo_policy update atomically? Concurrent writers can both read public, then a sensitive update can commit before a personal update that lowers it. The current recipe does not define these cases, so implementation is skipped until clarified.
- PROMO-1 | Should the implementation change the recipe to filter disputed verdicts from reported rates and block human promotion overrides and human rollbacks while a dispute is open? The recipe's rollback guard only blocks rule-triggered rollback, and its rate fields still treat disputes as failures.

## Log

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
