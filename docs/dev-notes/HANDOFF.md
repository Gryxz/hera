# HERA handoff: where things stand and what to do next

> Full context, the Fable architect prompt and the Codex loop: [FULL-HANDOVER.md](FULL-HANDOVER.md), [FABLE-DACP-PROMPT.md](FABLE-DACP-PROMPT.md), [CODEX-LOOP.md](CODEX-LOOP.md), [/AGENTS.md](../../AGENTS.md).

HERA is a safety-first runner for coding agents. Its parts:
- an egress privacy gateway and privacy scanners;
- a hash-chained transaction log;
- a sandbox (macOS `sandbox-exec`, Linux `bwrap`);
- a frozen check oracle;
- a spend ledger;
- a content-addressed artifact store;
- a two-machine worker protocol (`dhca/`).

## State, Dec 1 2026
- All fixes so far are committed. The full suite passed with 5032 passed, 120 skipped and 0 failed.
- Every remaining known bug has a test marked `@pytest.mark.xfail(strict=True, reason="OPEN BUG <ID>: ...")`.
- The list with details is in [OPEN-BUGS.md](OPEN-BUGS.md). `grep -rn "OPEN BUG" tests/` finds every test.
- 59 of the open bugs were already reviewed by a skeptic agent, all except ORACLE-1. Still confirm each one before fixing it.

## Setup and tests
```
python3.12 -m venv .venv && .venv/bin/pip install -e '.[dev]'   # or the setup script for your OS
.venv/bin/python -m pytest -q -p no:cacheprovider                 # the full suite (about 28 min on an M-series Mac)
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_scanners.py   # a single area
```
- On Linux the macOS sandbox tests skip, which is expected.
- `SANDBOX-1`'s test only runs with `HERA_TEST_REAL_KEYCHAIN=1`.

## Rules (non-negotiable)
1. Never weaken a safety, privacy, tamper or sandbox check to make a test pass.
2. Tests must never touch the real `~/.hera`. `tests/conftest.py` points `HERA_HOME` at a temp dir; use `tmp_path`.
3. No secrets or personal data in commits. Commit as `Claude <noreply@anthropic.com>` (or the tool's own bot identity).
4. Small commits, one area at a time, each with its tests.

## How to fix an open bug
1. Read the test and the code it names. **First try to refute it**:
   - Is the behaviour intended or documented in `docs/`?
   - Is it unreachable and harmless?
   - Is it a duplicate of another entry?

   If it isn't real, delete its test and say why in the commit message.
2. If it is real, fix the code with the smallest change that does it, and remove the `xfail` marker.
3. Run that test file, then every test file that imports the changed module (`grep -l "hera.<module>" tests/*.py`).
4. Move the entry to a "Fixed" section in OPEN-BUGS.md, with the commit hash.
5. Run the full suite before merging a batch.

## Priority order
1. **High severity:**
   - SANDBOX-1: sandboxed code can list the login keychain through securityd.
   - SCANNERS-5: a card number followed by an expiry or CVV is missed.
   - ARTIFACTS-3: gc deletes the members of a pinned tree whose manifest is over 64 MiB.
   - DECIDE-1: the model-launch target parser misreads `--check-hash-based-pycs <value>`, so the wrong module is picked.
2. **Medium:** sandbox and workspace, the privacy scanners, gateway errors, DHCA (the worker-protocol entries), artifacts and gc races, ledger window caps, providers parsing, toolpacks, LOOP-1, ORCH-1 and ORCH-2.
3. **Low:** the rest.
4. **Needs the owner's decision; don't fix without asking:**
   - DATASET-1: what privacy class a run's dataset export should use.
   - PROMO-1: whether open disputes count as failures in the rollback rate.

## Coverage
Every area has been hunted once, by one finder and one skeptic each. A second loop-until-dry round over the areas with the most findings is worthwhile: scanners, providers, toolpacks, artifacts, cli.

## Also
- Later cleanup, not bugs: [CLEANUP-LATER.md](CLEANUP-LATER.md).
- Long-term direction, not current work: [../ROADMAP-DACP.md](../ROADMAP-DACP.md).
- Still to do by hand on a Mac with a local model: a real end-to-end `hera run` on a second toy task. A human approves the summary.
