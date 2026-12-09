# Continuing recovery evaluation

The lifecycle search found B, C, F, G and H. The original search found D. Both used 128 candidate transitions and 128 reference transitions across eight candidates, and neither flagged a control. Lifecycle search used 48 shorter replays; original search used 16. Equal cost here means event applications. Reset overhead, trace shape and independent final observations differ. The old Claude arm used the v1 replay-slot protocol and is not a transition-matched comparison.

Run `PYTHONPATH=src python3.12 examples/recovery_search/compare.py` at the repository root. Compare case IDs and traces with results.json; wall-clock fields vary. The historical v1 arms were independently replayed and the original report, reply and freeze remain at their recorded bytes.

Codex collection now validates a single complete tool-free event lifecycle and records allowlisted diagnostics on parse rejection. Its tests use invented JSONL streams. The old wrapper retained no offending item type or stream, so the original cause remains unidentified and live client compatibility remains unverified.

Next checkpoint: freeze a fresh family of invented recovery cases with delayed acknowledgements and multiple lease generations. Reserve unseen cases before tuning any scheduler. Compare a lease-aware prefix schedule against these baselines on identical event-transition budgets. Keep retrospective tuning and held-out evaluation results separate. Verify the Codex adapter against a sanitized, known-origin client-format recording before considering a separate fresh reviewer trial.

## Frozen lease and receipt family

The new family and comparison protocol were committed before scoring. Replay with `PYTHONPATH=src python3.12 -m examples.recovery_search.lease_family.score`. Two independent invocations produced byte-identical JSON. The original policy caught the owner-only fault in both channels (P02 and P05); the lifecycle policy caught loss of the durable checkpoint on restart in both (P06 and P07). Each caught two of eight faulty cases and one of four distinct fault mechanisms. Both passed both controls. Each spent 160 candidate and 160 reference transitions across ten cases, with 20 original versus 60 lifecycle replays. Neither policy found either receipt fault. Acceptance tests separately demonstrate immediate delivery, a dropped acknowledgement followed by retry, an old submission after two reassignments, and restart persistence. No state pruning was used.

The first original witness reduces to b, expire, write. B stages an unissued token (-1); expiry grants B generation 1; the defective writer accepts the old packet because its owner matches. The reference ledger remains empty. Shortest-subsequence verification used 63 replay pairs and 145 transitions per machine outside the scoring budget. See lease_family/results.json. These are offline policy measurements on invented machines; v1 reviewer measurements belong to their original fixture.

One next dispatch: freeze a receipt-aware schedule on this now-visible family and evaluate it once on independently reserved cases at the same transition cap.
