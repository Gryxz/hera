# Handover to Codex — Dec 2 2026 (from the Claude/Fable session)

This is the entry point for the owner's local Codex CLI. It replaces the "Phase A / Phase B" plan in
[FULL-HANDOVER.md](FULL-HANDOVER.md) section 4 with where things actually stand. All rules in FULL-HANDOVER.md
section 2 still apply.

## 1. Branches (all in the bundle `hera-2026-12-02.bundle`)

| Branch | What it holds | State |
|---|---|---|
| `integration` | **Start here.** `ux` + `dacp-m1` + `codex-fixes` merged. | Full-suite result: see section 6 |
| `codex-fixes` | 56 bug fixes (one commit each), `CODEX-FIX-RECIPES.md`, `CODEX-LIVE-DEVICE-LOOP.md`, `LIVE-DEVICE-LEDGER.md` | clean at 519113c |
| `dacp-m1` | DACP design + tickets T01–T19, T09a, T29, T14a; two architect reviews; owner approvals | clean |
| `ux` | `hera watch`, `hera report --html`, `hera bench` (UX-T01–T04, RS-T01) on top of `dacp-m1` | clean |
| `dacp-design` | Fable's first design commit only (superseded by `dacp-m1`) | — |
| `main` | the zip snapshot 60e82f1 as imported | — |

Merge `integration` into the real `main` after the owner reviews it; the other branches are history.

## 2. Owner decisions already made (2026-12-02)

- DR1–DR8 (DACP), DR-UX1, DR-UX2, DR-RUST: approved as recommended. Text in `DACP-MILESTONE-1.md` and
  `HERA-UX-RUST-DECISIONS.md`. BLOCKED-ON lines no longer block, except hardware waits below.
- DATASET-1 and PROMO-1: approved with the handover's defaults (see OPEN-BUGS.md). **Recipes not yet applied.**
- Architect rulings made after approval are in `DACP-LEDGER.md` ("Architect answers" and "review 2"): credential-like
  words never in record field names; T14 split into T14a (done) and T14b (Mac); train jobs always list three output
  slots; base models are installed per machine with `hera dacp model import` and never sent through the gateway;
  `canary_tol_e6 = 50,000` in the example job.

## 3. Codex work queue, in this order

One item per loop iteration, as in [CODEX-LOOP.md](CODEX-LOOP.md). Tests first, never weaken a check, one commit each.

1. **First:** the two `test_continue.py` failures (section 6). **Bugs (cloud-safe):** DATASET-1, PROMO-1 — recipes in `CODEX-FIX-RECIPES.md`.
2. **DACP tickets** (`DACP-TASKS.md`), all CI-provable with the `fake` backend:
   T21 → T15 → T20 → T22 → T23 → T24 → T25 → T26 → T27 → T28 → T30 → T31 → T32 → T36,
   then T33/T34 **code only** (live checks wait for hardware). Notes already in the ledger:
   - T21: the implementer planned to require `created_ms` in `params` (ticket doesn't derive it) — confirm in the
     ledger before coding.
   - T29 open questions (spot-draw default off; mixed worker as four entries) — leave as is unless a later ticket
     needs otherwise.
3. **UX-T05** (DACP page in the HTML report) after T28.
4. **Unslop pass**: later, not now.

## 4. Hardware queue (owner + Codex on the real machines)

Follow `CODEX-LIVE-DEVICE-LOOP.md` (checks L1–L8) and record results in `LIVE-DEVICE-LEDGER.md`.
Mac first, because the next blocked items need it:

1. **SANDBOX-1** on the Mac (`HERA_TEST_REAL_KEYCHAIN=1`); then SANDBOX-3 (non-root), SANDBOX-4 (APFS), TOOLPACKS-3.
2. **T14b** (two Seatbelt lines for Metal) — only after SANDBOX-1 is fixed and verified.
3. Metal visible in `sandbox-exec` (tiny MLX matmul); CUDA visible in bwrap on WSL2 (`/dev/dxg`, `/usr/lib/wsl`).
4. `hera bench --json` on both machines; paste the numbers into the "Deciding about Rust" table in
   `HERA-UX-RUST-DECISIONS.md`. In the cloud container the privacy scanner ran at ~0.2 MB/s — the first Rust candidate.
5. T33/T34 live checks, then T35 (calibration: honest Mac-vs-CUDA divergence) — this sets the DR5/DR7 tolerances.

## 5. Things to know

- In containers that set `HTTPS_PROXY`, two `tests/test_doctor.py` tests fail; unset the proxy variables when running.
- `tests/test_agent_loop.py` can fail when run right after `tests/test_open_providers.py` in one process (also on the
  original code); it passes alone.
- `python -m hera.cli ...` dies with `NameError` (the `__main__` guard sits mid-file); use the installed `hera`
  command. Listed as a new bug in the recipes appendix.
- Leftover questions the bug-fix pass recorded (defaults chosen, owner may revisit): ARTIFACTS-3 64 MiB manifest cap,
  DHCA-2 caps (512 MiB/object, 2 GiB/result), DHCA-3 33-min orphan window (dispatcher only; `hera worker list` still
  shows orphaned leases as running), GATEWAY-4 https proxy refused, ORACLE-5 8 MiB `twin_unsearched`.
- Pinned hashes (T07 aggregate bytes, T29 determinism) were computed on Linux; macOS CI must confirm them.

## 6. Verification at handover

See the "Full suite on `integration`" line appended below by the session that built this branch.

**Full suite on `integration` (cloud container, Linux, Python 3.13, root, proxy vars unset), 2026-12-02:**
5489 passed, 43 skipped, 2 xfailed, 5 failed (17 min). Then:
- 2 fixed in the handover commit: `tests/test_validation.py` (ORACLE-1 fix fd75c45 passed `base_links=` to adapters
  that don't take it; now passed only when present).
- **2 open — first Codex item:** `tests/test_continue.py::test_a_provider_error_stop_continues_from_the_next_rung`
  and `::test_a_crash_right_after_the_continued_event_resumes`. Caused by the AGENTTOOLS-5 fix (f0871ba), which
  deliberately changed the ladder to escalate to the strong provider after a provider error with no alt provider;
  these two tests still expect the old stop-with-PROVIDER_ERROR behaviour. Decide which behaviour AGENT.md specifies,
  then update either the tests or the fix (ask the owner if AGENT.md is silent — it touches paid escalation, rule
  "paid model runs only with the owner's permission").
- 1 environmental: `tests/test_open_sandbox.py::test_private_tmp_removed_even_if_child_locks_it` fails as root on the
  original code too (SANDBOX-3, needs a non-root run).

## 7. Getting this into the real repo (run on the owner's Mac, in the hera checkout)

The bundle's `main` is a fresh import of the zip (snapshot 60e82f1), not GitHub history. Replay the work onto the
real commit:

```
git fetch ~/Downloads/hera-2026-12-02.bundle 'refs/heads/*:refs/remotes/bundle/*'
git checkout -b integration 60e82f1
git rebase --rebase-merges --onto 60e82f1 bundle/main bundle/integration   # replays every commit
git checkout -B integration                                                 # name the result
git diff bundle/integration --stat                                          # must print nothing
git push -u origin integration                                              # then open a PR to main
```

If the rebase stops on a conflict (only if the zip differed from 60e82f1), abort it (`git rebase --abort`) and use the
single-commit fallback: `git checkout -b integration 60e82f1 && git checkout bundle/integration -- . && git commit`.
