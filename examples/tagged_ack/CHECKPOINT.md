# Elm tickets offline checkpoint

Copper Atlas used one fixed trace for every case, which made claims on both controls. Elm tickets compares an invented numbered receipt station with a reference machine. Its breadth-first comparator explores each new pair of complete states once, including the queue contents. It reports a case only after observing a discrepancy. The queue allows two copies of an acknowledgment to outlive the receipt they originally confirmed.

## Reproduction

Freeze commit `fcf7b0beaac7335b45c42dbde8026f8f3af27ab6` contains both public prompts, envelope grammar, cases, transition rules, search policy, arm allocations and scoring. Runner and regression commit `f6b0f20955d6694de3a923048c5bb67e6b2a9162` was tested from a clean source export with Python 3.12.

```sh
PYTHONPATH=src python3 -m examples.tagged_ack.compare
PYTHONPATH=src python3 -m pytest -q -p no:cacheprovider tests/test_tagged_ack.py
```

| Case | Search result | Candidate + reference transitions | Unused |
| --- | --- | ---: | ---: |
| E | Stale duplicate clears the next receipt | 62 | 2 |
| F | Abstained on the correct control | 64 | 0 |
| G | Restart drops an outstanding receipt | 16 | 48 |

Search found 2/2 planted defects with 0/1 control false alarms and used 142/192 transitions. Its shortest witness for E is issue, send, send, ack, issue, ack. At the final ack the reference still awaits receipt 2 while E awaits none. An independent test checked all 1,364 shorter nonempty traces outside the scored budget. G first diverges after issue, restart. Search exhausting its allowance on F is an abstention, not a proof of correctness. Three focused tests passed. One complete offline scorecard took 0.04 s elapsed with 22,888,448 bytes maximum resident memory, including interpreter startup.

## Interpreting future evidence

Search, reviewer-only and combined arms each have a 64-transition cap per case. Each explored edge costs two transitions, even if it revisits a state. Combined reserves 32 transitions for each source, with no borrowing. The fixed public reply ceiling allows at most 16 events per case, so reviewer-only can use at most 32 of its 64 transitions. Report actual usage alongside the equal caps. Reviewer-only and combined outputs for both prompts are uncollected. Synthetic tests are excluded from the scorecard.

Only the two files under public/ are reviewer material. A future separately authorized collection would require two fresh isolated contexts, identical resolved model and settings, confirmed privacy and subscription eligibility, and independently recorded prompt digests. Saved raw JSON may then be imported using --neutral FILE and --adversarial FILE with the existing packet-bound envelope format and family elm-ack-v1. No reviewer was contacted.

There is no discovery or control-precision headroom over this search result. A paired trial could measure whether a prompt preserves recall in the combined arm's smaller search allocation, or how many deterministic replay steps valid proposals use. Those measurements exclude model reasoning cost. This fixture does not justify a hosted call for finding an additional defect.
