# Lanes: who works on which files (from 2026-12-03)

This applies once the convergence branch (`converge/20261203`, PR 20) is merged to `main`. The aim is that no two
streams ever edit the same file at the same time, so there is never another convergence merge.

## The rules

1. **Each file has exactly one lane that may change it.** That lane is in the table below.
2. **Hunt anywhere; fix only in your own lane.** Any lane may read and run anything. A lane that finds a bug in another
   lane's file does two things:
   - It adds a strict-xfail test (`OPEN BUG <AREA>-<n>`) in a new test file of its own.
   - It describes the bug in its PR description.
   The lane that owns the file fixes the bug. The integrator copies the row into `OPEN-BUGS.md`.
3. **Every branch starts from `main`, stays small and goes back to `main` as a PR.**
   - Rebase on `main` at least once a day.
   - A branch should live for days, not weeks.
   - Nobody restarts a loop on `loop/20261202`, `integration`, `integration-1202` or `converge/20261203`.
4. **gryxz merges every PR to `main`, and nobody else does.** CI must be green on Ubuntu and macOS.
5. **Schema changes go one at a time.**
   - A PR that bumps `SCHEMA_VERSION` has `[schema]` in its title.
   - Only one `[schema]` PR may be open at a time.
   - It takes the next number when it merges. `main` is at v16 after the convergence merge.
6. **`src/hera/cli.py` is gryxz's file.** Other lanes may add one parser-registration line plus its dict entry for a
   command whose code lives in their own module (`dacp/cli.py`, `vendor_cmd.py`). They change nothing else in that file.
7. **Ledgers have one writer each.**
   - `WORK-QUEUE.md`, `OPEN-BUGS.md` and `DACP-LEDGER.md` belong to the integrator and Alex's loop, as before.
   - The Claude lane records its progress in `RUST-SESSION-HANDOVER.md` and in the "status" lines of
     `DR-RUST-2.md` and `DR-CLI-PROVIDERS.md`. It never edits the three ledgers above.
   - Connor writes only `CONNOR-FINDINGS-<date>.md` and his strategy files.

## Lanes

| Lane | Who | Branch prefix | Owns (may change) |
|---|---|---|---|
| **I. Integrator and core** | gryxz | `gryxz/<topic>` | `main`; merge order; `.github/workflows/`, `pyproject.toml`, `scripts/`; `src/hera/cli.py` (see rule 6); `src/hera/store/` including `db.py` (rule 5); `privacy/scanners/`, `privacy/control_scan.py`; `toolpacks/`, `artifacts/`, `oracle/`, `workspace.py`, `report.py`; the other providers (`anthropic.py`, `openai_compat.py`, `grok.py`, `dialects.py`, `normalise.py`, `worker.py`); the three ledgers in rule 7 |
| **A. DACP and Mac hardware** | Alex (Codex loop, M1 Pro) | `alex/<batch>` | `src/hera/dacp/**`, `src/hera/worker/`, `src/hera/dhca/`, `src/hera/capability.py`, `src/hera/ui/`, `bench.py`, `dataset.py`, `experiments/`; `src/hera/sandbox.py` (SANDBOX-1 and the other HW fixes); `LIVE-DEVICE-LEDGER.md` |
| **C. Rust gateway and CLI fallback** | this Claude session | `claude/happy-maxwell-l62nng` | `rust/**`; `privacy/gateway.py`, `privacy/native.py`, new `privacy/vendorcli.py`, `privacy/translog.py`; `config.py`, `paths.py`, `ledger.py`; `providers/registry.py`, `providers/base.py`, `providers/check.py`, new `providers/cli.py` and `providers/cli_state.py`; `agent/` (`loop.py`, `orchestrator.py`, `policy.py`); `doctor.py`, `setup_wizard.py`, new `vendor_cmd.py`; `DR-RUST-2.md`, `DR-CLI-PROVIDERS.md` |
| **O. Owner and design** | Connor | `connor/<topic>` | strategy and findings documents only; gate 1 (a real end-to-end `hera run` approved by a person); the P8 live acceptance; the WSL2 and CUDA half of HW4 when the owner says so |

A file not in the table belongs to lane I. If a lane needs a file it doesn't own, it asks in its PR description, and
gryxz moves the file in this table in a PR of its own.

## Two files that change hands, and when

- **`src/hera/sandbox.py`**: lane A has it until the SANDBOX-1 fix (HW1) is merged. Then the deny-list part of
  ticket P2 (lane C) lands as its own small PR on top. After that, the file goes back to lane A.
- **`src/hera/cli.py`** (P6 `hera cli …` commands): lane C adds only the registration line under rule 6. The commands
  themselves live in `vendor_cmd.py`.

## What each lane does next, in order

**Lane I (gryxz)**
1. Merge PR 20 to `main`. Close PR 19 as superseded.
2. Merge lane C's Rust PR: R4, R7, R8 and the R1 audit, from `claude/happy-maxwell-l62nng`.
   - Most of it is in lane C files: `rust/`, `privacy/gateway.py`, `privacy/native.py`, `doctor.py` and new test files.
   - R8 also changes lane I files, so review those hunks: `.github/workflows/ci.yml` (new jobs `rust`,
     `native-parity` and `no-go`), `scripts/setup-*.sh`, `scripts/setup-windows.ps1`, `pyproject.toml` (package data),
     `.gitignore` and `docs/COMPATIBILITY.md`.
   - It merges onto `converge/20261203` with no conflict.
   - Add the R7-A row to `OPEN-BUGS.md` from `RUST-SESSION-HANDOVER.md`, or skip that if lane C has already fixed R7-A.
3. Merge lane C's P1 PR (`config.py`, `paths.py`, `registry.py`, new `cli_state.py`).
4. Bug hunts D1 (scanners), D3 (toolpacks) and D4 (artifacts), and the fixes. D2 and D5 cover the providers and the
   CLI: fix whatever falls in lane I's files, and use rule 2 for files owned by lane C.
5. Delete the dead branches once PR 20 is merged: `integration`, `integration-1202`, `loop/20261202` and
   `converge/20261203`.

**Lane A (Alex)**
1. Now, by hand on the Mac, while PR 20 is merging:
   - Answer whether any local store ran the loop branch's v16.
   - HW1, SANDBOX-1, which is high severity and part of operational gate 2.
   - HW2.
2. Restart the loop from the merged `main` with `HW=mac`:
   - T15 and T20 hardening.
   - T31 (the yield monitor) and T37 (per-job genesis).
   - T33 and T34 (fake-backed).
   - Hunts D6 and D7.
3. HW3, then the Mac half of HW4.
4. When lane C says R7 is ready, run the parity suite on the Mac. D-DEFAULT needs it to pass on both members'
   machines.

**Lane C (Claude)**
1. Done on the branch: R1A, R2, R3, R4, R5, R6, R7 and R8 (see `RUST-SESSION-HANDOVER.md`). Open: R7-A, the
   `transport` field in the transmission row. Owner decision D-PROXY already says the row shows the transport, so
   lane C does it next, in lane C files only.
2. From now on, CI and setup-script changes go to gryxz as separate hunks for review (they are lane I files).
3. CLI fallback P1, then P2 (without the `sandbox.py` line), P3, P4, P5, P7 and P9. P6 adds its one registration
   line under rule 6.
4. R10 (proxy support in Rust) after P4.

**Lane O (Connor)**
- Gate 1. P8 when P4, P6 and P7 are merged. WSL2 and CUDA HW4 when asked. PR reviews in Claude chat.

## Collisions this split heads off

| Collision | How it is avoided |
|---|---|
| Two loops repeating the same DACP tickets (the cause of this merge) | Only lane A touches `dacp/` |
| `gateway.py` edited by both R4/R7 and CLI P3/P4 | Both are in lane C, done one after the other |
| `sandbox.py`: SANDBOX-1 against P2's deny list | Handed over at a set point (above) |
| `cli.py`: dacp, vendor and bench commands | gryxz owns the file; other lanes add one-line registrations only |
| Two v17 migrations | One `[schema]` PR open at a time |
| Bug hunts editing other lanes' files | Rule 2: hunt anywhere, fix in your own lane |
