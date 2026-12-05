# Continuing recovery evaluation

The lifecycle search found B, C, F, G and H. The original search found D. Both used 128 candidate transitions and 128 reference transitions across eight candidates, and neither flagged a control. Lifecycle search used 48 shorter replays; original search used 16. Equal cost here means event applications. Reset overhead, trace shape and independent final observations differ. The old Claude arm used the v1 replay-slot protocol and is not a transition-matched comparison.

Run `PYTHONPATH=src python3.12 examples/recovery_search/compare.py` at the repository root. Compare case IDs and traces with results.json; wall-clock fields vary. The historical v1 arms were independently replayed and the original report, reply and freeze remain at their recorded bytes.

Codex collection now validates a single complete tool-free event lifecycle and records allowlisted diagnostics on parse rejection. Its tests use invented JSONL streams. The old wrapper retained no offending item type or stream, so the original cause remains unidentified and live client compatibility remains unverified.

Next checkpoint: freeze a fresh family of invented recovery cases with delayed acknowledgements and multiple lease generations. Reserve unseen cases before tuning any scheduler. Compare a lease-aware prefix schedule against these baselines on identical event-transition budgets. Keep retrospective tuning and held-out evaluation results separate. Verify the Codex adapter against a sanitized, known-origin client-format recording before considering a separate fresh reviewer trial.
