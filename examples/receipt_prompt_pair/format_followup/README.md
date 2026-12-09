# Claude Code native JSON follow-up

On December 8, 2026, the MacBook ran one fresh Claude Code turn per arm through the existing Pro subscription. Both packets add the same raw-JSON direction to their equivalent December 7 prompt. Their only arm difference remains the ordering challenge. The fixture, baseline, tool isolation, model, and replay budget are shared. Both replies resolved to claude-opus-5-5.

Both replies were native JSON and found P, Q and R, with no false alarm on S. Each used 13 of the 32 permitted transitions per machine. The local baseline used 16 transitions and found Q and R. P duplicates a delivered receipt after restart. The neutral turn took 5.40 s (201.31 MiB peak child RSS). The challenge took 5.54 s (206.05 MiB peak child RSS). This checks protocol completion on the existing exercise. A single pair on reused cases gives limited evidence about wording effects.

Raw responses and collection metadata are under collection. Approved native replies are under evidence. The first trial keeps its original rejection. No model-based conversion or repair was applied to either follow-up reply. The new test rejects a prior-trial receipt and stops a forged-approval append before launching any client. The focused suite passed 33 tests. Live DACP stayed idle.

Replay the follow-up locally from the checkout root:

```sh
shasum -a 256 -c examples/receipt_prompt_pair/format_followup/freeze.sha256 &&
  PYTHONPATH=src python3.12 -m examples.receipt_prompt_pair.compare --format-followup --evidence examples/receipt_prompt_pair/format_followup/evidence
```
