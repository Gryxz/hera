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

## B. Owner-approved bug recipes (see CODEX-FIX-RECIPES.md)
- [x] B1 (3a24706, d7fd50b, b5fe0d6) DATASET-1: use the stricter of the run-time and current class, and write `repo_policy` at run time.
  Finished runs now have a repository class available when recording trajectories locally.
- [x] B2 (223a424) PROMO-1: leave open disputes out of the rollback rate and hold rule-based promotion and rollback while one is open.
- [x] B3 (a7240b9) `python -m hera.cli` now starts after all command parsers are defined. Verified in a subprocess.

## C. DACP tickets (DACP-TASKS.md; all CI-provable with the `fake` backend)
- [x] C01 (d18d023) T21 Job creation. The owner confirmed that `create_job` requires `params["created_ms"]`.
- [x] C02 (3cc6b8f) T15 Worker: run `train` jobs. Linux fake trainer and worker regressions passed. Live preflight remains a hardware check.
- [x] C03 (682eb19) T20 Local sandboxed runs on the coordinator. Fake recomputation matches the worker byte for byte.
- [x] C04 (af865f7) T22 Round driver, part 1. Fake workers delivered both slots, recovered from busy and lost leases, and refused extra or late outputs.
- [x] C05 (24a8fed) T23 Round driver, part 2. Verified screening, calibration, rollback, momentum reset, and checkpoint ledger records.
- [x] C06 T24 Spot-check recompute. Verified exact matches, local replacement, calibration, and unavailable recomputation.
- [ ] C07 T25 Run loop, restart, lock, metrics
- [ ] C08 T26 Replicate to mirrors
- [ ] C09 T27 Import and takeover
- [ ] C10 T28 `hera dacp` commands
- [ ] C11 UX-T05 DACP page in the HTML report (needs T28)
- [ ] C12 T30 Simulated coordinator takeover
- [ ] C13 T31 Capability additions and the worker's yield monitor
- [ ] C14 T32 Dataset preparation
- [ ] C15 T36 Documentation
- [ ] C16 T33 MLX backend: code and fake-backed tests only; the live checks are HW4.
- [ ] C17 T34 PyTorch CUDA backend: code and fake-backed tests only; the live checks are HW4.

## D. Second bug-hunt pass (after C, or whenever C is blocked)
For each area below, look for new bugs.
- Record each real one as a strict-xfail test (`OPEN BUG <AREA>-<n>`) plus a row in OPEN-BUGS.md, then fix it in a
  later item.
- Use the same refute-first rule as the original hunt.
- [ ] D1 scanners
- [ ] D2 providers
- [ ] D3 toolpacks
- [ ] D4 artifacts
- [ ] D5 cli
- [ ] D6 the new `src/hera/dacp/` code (records, tensorfile, rounds, aggregate, checkpoints, labels)
- [ ] D7 the new `src/hera/ui/` code and `hera bench`

## HW. Real hardware (see CODEX-LIVE-DEVICE-LOOP.md; record results in LIVE-DEVICE-LEDGER.md)
- [ ] HW1 Mac: SANDBOX-1 (keychain, high), with `HERA_TEST_REAL_KEYCHAIN=1`
- [ ] HW2 Mac: SANDBOX-3 (run as a normal user), SANDBOX-4 (APFS) and TOOLPACKS-3
- [ ] HW3 Mac: T14b, the two Seatbelt lines for Metal. Only after HW1 is fixed.
- [ ] HW4 Mac and WSL2: Metal inside `sandbox-exec`, CUDA inside bwrap, `hera bench --json` on both, the T33 and T34
  live checks, then T35 calibration.

## Questions (for the owner)

## Log

- Full Linux suite at `9aa7266` reported 5,520 passed, 43 skipped, 1 xfailed and 3 failed. The failures involved an OpenSSL trust-store enumeration assumption, an unreaped but exited grandchild, and the expected refusal when this container blocks Bubblewrap. The corrected checks and dispatcher hooks then passed together (94 tests).
