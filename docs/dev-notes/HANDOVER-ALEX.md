# Handover to Alex (Dec 2 2026)

> **Superseded on 2026-12-03.** The current handover is [HANDOVER-ALEX-2026-12-03.md](HANDOVER-ALEX-2026-12-03.md).

You are taking over the HERA work the owner is not doing. Everything below is on `main` in `Gryxz/hera`.

## Read in this order
1. [FULL-HANDOVER.md](FULL-HANDOVER.md), sections 1–2 and 6–7: what HERA is, the **non-negotiable rules**, how to
   run the tests, and known traps. Ignore its section 4 plan; it is superseded.
2. [CODEX-HANDOVER.md](CODEX-HANDOVER.md): the real current state and work queue (sections 2–5 especially).
3. `/AGENTS.md`: the rules for any coding agent (Codex, Claude Code) you point at the repo.
4. As needed: [OPEN-BUGS.md](OPEN-BUGS.md), [CODEX-FIX-RECIPES.md](CODEX-FIX-RECIPES.md),
   [DACP-MILESTONE-1.md](DACP-MILESTONE-1.md), [DACP-TASKS.md](DACP-TASKS.md), [DACP-LEDGER.md](DACP-LEDGER.md),
   [HERA-UX-RUST-DECISIONS.md](HERA-UX-RUST-DECISIONS.md), [CODEX-LIVE-DEVICE-LOOP.md](CODEX-LIVE-DEVICE-LOOP.md).

## What landed on Dec 2
These were built in a Claude/Fable cloud session and replayed onto the real history, commit by commit. The
replayed tree is identical to the session's own tree.
- **57 bug fixes** from OPEN-BUGS.md, one commit each, listed under "Fixed".
- **DACP milestone-1 design.** The owner approved decisions DR1–DR8, DR-UX1, DR-UX2 and DR-RUST as recommended.
- **DACP tickets T01–T19, T09a, T14a and T29.** T29 is the end-to-end simulation, the CI-provable milestone. The
  code is in `src/hera/dacp/`.
- **UX:** `hera watch`, `hera report --html` and `hera bench`.

## Test status
The integration result for the Mac is under "Mac suite" at the bottom of this file. Known failures:
- Two in `tests/test_continue.py`. The AGENTTOOLS-5 fix changed the recovery ladder so that it escalates to the
  strong provider after a provider error. Decide what `docs/AGENT.md` specifies, then fix the tests or the code. Ask
  the owner first, because this touches paid escalation.
- `test_open_sandbox.py::test_private_tmp_removed_even_if_child_locks_it` fails when run as root (SANDBOX-3). It
  passes as a normal user.

## Run it as a long pass (this is the expected way to work)
```bash
git fetch origin && git switch -c loop/$(date +%Y%m%d) origin/main
python3.12 -m venv .venv && .venv/bin/pip install -e '.[dev]'
tmux new -s hera 'scripts/agent-loop.sh codex'      # or: scripts/agent-loop.sh claude
```
- The loop does one [WORK-QUEUE.md](WORK-QUEUE.md) item per iteration, following [AGENT-LOOP.md](AGENT-LOOP.md).
- It commits each item, pushes your branch every 3 commits, and runs the full suite every 5 items.
- It stops when the queue is done, blocked, or stalled (3 iterations in a row without a commit).
- Check on it now and then:
  - `git log --oneline origin/main..` shows what it has committed;
  - the `[?]` items in WORK-QUEUE.md are questions for the owner.
- When a batch looks good, open a PR to `main`. Set `HW=mac` (or `wsl`, or `both`) when running on real hardware.

## Your queue, in order (WORK-QUEUE.md is the live version; one item per commit; tests first; never weaken a check)
1. The two `test_continue.py` failures above.
2. DATASET-1 and PROMO-1. The owner has already decided these; the recipes are in CODEX-FIX-RECIPES.md.
3. The DACP tickets, all provable in CI with the fake backend:
   T21 → T15 → T20 → T22 → T23 → T24 → T25 → T26 → T27 → T28 → T30 → T31 → T32 → T36.
   T33 and T34 come after that, code only.
   - Before coding T21, confirm its open `created_ms` question in DACP-LEDGER.md.
4. UX-T05, the DACP page in the HTML report, once T28 is done.
5. A second bug hunt over scanners, providers, toolpacks, artifacts, cli and the new `dacp/` and `ui/` code.
6. Hardware items, which need a Mac, a WSL2 machine with CUDA, or both. See CODEX-HANDOVER.md section 4:
   - SANDBOX-1 (the keychain, high severity), SANDBOX-3, SANDBOX-4 and TOOLPACKS-3;
   - then T14b (Metal in Seatbelt), then T33, T34 and T35.

## How to work
- Use a branch per batch and open a PR to `main`. CI must be green on macOS and Ubuntu.
- Use `scripts/agent-loop.sh` (above). The older single-phase prompt [CODEX-LOOP.md](CODEX-LOOP.md) is superseded by AGENT-LOOP.md.
- Record progress in the ledger files: OPEN-BUGS.md "Fixed", DACP-LEDGER.md, and LIVE-DEVICE-LEDGER.md for hardware
  checks.
- Never commit keys, personal emails, `hera.toml`, policy files or real repository content. The repo is public.

## Also on main
- `docs/research/decision-models/` holds the decision-model research ("System One"). It is research only, and the
  owner's decisions in section 8 of its synthesis are still pending. Don't build on it until those are made.

## Mac suite
Run on 2026-12-02 on an M1 Pro, macOS, Python 3.12, as a normal user, with the proxy variables unset. The branch was
`integration-1202`, before the merge into `main`.

**Result: 5409 passed, 122 skipped, 5 xfailed, 3 failed (30 min).**
- The two `tests/test_continue.py` failures are open; they are WORK-QUEUE item A1.
- `tests/test_dacp_sandbox_gpu.py::test_ld_library_path_is_set_only_with_wsl_cuda` failed on macOS only, because the
  test's `Popen` spy also caught the `ps` call made by the process-count limit. The test is fixed in the handover
  commit, and the file now passes on the Mac.
