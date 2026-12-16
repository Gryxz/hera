# Matched receipt prompts

Replay from the checkout root:

```sh
shasum -a 256 -c examples/receipt_prompt_pair/freeze.sha256 && PYTHONPATH=src python3.12 -m examples.receipt_prompt_pair.compare
```

The saved offline table contains one actual deterministic baseline and four unscored reviewer arms. The baseline found Q and R and used 16 of the allowed 32 transitions per machine across four cases. S is the control. Suite fixtures also demonstrate a P addition and an S false alarm. Those fixtures are invented inputs to the scorer. The reviewer packets contain the public behavior and schema. The executable oracle and replay traces stay local.

The neutral and adversarial arms share an identical 16 KiB reply ceiling, at most two distinct proposals per case, and eight events per case in each machine. The adversarial variant adds only the frozen closing challenge. Both arms use the same installed-client and tool isolation settings and must report the same resolved model for each paired client. The scorer evaluates every submitted event and reports used transitions, unconfirmed cases, control false alarms, and exact gains and misses against the local baseline. It rejects mislabeled evidence, changed digests, malformed proposals, and unequal caps. A forged approval or appended private marker failed validation before any client subprocess launched.

The historical printer comparison replay matched its saved JSON exactly. Codex 0.171.0-alpha.13.2 passed an installed-client preview with outbound networking denied and its eventual execution intercepted. Its previous accepted stream and locally replayed findings establish the older transport path. Claude Code 2.1.332 reproduced the historical thinking_tokens event against a loopback stub without external access. The current verifier accepted the complete tool-free turn. These are offline compatibility checks. Current subscription quota, upstream transport, and the paired result remain unverified. Zero hosted submissions were made in this milestone.

## When collection is separately authorized

Verify current subscription headroom and isolation for both clients. For each client and arm, substitute CLAUDE or CODEX with the lowercase client name, and ARM with neutral or adversarial. Start with an empty scratch directory. Collect one turn per arm using:

```sh
PYTHONPATH=src python3.12 -m examples.recovery_critics.collect_public CLIENT /tmp/new-receipt-CLIENT-ARM --trial receipt-ARM
PYTHONPATH=src python3.12 -m examples.receipt_prompt_pair.compare --evidence /tmp/new-receipt-evidence --import-collection /tmp/new-receipt-CLIENT-ARM
```

Use distinct fresh collection folders and the same local evidence directory for all four imports. Keep the model configuration fixed across each provider pair. Unknown events, mismatched models and failed privacy checks leave the affected arms unscored. Native JSON is the only reply format used in this comparison. Import and replay do not launch either client.

Focused verification: 32 passed. Historical evidence and the scoped HTML report are unchanged. The existing model server remained in place.
