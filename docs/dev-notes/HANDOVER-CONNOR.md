# Handover to Connor (Dec 2 2026)

Your role is the **thinking side** of HERA: design, decisions, review and reading the code for bugs, all done with
Claude chat. Alex's agent loop does the building: tests, code and commits. Keeping the two apart means you never
edit the same files.

Read first: [FULL-HANDOVER.md](FULL-HANDOVER.md) sections 1–2 (what HERA is and its rules),
[HANDOVER-ALEX.md](HANDOVER-ALEX.md) (what the loop is doing) and `/AGENTS.md`.

## How your work gets into the repo
1. Claude chat writes complete Markdown files.
2. On github.com, create a branch `connor/<topic>`, use **Add file → Upload files** to add them under
   `docs/dev-notes/` or `docs/research/`, and open a PR to `main`. The owner merges it.
3. **Never edit** `WORK-QUEUE.md`, `OPEN-BUGS.md` or `DACP-LEDGER.md`. Alex's loop owns those files. If something
   should go in the queue, say so in the PR description and the owner or Alex adds it.

## Your queue, in order
0. **Strategy session.** Run the corrected prompt in [STRATEGY-PROMPT-2026-12.md](STRATEGY-PROMPT-2026-12.md); its fact-check table shows what changed from your draft. Output: `docs/STRATEGY_2026-12.md` on branch `strategy-2026-12`, PR to `main`.
1. **Decision models → decisions, then tickets.** The source is `docs/research/decision-models/`, starting with
   `DEC-synthesis-and-plan.md`.
   - Turn its section 8 owner decisions into decision records: options table, facts, recommendation, what is
     unverified, and a blank "Owner decision:" line. Use the style of `docs/DHCA-v2.md` section 2.
   - Output: `docs/research/decision-models/DEC-DECISIONS.md`.
   - Once the owner fills in the decisions, write `DEC-TASKS.md` in exactly the ticket format of
     `docs/dev-notes/DACP-TASKS.md`, so the loop can build it with no further design choices.
2. **Answer the loop's questions.** Every `[?]` item under "Questions" in `WORK-QUEUE.md` gets a drafted answer for
   the owner to approve, citing the docs and code.
   - The first is `test_continue.py`: after a provider error with no alternative provider, does `docs/AGENT.md` say to
     escalate to the paid strong tier or to stop with PROVIDER_ERROR?
   - Output: `docs/dev-notes/ANSWERS-<date>.md`.
3. **Review Alex's PRs.** Paste the diff, or the PR link if Claude chat has GitHub access, and check it against
   `/AGENTS.md`:
   - any weakened safety, privacy, sandbox or budget check;
   - any new network import or third-party dependency in the core;
   - any test edited to pass instead of the code being fixed;
   - anything private committed;
   - and whether the change does what its ticket asked.

   Leave the result as PR comments.
4. **Hunt bugs by reading code**, in areas the loop is not touching: `src/hera/agent/`, `src/hera/oracle/`,
   `src/hera/privacy/gateway.py` and `src/hera/ui/`.
   - Every finding needs the exact file and line, a concrete input that triggers it, how it can be reached (CLI,
     config, network peer or model output), and a severity.
   - Try to refute each finding before you keep it.
   - Output: `docs/dev-notes/CONNOR-FINDINGS-<date>.md`, in the OPEN-BUGS.md table format. The loop proves each one
     with a test before anyone fixes it.

## Later: hardware
Connor has a GPU machine. When the owner says so, he takes over the `HW` items in `WORK-QUEUE.md`, following
`CODEX-LIVE-DEVICE-LOOP.md`. That covers the real keychain test, Metal or CUDA inside the sandbox, `hera bench`, and
the T33/T34 live checks. Not now.
