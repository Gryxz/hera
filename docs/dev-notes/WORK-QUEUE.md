# Work queue (long-pass loop)

`scripts/agent-loop.sh` works through this list, one unchecked item per iteration and from the top down. It follows
[AGENT-LOOP.md](AGENT-LOOP.md).

Item markers:
- `[ ]` open
- `[x]` done (add the commit hash)
- `[?]` blocked (add the reason, and the question under "Questions" below)
- `[-]` refuted or not needed (add why)

Lines starting with `HW` need real hardware or the owner. The loop skips them unless it is told it is on that machine
(see AGENT-LOOP.md).

## A. Fix what is red
- [x] A1 (23c28ed) `tests/test_continue.py`: two tests fail after the AGENTTOOLS-5 fix, which now escalates to the strong
  provider after a provider error. Read `docs/AGENT.md`.
  - If it specifies escalation, update the tests.
  - If it specifies stopping with PROVIDER_ERROR, change the fix.
  - If it is silent, mark this `[?]` and ask the owner, because it touches paid escalation.
- [x] A2 (670f402) Rechecked the other failures named in the handover. Validation and the GPU spy fix passed on Linux.
  The real Bubblewrap GPU check skipped, and SANDBOX-3 remained an expected failure under a non-root user.

- [x] A3 (dc34598) Stabilize the DACP CLI adapter-export fixture after Actions run 47431489503.
  A Linux repeat failed during job creation with `RecordError`. The fixture now uses the fixed test
  job ID and seed. It still runs the production scanner and checks the exported checkpoint state hash.
  The export test passed 180 consecutive Linux runs with the fixed fixture.

## B. Owner-approved bug recipes (see CODEX-FIX-RECIPES.md)
- [x] B1 (3a24706) DATASET-1: use the stricter of the run-time and current class, and write `repo_policy` at run time.
  Finished runs now have a repository class available when recording trajectories locally.
- [x] B2 (223a424) PROMO-1: leave open disputes out of the rollback rate and hold rule-based promotion and rollback while one is open.
- [x] B3 `python -m hera.cli` now starts after all command parsers are defined. Verified in a subprocess.

## C. DACP tickets (DACP-TASKS.md; all CI-provable with the `fake` backend)
- [x] T15 hardening from loop C02 (d706265). Followed section 3, step 4 of the convergence playbook. 261 focused checks passed.
- [x] T20 validation from loop C03 (f5ca4c1). Retained `--model-dir` for tokenization. 89 focused checks passed.
- [x] F1 (1c5494c) T21 layout validation.
- [x] F2 (13eadfc) T23 disabled periodic held-out evaluation.
- [x] F3 (a2f3868) Restore the malformed certificate cross-check.
- [x] C01 T21 (54395d0) Job creation.
- [x] C02 T15 (e0fad4d) Worker training jobs.
- [x] C03 T20 (49e9dd0) Local sandboxed coordinator runs.
- [x] C04 T22 (f90362c) Round driver, part 1.
- [x] C05 T23 (31049a4) Round driver, part 2.
- [x] C06 T24 (aabed15) Spot-check recomputation.
- [x] C07 T25 (848765a) Restartable run loop and metrics.
- [x] C08 T26 (4b5ebbe) Replicate to mirrors.
- [x] C09 T27 (dae2950) Import and takeover.
- [x] C10 T28 (086ed29) `hera dacp` commands.
- [x] C11 UX-T05 (f99720f) DACP watch and HTML report.
- [x] C12 T30 (135d66f) Simulated coordinator takeover.
- [x] C13 T31 (45bb607) Capability additions and sibling yield monitor. 173 passed, 6 skipped. Live checks are HW4.
- [x] C14 T32 (a847fdb) Dataset preparation.
- [x] C15 T36 (247b61f) Documentation.
- [x] C16 T33 (9d16951) MLX backend and local layout preflight. The live checks are HW4.
- [x] C17 T34 (3cd21f7) PyTorch CUDA and Linux CPU backend. 32 passed, 3 skipped in the CPU environment. CUDA live checks are HW4.

## D. Second bug-hunt pass (after C, or whenever C is blocked)
For each area below, look for new bugs.
- Record each real one as a strict-xfail test (`OPEN BUG <AREA>-<n>`) plus a row in OPEN-BUGS.md, then fix it in a
  later item.
- Use the same refute-first rule as the original hunt.
- [x] D1 (19256f7) scanners. Recorded SCANNERS-7 with a strict expected failure.
- [x] D2 (6bb09b0) providers. Recorded PROVIDERS-7 for fully cached prompts.
- [x] D3 (5f604f7) toolpacks. Recorded TOOLPACKS-6 for command result accounting.
- [x] D4 (b70a6dd) artifacts. Recorded ARTIFACTS-6 for a temporary-file race during planning.
- [x] D5 (efbbcc8) CLI. Recorded CLI-7 for HTML report write errors.
- [x] D6 (33c93f0) DACP records, tensorfile, rounds, aggregate, checkpoints and labels. Recorded DACP-1 for an allocation before size validation.
- [x] D7 (1b2f92b) UI and benchmark. Recorded UI-1 for overview head selection after rollback.

- [x] D8 (ff62b9b) SCANNERS-7. Bounded digit group reads preserve the existing scan windows.

- [x] D9 (2f0171e) PROVIDERS-7. Provider diagnostics count cached prompt tokens.

- [x] D10 (8c395d6) TOOLPACKS-6. Command use records carry the existing truncation indicators.

- [x] D11 (3d7681e) ARTIFACTS-6. GC planning skips vanished temporary files.

- [x] D12 (50dd816) CLI-7. Report write errors use exit 2 and a diagnostic.

- [x] D13 (41e673c) DACP-1. Oversized tensor files are refused before serializing values.

- [x] D14 (ac9173f) UI-1. The DACP overview and detail use the same pinned head.

- [x] T35 preparation. Read-only qualification report and fixture tests. Live calibration remains under HW4.

- [x] T35 calibration manifest check. Offline validation refuses enforced jobs and verifies the ten-round configuration.

- [x] DACP-2 (08d8a88). The offline report rejects duplicate evidence keys, invalid timings and malformed final gate records.
- [x] DACP-3 (860bf9b). Offline calibration bounds the manifest read and rejects altered bytes.
- [x] ORACLE-6 (a13900d). Pytest and Node reject unreadable JUnit results and linked result directories.
  Adapter, caller and isolation tests on Linux recorded 620 passes and four skips.
- [x] RUST-DEPS-1 (b597d03). Update the locked serde_json for RUSTSEC-2026-0649, 0650 and 0659, and replace
  three yanked Serde releases. Cargo deny passed. Default and gateway test builds passed 321 and 339 tests.
- [x] RUST-GATEWAY-1 (8b15557). A production gateway rejects test fields even if Cargo enables the IPC library's
  test feature. Default, IPC-only and gateway test builds passed 321, 322 and 339 tests, respectively.
- [x] CLEANUP-1 (c55a903). Remove unused imports and redundant string formatting. Preserve the capability parser
  export and the hash-checked provider file. The affected Python tests recorded 1,952 passes and 18 skips,
  with three Bubblewrap-dependent tests run separately. All three also failed at 32c2a96 with SandboxUnavailable.
- [x] PORTABLE-1. Allow pytest to collect the Mac setup module without the POSIX pty library.
  The Linux portable run passed 188 tests, including a collection check with pty unavailable.

## HW. Real hardware (see CODEX-LIVE-DEVICE-LOOP.md; record results in LIVE-DEVICE-LEDGER.md)
- [ ] HW1 Mac: SANDBOX-1 (keychain, high), with `HERA_TEST_REAL_KEYCHAIN=1`
- [ ] HW2 Mac: SANDBOX-3 (run as a normal user), SANDBOX-4 (APFS) and TOOLPACKS-3
- [ ] HW3 Mac: T14b, the two Seatbelt lines for Metal. Only after HW1 is fixed.
- [ ] HW4 Mac and WSL2: Metal inside `sandbox-exec`, CUDA inside bwrap, `hera bench --json` on both, the T33 and T34
  live checks, then T35 calibration.

## Questions (for the owner)

- [?] F3 follow-up. The malformed-PEM cross-check sees extra certificate-store entries on the cloud OpenSSL.
  It reproduces on convergence base `7489181` and the review branch. The convergence playbook requires owner
  direction. Should a separate ticket investigate a strict certificate-loading contract, or should this wait for
  supported-device verification?

## Log

- Full Linux suite at `9aa7266` reported 5,520 passed, 43 skipped, 1 xfailed and 3 failed. The failures involved an OpenSSL trust-store enumeration assumption, an unreaped but exited grandchild, and the expected refusal when this container blocks Bubblewrap. The corrected checks and dispatcher hooks then passed together (94 tests).

- The full Linux suite at `6f30621` reported 5,707 passed, 57 skipped and 6 failed. All six failures
  reproduced at `7489181`: three CLI workflows without Bubblewrap, two doctor fixtures with ambient
  proxy variables, and the F3 certificate cross-check. Both doctor tests passed when run without the
  test process's ambient proxy variables.
- At `6475a8b`, the final focused DACP, worker, capability and isolation run passed 565 tests,
  with 10 skips and the three baseline CLI cases deselected. The optional CPU backend suite
  passed 42 tests with four skips.
- The non-hardware implementation and second bug-hunt items are complete. HW1–HW4 remain pending
  because this Linux cloud instance has neither the Mac nor the WSL2 device.
