# Recovery critic experiment

The goal is a reproducible offline comparison on one MacBook. Freeze the public exercise, oracle, search schedules, budgets and scoring before any collection. Next implement strict local import and replay, collect only isolated subscription replies, then verify a clean checkout and record the results. The previous independent one-step exercise caught 4/4 planted defects with each coding client and bounded search.

The freeze passed its witness test before either reviewer submission. The CLI and import tests passed. Claude produced a valid reply. The Codex collector stopped at its client-item check and the arm is unavailable under the frozen one-call rule. New-trial collection retains item type names and timing even if the check fails. Saved results use native JSON; no conversion was required.

## Closed trial

The replay ran in a clean detached checkout on the M1 Pro MacBook with Python 3.12. The CLI took 0.91 s elapsed including interpreter startup and imports, 0.374 ms inside the comparison, and 47,054,848 bytes peak RSS. The attached results.json contains every credited case and its shortest confirming subsequence from the submitted witnesses. The second clean replay reproduced the findings from the importing checkout.

| Arm | Replays / reserved | Defects / 6 | Additional vs search | Repeated findings | Unconfirmed claims | Control false alarms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Fixed search | 16/16 | 1 | 0 | 0 | 0 | 0 |
| Claude Code | 12/16 | 6 | 5 | 5 | 1 | 0 |
| Search plus Claude | 14/16 | 6 | 5 | 1 | 0 | 0 |
| Codex | unavailable / 16 | unavailable | unavailable | unavailable | unavailable | unavailable |
| Search plus Codex | unavailable / 16 | unavailable | unavailable | unavailable | unavailable | unavailable |

All scored arms had zero invalid entries. Search inspects both observations but only two fixed pseudorandom traces per candidate. The reviewers see the public candidate branches and can target their traces. The five additional findings measure that specific comparison. The result does not establish an advantage over targeted model-based search or over another reviewer.

Claude Code 2.1.332 reported one turn with claude-opus-5-5. The client took 7.736 s wall time and the maximum child RSS (auth check and client) was 207.81 MiB. Client-reported tokens were 2 input, 891 output, 649 cache read and 2,055 cache creation. Its USD 0.0343978 estimate is a model-usage equivalent. Actual invoiced cost and remote peak memory are unavailable. First-party Pro auth and subscription headroom were verified and no usage credits were available.

Codex CLI 0.171.0-alpha.13.2 was submitted once via ChatGPT subscription with gpt-6.2-sol after checking remaining quota. For the isolated preflight, a read deny on local skills and project roots removed personal paths from the prompt preview. The actual command additionally ignored user config and exec rules. The client returned a completed item outside the collection wrapper's reasoning/message allowlist. The wrapper discarded its output before preserving item type, timing or usage. Tool execution cannot be inferred from that check. Its elapsed time, memory, usage, delivered model-call count and cost are unavailable. Neither Codex arm has a scored reply. No second submission was made.

The installed coding clients handle their own subscription transport. HERA imports allowlisted public data only. No hosted API adapter, operational ledger or local model server participates in this trial. The two subscription submissions each used the pinned user prompt and separate empty scratch directories. There were no Qwen conversions.

All milestones are complete for this protocol. A future trial can test whether reviewer traces beat a targeted state-space search under the same replay budget. A fresh Codex trial should inspect sanitized event types from a harmless client-format fixture before collecting any reviewer reply.
