# Handover to Alex (2026-12-03)

This replaces [HANDOVER-ALEX.md](HANDOVER-ALEX.md) of Dec 2 as the current handover.

## What changed
- All remaining HERA work is yours: the integrator duties gryxz had (merges, CI, branch cleanup), the DACP and Mac
  hardware lane you already had, and the Rust gateway and CLI-fallback lane the Claude session had.
- gryxz and the Claude session have stopped. Their open items are now in [WORK-QUEUE.md](WORK-QUEUE.md), the single
  queue for your Codex loop.
- Connor stays owner and designer, working in Claude chat ([HANDOVER-CONNOR.md](HANDOVER-CONNOR.md)). He answers the
  "Questions" in WORK-QUEUE.md and reviews PRs.
- The lane split in [LANES.md](LANES.md) is superseded; it now only keeps the rules that still apply to one loop.
- Agents never push to `main` (AGENTS.md rule 9). Merging to `main` is your job, by hand.

## Step 0: by hand, in this order
1. **Merge PR 20** (`converge/20261203` to `main`, head 7489181) with a merge commit, not a squash. Its required
   test jobs are green; `windows-experimental` fails but is continue-on-error. `main` (37ce94c) is red on all four
   test jobs until this lands.
   - `claude/happy-maxwell-l62nng` already contains PR 20 (merge b26cdec). You could close PR 20 and merge only that
     branch, but merging PR 20 first keeps the second review small. Do that.
2. **Push `claude/happy-maxwell-l62nng`** (the two handover commits on top of b26cdec are not pushed yet). Open its
   PR to `main`. Against converge it changes 36 files: the 30 of b26cdec (Rust R1A-R8, the R1 audit, R7-A, CLI P1
   and the design docs) plus 6 handover docs from the two handover commits on top.
   - Review the hunks in files gryxz used to own: `.github/workflows/ci.yml` (new jobs `rust`, `native-parity`,
     `no-go`), `scripts/setup-*.sh`, `scripts/setup-windows.ps1`, `pyproject.toml` (package data; still
     `dependencies = []`), `.gitignore`, `docs/COMPATIBILITY.md`.
   - Wait for green `test`, `rust`, `native-parity` and `no-go` jobs on Ubuntu and macOS. Merge with a merge commit.
3. **Close PR 19** (`loop/20261202`) as superseded. Name the 8 commits PR 20 carried over (23c28ed, 670f402,
   3a24706, 223a424, a7240b9, d7fd50b, b5fe0d6, 4e78913) and say that C01-C06 and the C04 harness were dropped, with
   the reasons in MERGE-PLAYBOOK-GRYXZ.md section 1.1.
4. **Branch protection on `main`**: require the four `test (ubuntu-latest|macos-latest, 3.11|3.13)` checks and
   `no-go`. `rust` and `native-parity` become required at the D-DEFAULT flip.
5. **Loop branch.** AGENTS.md rule 9 says "the branch named in CODEX-LOOP.md". CODEX-LOOP.md now has a banner that
   sends this to [AGENT-LOOP.md](AGENT-LOOP.md): a fresh `loop/<date>` branch cut from the merged `main`. The
   `codex-fixes` and `dacp-m1` branches are obsolete. Use `alex/<topic>` for work you do by hand. Changing the two
   pointer lines in AGENTS.md itself is human step H7, for you and Connor to approve.
6. **Delete dead branches** (human step H6; timing is Q2: now, or after the first full run on both machines):
   - remote: `integration`, `integration-1202`, `loop/20261202`, `converge/20261203`, `diag-macos-start`, and the
     20 old feature branches already in `main` (`s2-*` to `s11-*`, `hardening-1`, `handover`,
     `docs-status-refresh`, `transport-error-ledger`, `macos-mlx-fixes`, `research-decision-models`);
   - local (if you have them): `ticket/R1A`..`R8`, `ticket/R7A`, `ticket/P1`, `audit/R1`, `audit/R5`, `audit/C`,
     `fix/SANDBOX-3`, `wip/r2-netcheck`, `wip/r6-tensor`, `design/*`, and the `worktree-wf_*` branches after
     `git worktree prune`;
   - `claude/happy-maxwell-l62nng` once its PR is merged.
   - `audit/C` reverts C1's dict dispatch, which D-DISPATCH rejected. Discard it; its findings are already in
     RUST-SESSION-HANDOVER.md.

## Running the loop with Codex
```bash
git fetch origin && git switch -c loop/$(date +%Y%m%d) origin/main     # after step 0 items 1-2
python3.12 -m venv .venv && .venv/bin/pip install -e '.[dev]'          # first time only
(cd rust && cargo fetch)                                               # if Rust is installed; Codex has no network
cargo install cargo-deny --locked --version 0.22.2 && (cd rust && cargo deny fetch)   # for HW6 and HW8
tmux new -s hera 'HW=mac scripts/agent-loop.sh codex'
```
- The script runs `codex exec --full-auto "<prompt>"` once per item. Each run reads AGENTS.md, follows AGENT-LOOP.md,
  does the first `[ ]` item in WORK-QUEUE.md, commits it, and stops. The script pushes the branch every 3 commits
  and stops on `ALL-DONE`, `BLOCKED` or 3 runs without a commit.
- `HW=mac` lets it also take `[HW=mac]` items. On the Linux machine use `HW=wsl`. The two-machine checks (L4, L5,
  L8) are human step H14, not loop items. Run one loop at a time on a branch, or give each machine its own branch.
- An item whose live checks end `WAITING-OWNER` becomes `[?]` with the owner step under "Questions", never `[x]`.
- Set the Codex model in Codex's own configuration, or with the model option that `codex exec --help` lists. Do not
  edit `scripts/agent-loop.sh` for it.
- On the Mac, `--full-auto` can break nested `sandbox-exec` and loopback-server tests (CODEX-LOOP.md). Those items
  are marked `[?]` "needs a run outside Codex", never "fixed" by editing tests. Whether `--sandbox
  danger-full-access` is allowed is Q8.
- Check now and then: `git log --oneline origin/main..` for its commits, and the `[?]` lines and "Questions" for what
  it needs from you or Connor. When a batch looks good, open a PR to `main` and merge it once CI is green.

## How the queue is ordered
A (red tests) → B (docs) → C (DACP, fake backend) → R (gateway and Rust follow-ups) → D (bug hunts) → P (CLI
fallback, after HW-P3) → HW (`[HW=mac]`, `[HW=wsl]`) → W (`[?]`, waiting) → human steps → questions.
`after: X` on an item means the loop skips it until X is `[x]`. Every open item names its files, the spec to read
first and its acceptance commands.

Order constraints worth knowing:
- HW1 (SANDBOX-1) comes before HW3 (T14b), HW-P2b (P2's `sandbox.py` line) and P10.
- C18 and C19 (T15 and T20 hardening) come before any real-hardware DACP job.
- HW9 (L3, bwrap) is the first `[HW=wsl]` item; HW7, HW-P2 and HW4w wait for it.
- HW-P2, HW-P3 and HW-P4 need Linux with bwrap as a normal user; P5, P6, P7 and P9 wait for HW-P3.
- T37 (C21) lands before either real-hardware DACP job (HW4m, HW4w) and gate 2.
- D-DEFAULT (flip to `rust`) needs HW6 on the Mac and HW8 on Linux.

## What is on the branch
- **Rust** (DR-RUST-2): R1A, R2, R3, R4, R5, R6, R7, R8, the R1 audit and R7-A (`transport` in every transmission
  row) are done. `HERA_GATEWAY` defaults to `auto`. Nothing was ever built or run on macOS or Windows (HW6, H9).
- **CLI fallback** (DR-CLI-PROVIDERS): P0 and P1 are done (P1 reviewed in 6230dff, merged as 08cee72). The chain
  resumes at P2. No real vendor CLI may run before P4's logged relay exists.
- **DACP**: tickets T01-T30 (except T14b, which is HW3), T32, T36 and UX-T05 are done. Open: T15 and T20 hardening, T31, T33, T34 (fake-backed), the new
  T37 (after the DACP-F4 strict xfail), the small T25, T28, T29 and T19 follow-ups, T35's script, and the live
  checks HW3 and HW4.
- **Merges**: b26cdec merged converge (PR 20); 08cee72 merged P1.

Docs map:

| Read | For |
|---|---|
| `/AGENTS.md` | the hard rules; every Codex run reads it |
| [AGENT-LOOP.md](AGENT-LOOP.md), [WORK-QUEUE.md](WORK-QUEUE.md) | how one iteration works; the queue |
| [FULL-HANDOVER.md](FULL-HANDOVER.md) sections 1-2, 6-7 | what HERA is, how to run tests, known traps |
| [OWNER-DECISIONS-2026-12-02.md](OWNER-DECISIONS-2026-12-02.md) | every owner decision so far (D-*) |
| [DACP-TASKS.md](DACP-TASKS.md), [DACP-ARCHITECT-ANSWERS-2026-12-02.md](DACP-ARCHITECT-ANSWERS-2026-12-02.md), [DACP-LEDGER.md](DACP-LEDGER.md) | DACP tickets, the answers that unblock T31/T33/T34/T37, progress |
| [RUST-SESSION-HANDOVER.md](RUST-SESSION-HANDOVER.md), [DR-RUST-2.md](DR-RUST-2.md) | entry point for the Rust lane; the design and tickets |
| [DR-CLI-PROVIDERS.md](DR-CLI-PROVIDERS.md) | CLI fallback design, tests (section 12), tickets (13) |
| [OPEN-BUGS.md](OPEN-BUGS.md), [CODEX-FIX-RECIPES.md](CODEX-FIX-RECIPES.md) | open bugs and their fix recipes |
| [CODEX-LIVE-DEVICE-LOOP.md](CODEX-LIVE-DEVICE-LOOP.md), [LIVE-DEVICE-LEDGER.md](LIVE-DEVICE-LEDGER.md) | hardware checks L1-L8 and their results |
| [MERGE-PLAYBOOK-GRYXZ.md](MERGE-PLAYBOOK-GRYXZ.md) | history only: how converge was built (executed) |

Superseded: HANDOVER-ALEX.md (Dec 2), CODEX-HANDOVER.md section 3, FULL-HANDOVER.md section 4, CODEX-LOOP.md.

## Full-suite result at b26cdec
Run on 2026-12-03 in a Linux container, as root, with no bwrap and with proxy variables set:
**6 failed, 6035 passed, 59 skipped in 1356 s.** None comes from the merges.
- `tests/test_dacp_cli.py` x3 (`test_run_two_rounds_then_status_shows_two_committed`,
  `test_rollback_moves_the_head_and_starts_a_new_lineage`, `test_rollback_needs_a_human`): `error:
  SandboxUnavailable`, because the container has no bwrap. Same failures before the merges. They pass where a
  sandbox works (HW7 checks this on Linux).
- `tests/test_doctor.py` x2 (`test_a_healthy_machine_is_all_ok`,
  `test_healthy_output_says_ready_and_json_has_counts_and_verdict`): doctor warns about the ambient `HTTPS_PROXY`.
  With the proxy variables unset, all 114 pass. Queue item A3 isolates the fixture.
- `tests/test_teacher_review_recording.py::test_a_failing_recorder_changes_nothing_about_the_task` (`7 == 8`
  model calls): a known flake, already in `docs/HANDOVER-NEXT.md:173`. It passed in 3 reruns. Queue item A4.

Not run yet: the full suite on the Mac at this tip, on a non-root Linux host with bwrap, and under
`HERA_GATEWAY=python` (HW5, HW7). Before you merge step 0 item 2, decide whether CI's result is enough or you want
HW5 first.

## What the loop must never do
- **Rule 1**: weaken a safety, privacy, tamper, sandbox or budget check to make a test pass. A wrong-looking check
  becomes a question. T37's rewrite of one mirror test is sanctioned by the architect answer; it keeps every
  refusal assertion.
- **Rule 3 and the D-CLI exception**: only `privacy/gateway.py` opens connections. Only `privacy/vendorcli.py`,
  called from `Gateway.send`, may start a vendor CLI, in a jail with no network of its own, never under `none`.
  No real vendor CLI before P4's logged relay (OD-3); the loop uses the fake CLI only. Never edit
  `tests/test_network_isolation.py` or the allow-list tests.
- **HERA never opens a vendor's OAuth token or credential** (OD-4). P8 uses the owner's own sign-in, by hand.
- **Rule 6**: a schema change bumps `SCHEMA_VERSION` and adds a migration; one `[schema]` PR at a time.
- **Rule 9**: never push to `main`; the loop refuses to run there.
- Rules 2, 4, 5, 7 and 8 stand as written: stdlib-only core, tests never touch `~/.hera`, nothing private in the
  repo, no model in the verdict or privacy path, never touch the model server on port 8080.

## Human-only gates
- **Gate 1** (D-OPERATIONAL): a real end-to-end `hera run` on a second toy task with the local model, its summary
  approved by a person (H11; who runs it is Q9).
- **Gate 2** (D-OPERATIONAL): one DACP job on real hardware (HW4m or HW4w) with SANDBOX-1 fixed on the Mac (HW1),
  using T35's runbook (H12).
- **P8**: live acceptance of the Claude Code fallback on Linux with the owner's own sign-in (H13).
- **D-DEFAULT**: the parity suite passes under `rust` on both members' machines (HW6, HW8), then the flip and the
  required `rust` job (C-DEFAULT, H5).
- Fresh setup scripts and real public-CA trust (H9, H10) write `~/.hera` or need live credentials, so they are yours.

## Where Connor fits
- He answers the queue's "Questions" (Q1-Q22) and the `[?]` items, drafts answers in Claude chat, and brings design
  docs in by PR on `connor/<topic>`.
- He reviews your PRs against AGENTS.md before you merge.
- His GPU machine is the likely `HW=wsl` machine (HW4w, HW7, HW8, HW-P2 to HW-P4, L3, L7); whether and when is Q7.
- He records the 2026-12-03 reassignment in OWNER-DECISIONS (H8).
