# Codex progress

Phase: B (integration handover queue, with DATASET-1 and PROMO-1 recorded under Questions)

## Done

| ID | Change | Tests |
|---|---|---|
| AGENTTOOLS-5 follow-up | Preserved automatic escalation and exercised a real provider-error stop and crash recovery with scripted providers. | 96 passed across continuation, orchestrator, agenttools and network-isolation tests. 62 passed across ladder and authority-isolation tests. |
| T15 | Worker-owned train configuration, execution, output slots and control files. | 270 passed across T15, worker, runtime, isolation, mirror, dispatch and inference tests; 393 passed, 1 skipped, 2 xfailed and one protocol-pin failure in the earlier consumer batch, resolved and verified in the 270-test run; 12 decide-wiring tests passed. |
| T20 | Local sandboxed evaluation and recomputation with bounded output collection. | 59 passed across local runner, DACP boundaries, network and authority isolation. |

## Skipped / refuted

- DATASET-1 | SKIPPED-UNCLEAR | The approved recipe's old-class-unrecognized branch would replace an unknown repo_policy.class (which existing export tests treat as unlabelled) with a current public class. Its SELECT and UPDATE are separate autocommit statements and can overwrite a concurrent stricter class with a weaker one. Existing xfail reproduction remains unchanged.
- PROMO-1 | SKIPPED-UNCLEAR | The approved recipe leaves `_rate` counting disputed verdicts in the rates recorded by `rollback_result`. It also leaves human promotion overrides for a disputed HOLD and human rollbacks during an open dispute, though the approved behavior says to block both actions. Existing xfail reproduction remains unchanged.
- T21 | SKIPPED-UNCLEAR | The record codec caps `JobManifest.created_ms` at `2**40`, which cannot represent the design's required wall-clock milliseconds. A realistic current timestamp fails record construction. Widening the record field is outside the ticket and needs an architect decision.

## Owner decisions

- 2026-12-02, AGENTTOOLS-5: automatically escalate to the configured strong provider when no alternate is configured, subject to the existing checks.
- 2026-12-02, DATASET-1: record the repository class at run time and use the stricter of the recorded and current classes for dataset export.
- 2026-12-02, PROMO-1: exclude open disputes from the rollback rate and block promotion and rollback while a dispute is open.

## Questions

- T33 | Which preflight result contract should carry the A/B layouts? The strict report constructor rejects extra fields and the ticket does not define an alternate path.
- T34 | The CUDA/CPU backend inherits the T33 preflight layout requirement. Confirm the layout transport for both backend paths before implementing.

- T31 | What approved dependency path can connect the worker monitor to the capability sampler and DACP eligibility policy while preserving the worker import allowlist? T31 requires both dependencies, which the existing allowlist excludes.
- T30 | When a hash-corrupted state causes `verify_chain` to return no head, should B stop instead of continuing, and what fields should the undefined `Result2` contain? The existing whole-chain integrity check is preserved.
- DATASET-1 | Can the recipe preserve unknown existing classes as blocked and perform the stricter-only repo_policy update atomically? Concurrent writers can both read public, then a sensitive update can commit before a personal update that lowers it. The current recipe does not define these cases, so implementation is skipped until clarified.
- PROMO-1 | Should the implementation change the recipe to filter disputed verdicts from reported rates and block human promotion overrides and human rollbacks while a dispute is open? The recipe's rollback guard only blocks rule-triggered rollback, and its rate fields still treat disputes as failures.
- T21 | Should `JobManifest.created_ms` get a wider bound than `COUNT` so current Unix milliseconds fit? Design section 4.2 defines a wall-clock timestamp, but the current `2**40` upper bound rejects it. No code or regression test is retained pending the architect decision.

## Log

- 2026-12-02, T33: confirmed the strict preflight constructor succeeds with its existing fields and raises `TypeError` when A/B layouts are supplied. Recorded the contract question without changing the backend, record or tests.
- 2026-12-02, T34: confirmed that step 3 inherits T33's preflight contract. No backend code was added.

- 2026-12-02, recipe verification: full suite on detached `67773b9` (same source and tests as `72f87e4`), macOS, Python 3.12, proxy and live-test opt-in variables unset: 5511 passed, 13 skipped, 5 xfailed, 11 failed in 35:49. The ten hostcheck, models-lock and runtime failures all passed when rerun on that same commit from a checkout path without spaces. `test_dacp_sandbox_gpu.py::test_ld_library_path_is_set_only_with_wsl_cuda` failed independently because its `Popen` mock intercepted the macOS process-count probe, which has no `env` keyword.

- 2026-12-02, T31: wrote five mocked capability and monitor tests first. The initial run showed five failures for the missing T31 functionality. Before production edits, identified the conflicting worker import allowlist and removed the incomplete tests. T31 is SKIPPED-UNCLEAR.
- 2026-12-02, T30: inspected the ticket against the existing verifier and design. The tampered state is caught by the whole-chain hash check before a trusted head can be adopted; skipped the ticket pending the missing no-head and result contract.
- 2026-12-02, T20: six tests failed first because the local runner did not yet exist. Verified fake evaluation and worker-identical recomputation, cleanup, output bounds and isolation after implementation.

- 2026-12-02, AGENTTOOLS-5: reproduced both handover failures before editing the tests. Verified the updated tests on macOS with Python 3.12 and scripted loopback providers.
- 2026-12-02, DATASET-1: reproduced the strict-xfail test (1 xfailed). Stopped before edits after identifying unknown-class downgrade and a concurrent-update race in the approved recipe.
- 2026-12-02, PROMO-1: reproduced the strict-xfail test (1 xfailed). Stopped before edits because the approved recipe does not implement the approved rate-reporting and human-override behavior.
- 2026-12-02, T21: confirmed `created_ms` is an explicit params field before coding. Test-first attempt reproduced the record-bound failure with a realistic millisecond timestamp. Reverted partial tests and implementation pending the record-design decision.
- 2026-12-02, T15: tests failed before implementation; a separate safe-path regression also failed before the train-only environment fix. Preserved the existing WorkerRuntime protocol and updated the concrete signature test for the three added keyword-only arguments. Live-device check remains pending.
- 2026-12-02, integration verification: 95 passed across continuation, worker training, local runner, DACP, network and authority boundaries, and both runtime signature checks. The branch diff leaves the privacy modules, sandbox and budget implementation, public WorkerRuntime protocol and isolation tests unchanged.

BLOCKED: The remaining code queue needs the recipe and DACP decisions in Questions. Device-specific checks remain in the hardware queue.
