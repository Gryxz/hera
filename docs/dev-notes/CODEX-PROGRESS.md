# Codex progress

Phase: A (integration handover queue)

## Done

| ID | Change | Tests |
|---|---|---|
| AGENTTOOLS-5 follow-up | Preserved automatic escalation and exercised a real provider-error stop and crash recovery with scripted providers. | 96 passed across continuation, orchestrator, agenttools and network-isolation tests. 62 passed across ladder and authority-isolation tests. |

## Skipped / refuted

- DATASET-1 | SKIPPED-UNCLEAR | The approved recipe's old-class-unrecognized branch would replace an unknown repo_policy.class (which existing export tests treat as unlabelled) with a current public class. Its SELECT and UPDATE are separate autocommit statements and can overwrite a concurrent stricter class with a weaker one. Existing xfail reproduction remains unchanged.

## Owner decisions

- 2026-12-02, AGENTTOOLS-5: automatically escalate to the configured strong provider when no alternate is configured, subject to the existing checks.
- 2026-12-02, DATASET-1: record the repository class at run time and use the stricter of the recorded and current classes for dataset export.
- 2026-12-02, PROMO-1: exclude open disputes from the rollback rate and block promotion and rollback while a dispute is open.

## Questions

- DATASET-1 | Can the recipe preserve unknown existing classes as blocked and perform the stricter-only repo_policy update atomically? Concurrent writers can both read public, then a sensitive update can commit before a personal update that lowers it. The current recipe does not define these cases, so implementation is skipped until clarified.

## Log

- 2026-12-02, AGENTTOOLS-5: reproduced both handover failures before editing the tests. Verified the updated tests on macOS with Python 3.12 and scripted loopback providers.
- 2026-12-02, DATASET-1: reproduced the strict-xfail test (1 xfailed). Stopped before edits after identifying unknown-class downgrade and a concurrent-update race in the approved recipe.
