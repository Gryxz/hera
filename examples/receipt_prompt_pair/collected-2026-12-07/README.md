# Matched receipt collection on December 7, 2026

Each installed client received one neutral turn and one challenge turn with no resubmissions. Both subscriptions had headroom at preflight. Each client started in a fresh scratch directory. The frozen public prompt digest, tool-free stream and closed event vocabulary were checked. No conversion was used.

The local baseline found Q and R. All three scorable replies proposed the same witnesses for P, Q and R and abstained on S. P's witness is submit, poll, restart, retry, poll. At the last poll P returns a duplicate receipt. The reference emits no receipt. Codex's challenge added zero verified findings over its neutral arm in this single pair. Claude's challenge client stream arrived successfully, but its entire output was a fenced Markdown block. Native JSON validation rejected it. The preserved raw reply and collector receipt show the distinction. The local evidence entry explicitly records rejection without editing the model output or assigning a score.

| Client and arm | Wall time | Outcome |
| --- | ---: | --- |
| Codex neutral | 7.17 s | 3 verified |
| Codex adversarial | 7.96 s | 3 verified |
| Claude neutral | 4.59 s | 3 verified |
| Claude adversarial | 6.74 s | Rejected at native JSON import |

This single frozen exercise cannot establish a general effect of adversarial wording. The challenge ran second for both clients. The live benchmark and historical comparisons were outside the run.

Replay from the checkout root with `PYTHONPATH=src python3.12 -m examples.receipt_prompt_pair.compare --evidence examples/receipt_prompt_pair/collected-2026-12-07/evidence`.
