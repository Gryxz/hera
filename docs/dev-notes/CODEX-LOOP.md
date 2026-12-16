# Codex CLI loop

> **Superseded on 2026-12-03 by [AGENT-LOOP.md](AGENT-LOOP.md) and `scripts/agent-loop.sh`.** Follow AGENT-LOOP.md and
> [WORK-QUEUE.md](WORK-QUEUE.md), not the steps below. The branch AGENTS.md rule 9 refers to is the `loop/<date>`
> branch cut from `main` as AGENT-LOOP.md shows. The `codex-fixes` and `dacp-m1` branches below are obsolete. The
> sandbox notes below (nested `sandbox-exec`, loopback servers) still apply.

Codex runs this file once per iteration, with no memory between iterations. Everything it needs to remember goes in
`docs/dev-notes/CODEX-PROGRESS.md`; create that file on the first run if it is missing. The standing rules are in
`/AGENTS.md`.

## Running the loop (owner, in a terminal at the repo root)

```bash
git fetch origin && git switch -c codex-fixes origin/main     # Phase A; the first time only
python3.12 -m venv .venv && .venv/bin/pip install -e '.[dev]'  # if .venv is missing

# one iteration:
codex exec --full-auto "Follow docs/dev-notes/CODEX-LOOP.md exactly. Do ONE item, then stop."

# unattended loop: stops when Codex writes ALL-DONE or BLOCKED as the last line of the progress file
while true; do
  codex exec --full-auto "Follow docs/dev-notes/CODEX-LOOP.md exactly. Do ONE item, then stop." || break
  tail -1 docs/dev-notes/CODEX-PROGRESS.md | grep -qE '^(ALL-DONE|BLOCKED)' && break
done
```

Check the exact flag names with `codex exec --help`, since they change between versions.

Codex's own sandbox can break HERA's tests in two ways:
- **Nested `sandbox-exec` fails** with "Operation not permitted" or "sandbox_apply". The sandbox tests are
  environment failures inside the Codex sandbox, not bugs. Run Codex with `--sandbox danger-full-access` (trusted local
  repo only), or record the affected tests as "needs a run outside Codex" in the progress file.
- **Loopback mock servers fail** to bind or connect. Allow network in the workspace sandbox (for example
  `-c sandbox_workspace_write.network_access=true`), or use the same full-access option.

Never "fix" either one by editing tests or sandbox code.

Checks that only mean something on the real Mac and PC (the real keychain, the macOS sandbox, `bwrap` under WSL2,
two-machine pairing, the GPU) have their own loop: [CODEX-LIVE-DEVICE-LOOP.md](CODEX-LIVE-DEVICE-LOOP.md).

---

## What to do in one iteration (Codex: follow this)

### Step 0: orient (always)
1. `git status`. If the tree is dirty from a previous interrupted run, look at the diff. If it is a sound partial fix,
   finish it; otherwise `git stash` it and record that in the progress file.
2. Read `docs/dev-notes/CODEX-PROGRESS.md`. If it is missing, create it with the sections `Phase`, `Done`,
   `Skipped / refuted`, `Questions` and `Log`.
3. Decide the phase:
   - **Phase A (bugs)** while `grep -rn "OPEN BUG" tests/` still finds IDs that are not in "Done" or "Skipped".
     Branch: `codex-fixes`.
   - **Phase B (DACP tickets)** only when the progress file's `Phase:` line says `B`. The owner sets that after Phase A's
     blockers merge and `docs/dev-notes/DACP-TASKS.md` exists. Branch: `dacp-m1`.

### Step 1: pick exactly ONE item
- **Phase A, if `docs/dev-notes/CODEX-FIX-RECIPES.md` exists:** pick the first unfixed ID in the order of that
  file (it replaces the order below), and in steps 2 and 3 follow that bug's recipe exactly. Read its section 0
  first. Two bugs, DATASET-1 and PROMO-1, are not found by the "OPEN BUG" grep; the recipes file says how to
  find them.
- **Phase A.** Pick the first unfixed ID in this order:
  1. high: SANDBOX-1, SCANNERS-5, ARTIFACTS-3, DECIDE-1;
  2. medium: DHCA-1..3, SANDBOX-2/4, ARTIFACTS-1/2, then the remaining mediums in the order of the OPEN-BUGS.md table;
  3. low.

  Never pick DATASET-1 or PROMO-1 unless the progress file's "Owner decisions" section contains the owner's answer.
- **Phase B.** Pick the first ticket in `DACP-TASKS.md` whose dependencies are all in "Done". Skip tickets that are
  `BLOCKED-ON: DRn` while that DR's "Owner decision:" line in `DACP-MILESTONE-1.md` is still blank.

### Step 2: understand and try to refute (Phase A)
- Read the bug's test, find it with `grep -rn "OPEN BUG <ID>" tests/`, and read the code it names.
- Ask yourself whether the behaviour is intended or documented, whether it is unreachable, and whether it is a
  duplicate.
- If it is *not* a real bug, delete its test, note the reason under "Skipped / refuted", commit, and stop the
  iteration.

### Step 3: fix
- **Phase A.** Make the smallest change that makes the xfail test pass for the right reason. Remove the `xfail`
  marker. If the fix has an obvious sibling case (the same pattern in a neighbouring function named in the bug), cover
  it too and add a test.
- **Phase B.** Write the ticket's tests first, then the code. Follow the ticket exactly. If the ticket is ambiguous or
  wrong, do not invent a design. Write the question under "Questions", mark the ticket `SKIPPED-UNCLEAR`, and stop the
  iteration.
- Respect every rule in `/AGENTS.md`. A fix that needs a rule broken goes under "Questions" instead.

### Step 4: verify
1. Run the item's test file.
2. Run every test file that imports the changed modules: `grep -l "hera.<module>" tests/*.py`.
3. Run `tests/test_network_isolation.py` and any `*import*` allow-list tests.
4. Every 5th Done item (check the count in the progress file), run the full suite and record the summary line under
   "Log".

If anything else fails, either fix the item properly or revert it with `git checkout -- .`. Never leave a red tree.

### Step 5: record and commit
1. **Phase A:** move the bug's row in `docs/dev-notes/OPEN-BUGS.md` to a `## Fixed` section at the bottom, adding
   the commit subject.
2. Add a line under "Done" in the progress file: `<ID> | <one-line what changed> | <tests run>`.
3. Commit one item per commit: `git add -A && git commit -m "<ID>: <what and why>"`.
4. Every 5 Done items, `git push -u origin HEAD`. That pushes the branch only, never `main`.

### Step 6: stop
- If nothing is left to pick in the current phase, make the progress file's last line `ALL-DONE phase <A|B>`.
- If every remaining item is blocked on the owner, make the last line `BLOCKED: <why>`.
- Then end the iteration. Do not start a second item.
