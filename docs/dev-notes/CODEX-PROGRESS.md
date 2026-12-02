# Codex progress

Phase: A (integration handover queue)

## Done

| ID | Change | Tests |
|---|---|---|
| AGENTTOOLS-5 follow-up | Preserved automatic escalation and exercised a real provider-error stop and crash recovery with scripted providers. | 96 passed across continuation, orchestrator, agenttools and network-isolation tests. 62 passed across ladder and authority-isolation tests. |

## Skipped / refuted

## Owner decisions

- 2026-12-02, AGENTTOOLS-5: automatically escalate to the configured strong provider when no alternate is configured, subject to the existing checks.
- 2026-12-02, DATASET-1: record the repository class at run time and use the stricter of the recorded and current classes for dataset export.
- 2026-12-02, PROMO-1: exclude open disputes from the rollback rate and block promotion and rollback while a dispute is open.

## Questions

## Log

- 2026-12-02, AGENTTOOLS-5: reproduced both handover failures before editing the tests. Verified the updated tests on macOS with Python 3.12 and scripted loopback providers.
