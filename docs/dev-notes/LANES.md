# Lanes (superseded on 2026-12-03)

The lane split written on 2026-12-03 (integrator gryxz, DACP Alex, Rust and CLI fallback the Claude session, owner
Connor) was superseded the same day: all remaining work went to Alex, who runs it with one Codex loop. Connor stays
owner and designer. The current handover is [HANDOVER-ALEX-2026-12-03.md](HANDOVER-ALEX-2026-12-03.md) and the
single queue is [WORK-QUEUE.md](WORK-QUEUE.md). The old split is in this file's git history.

The rules that existed only to keep several writers apart (file ownership per lane, one writer per ledger, the
`cli.py` registration-only rule) are dropped. These still apply:

1. **Hunt, then fix.** A bug is first recorded as a strict-xfail test (`OPEN BUG <AREA>-<n>`) plus a row in
   `OPEN-BUGS.md`. The fix comes in a later item and removes the marker in the same commit.
2. **Small branches from `main`.** Every branch starts from `main`, stays small, is rebased on `main` at least once a
   day, and goes back as a PR. Nobody restarts a loop on `loop/20261202`, `integration`, `integration-1202` or
   `converge/20261203`.
3. **CI green before a merge.** CI must be green on Ubuntu and macOS. Alex merges to `main` by hand (owner to
   confirm, WORK-QUEUE Q1); agents never push to `main`.
4. **One schema change at a time.** A PR that bumps `SCHEMA_VERSION` has `[schema]` in its title, only one such PR is
   open at a time, and it takes the next number when it merges. `main` is at v16 after the convergence merge.
5. **`src/hera/sandbox.py` order.** The SANDBOX-1 fix (HW1) lands first. P2's deny-list line (HW-P2b) follows as its
   own small PR.
6. **Connor's documents come in by PR** on `connor/<topic>`. He does not edit `WORK-QUEUE.md`, `OPEN-BUGS.md` or
   `DACP-LEDGER.md`; he proposes queue changes in the PR description.
