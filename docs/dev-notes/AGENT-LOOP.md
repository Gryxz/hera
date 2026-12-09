# Agent loop: one item per iteration

Run this with `scripts/agent-loop.sh`, which works with either Codex CLI or Claude Code. Each iteration starts with no
memory. The queue lives in [WORK-QUEUE.md](WORK-QUEUE.md), and the rules for agents are in `/AGENTS.md`. Never break
them, even if every test passes.

## Starting a long pass (human, at the repo root)

```bash
git fetch origin && git switch -c loop/$(date +%Y%m%d) origin/main   # never run the loop on main
python3.12 -m venv .venv && .venv/bin/pip install -e '.[dev]'        # first time only
scripts/agent-loop.sh codex      # or: scripts/agent-loop.sh claude
```

Run it inside `tmux` or `screen` so it survives a closed terminal. Useful environment variables:

| Variable | Default | Effect |
|---|---|---|
| `MAX_ITERS` | 200 | hard stop after this many iterations |
| `STALL_LIMIT` | 3 | stop after this many iterations in a row with no new commit |
| `HW` | (unset) | `mac`, `wsl` or `both`: also work on the matching `HW` items on this machine |

Stop it any time with Ctrl-C. Running the script again resumes from the queue file. Before merging each batch, review
the branch and open a PR to `main`.

---

## One iteration (agent: follow this exactly, then stop)

1. **Orient.**
   - Run `git status`. If the tree is dirty from an interrupted run, either finish that item properly or run
     `git stash` and say so in the queue's Questions section.
   - Make sure you are not on `main`. If you are, stop.
2. **Pick one item.** Take the first `[ ]` line in WORK-QUEUE.md.
   - Skip `HW` lines unless the `HW` environment variable says you are on that machine.
   - Also skip a line marked `after: X` until X is `[x]`.
   - If no open item is left that you are allowed to do, append `ALL-DONE` (or `BLOCKED: <why>`, if only `[?]` items
     remain) as the last line of WORK-QUEUE.md, commit, and stop.
3. **Understand it.** Read the item's source:
   - for a bug, its test (`grep -rn "OPEN BUG <ID>" tests/`) and its recipe in CODEX-FIX-RECIPES.md;
   - for a ticket, its section in DACP-TASKS.md and any rulings about it in DACP-LEDGER.md;
   - and the code involved.
   For a bug, first try to refute it: is the behaviour intended or documented, is it unreachable, or is it a duplicate?
4. **Do it.**
   - Write the tests first.
   - Make the smallest change that does the job. Follow the ticket exactly.
   - If the item needs a design decision the documents don't make, don't invent one. Mark it `[?]`, write the question
     under "Questions", commit, and stop.
   - A fixed strict-xfail test then XPASSes, which counts as a failure, so remove its marker.
5. **Verify.**
   - Run the item's test files.
   - Run every test file that imports a changed module (`grep -l "hera.<module>" tests/*.py`).
   - Run `tests/test_network_isolation.py` and the import allow-list tests.
   - Every 5th `[x]` item, run the full suite (`.venv/bin/python -m pytest -q -p no:cacheprovider`) and append its
     summary line under "Log" at the end of WORK-QUEUE.md.
   - Never leave the tree red. Either fix it properly or revert it with `git checkout -- . && git clean -fd src tests`.
6. **Record.**
   - Mark the item `[x] <short hash>`. For a bug, also move its row to "Fixed" in OPEN-BUGS.md. For a DACP ticket, add
     its line to DACP-LEDGER.md.
   - Commit, one item per commit: `git add -A && git commit -m "<item id>: <what and why>"`.
7. **Stop.** Do not start a second item. The script starts the next iteration and pushes the branch every few
   commits.
