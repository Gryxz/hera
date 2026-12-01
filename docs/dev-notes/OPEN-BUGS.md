# Open bugs: found, not yet fixed

Every bug below has a test marked `@pytest.mark.xfail(strict=True, reason="OPEN BUG <ID>: ...")`.
- The suite stays green while the bug exists.
- Once a fix lands, the test XPASSes, and strict mode turns that into a failure. That is the reminder to delete the `xfail` marker.

Find them all with `grep -rn "OPEN BUG" tests/`.

**How to work through this list:**
1. Pick an ID, read its test and the code it names, and fix the code.
2. Remove the marker and run that test file, then every test file that imports the module.
3. Move the entry to "Fixed" at the bottom.

**Rules for fixes:**
- Never weaken a safety or tamper check.
- Never touch `~/.hera`; tests use `tmp_path`.
- Commits use the author `Claude <noreply@anthropic.com>`.

**Needs a design decision** (ask the user before fixing):
- `DATASET-1` (tests/test_hunt7_dataset.py)
- `PROMO-1` (tests/test_hunt8_promotion.py)

| ID | Where | Bug | Test |
|---|---|---|---|
| DATASET-1 | dataset.py `_repo_class` | Real runs never write `repo_policy`, so `hera dataset build` exports nothing. Decide whether to use the class at run time or the stricter of then and now. | tests/test_hunt7_dataset.py |
| PROMO-1 | experiments/promotion.py `_rate` | Open `ORACLE_DISPUTED` verdicts count as failures in the rollback rate. Is that intended? | tests/test_hunt8_promotion.py |
| LOOP-1 | agent/loop.py `_complete` (~351) | A billed `ReplyRejected` (refusal, content_filter or truncated, `had_reply=True`) is retried and billed twice. | tests/test_hunt10_loop.py |
| ORCH-1 | agent/orchestrator.py `continue_` (~1202) | A resumed continuation skips the `max_usd` check. 0.0 installs a cap of zero; nan and -1 raise ValueError instead of `ContinueRefused`. | tests/test_hunt10_orchestrator.py |
| ORCH-2 | agent/orchestrator.py `run` (~1097) | An existing task can be resumed with a different `repo_id` (for example a public one), so the wrong privacy label is used. Library API only. | tests/test_hunt10_orchestrator.py |
