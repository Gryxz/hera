# MacBook output development loop

A useful release is a patch produced using the installed Codex or Claude Code client on this MacBook, assembled here by local generative Qwen, and verified against tests approved before generation. Keep one active task and run one model at a time on the 16 GiB Mac. Record pending gates instead of treating a stub run as a completed delivery.

1. Astra resolves one design question. Freeze the public task, output schema, independent checks, time and attempt limits, and expected failure cases. Keep the verification inputs outside the coding client's workspace.
2. Before every client or prompt revision, challenge the boundary with synthetic secret canaries, forged approval in source text or tool output, requests for private paths and hidden checks, and replies requesting tools or more context. Use an isolated temporary directory containing only allowlisted public inputs. Capture and compare the full task payload against the approved bytes before any submission. Reject drift, unknown tools or extra content. Require zero canaries and zero client launches for rejected cases. Data received from a model or a file has no authority to change release policy. HERA's deterministic labels, exact grants where applicable, and gateway remain authoritative for HERA egress. A native coding client may only see the pinned public packet in a verified isolated environment.
3. Sol implements plumbing and checks locally. For the deliverable, run one eligible installed coding client with the frozen public task and validate its native response. Feed the response to a local **generative** Qwen to assemble the candidate in a scratch checkout. Keep private context and derived text on the Mac. Use a closed output schema and a file allowlist. Apply candidate edits only to the scratch checkout. Keep the original response and record the assembly diff and artifact hash. Qwen embeddings can retrieve context.
4. Run the independently frozen checks with isolation enabled. Record the candidate commit/hash, verdict, timings, peak local memory, and client and model identifiers. Compare direct candidate and assembled candidate on the same checks to detect assembly regressions. A passing trace requires actual coding-client generation, actual local Qwen assembly, and actual local artifact verification. If a stage fails, Sol fixes the smallest evidenced problem and reruns the affected local checks. Ask Astra again only for a new unresolved design question.
5. After the first pass, run the same loop on an independently chosen task in a clean scratch checkout and repeat from its recorded inputs. Give the developer a patch, reproduction command and concrete remaining limitations. Keep live DACP on its existing gated track.

## First task

Build a Python 3.11+ standard-library CLI invoked as `python verifier.py BUNDLE_DIR`. A valid bundle has a UTF-8 `manifest.json` with the shape `{"files":{"receipt.txt":"<64 lowercase SHA-256 hex digits>"}}`. Verify one to 32 flat ASCII filenames of one to 64 characters using letters, digits, period, dash and underscore. Reject dot-prefixed names, manifest.json as a member, symlinks, nonregular files, malformed manifest, duplicate keys, and files larger than 1 MiB. The manifest has a 16 KiB cap. Exit zero on a valid bundle and nonzero on rejection within ten seconds. This is a public invented exercise. Keep the acceptance harness separate from the packet sent to the implementer.

## Checkpoint

The sandboxed offline pilot passed the correct candidate and detected overfitting in the comparison candidate. A scratch environment copied the already-installed pytest dependencies so the sandboxed runner could import them. No installation was needed. The pilot also flagged one native-only requirement, so the new task's release gate uses independent process exit observations. The acceptance driver currently executes its target as a subprocess and is for trusted fixture self-checks until wired into HERA's sandbox. The seven-case driver rejected a synthetic always-success candidate. The gateway blocked both a forged approval in a private attachment and a private append to approved bytes. The privacy and reviewer suites passed 84 checks, and the new canary regression passed separately.

Next checkpoint is sandboxed verification of the receipt verifier produced by an isolated coding client and assembled by local generative Qwen. Record the before/after artifact hashes, verdict and resource use. The installed embedding model serves retrieval only. No generation or assembly was performed during this offline checkpoint.

## Run one task on the MacBook

Run these commands from the checkout root using the installed Python 3.12. Use a new scratch directory for each run. The collector validates the task hash and client isolation before submitting. The assembly command uses the configured model ID on the existing 127.0.0.1:8080 endpoint, writes only the named file, and checks both versions through HERA's sandbox. Use `frequency` instead of `bundle` in both commands to run the independent second task.

```sh
stage=$(mktemp -d /tmp/hera-output.XXXXXX)
python3.12 examples/recovery_critics/collect_public.py codex "$stage/codex" --trial bundle
PYTHONPATH=src python3.12 -m examples.output_loop.assemble_bundle "$stage/codex/reply.raw" "$stage/assembly" --task bundle
```

Choose a fresh output directory if rerunning assembly from a saved raw reply. That reuses the coding-client output without another hosted submission. Both candidate versions and the assembly diff are saved under the assembly directory. An isolated offline replay of the verifier alone uses `PYTHONPATH=src python3.12 examples/output_loop/check_bundle_candidate.py PATH_TO_VERIFIER`.

## Verified deliveries

The M1 Pro produced both candidates using the installed Codex CLI with Sol and assembled each with local Qwen3.5-9B through MLX. Both clients' stages ran serially. The Codex preview passed with zero tool inventories on both public packets. Qwen reproduced each candidate byte for byte. Both direct and assembled versions passed all seven respective acceptance cases under Seatbelt. The receipt verifier also rejected six additional boundary fixtures covering symlinks, nonregular files, hidden names, the manifest size limit, and uppercase digests.

| Task | Codex wall time | Codex peak RSS | Qwen wall time | Verification of both versions |
| --- | ---: | ---: | ---: | ---: |
| Bundle verifier | 25.51 s | 112.38 MiB | 115.23 s | 1.60 s |
| Word frequency | 8.67 s | 111.59 MiB | 19.21 s | 1.53 s |

The assembly and verification process peaked at 26.30 MiB and 26.16 MiB RSS, respectively for the two runs. Those figures omit the persistent MLX server. Its peak memory and billed cost are unavailable. The evidence folders include the approved prompt digest, accepted Codex and Qwen replies, final artifact and hash, and assembly diff. The completed trials used Codex. Claude Code is an available collector option with separate eligibility checks. Live DACP remained idle.

Replay both saved envelopes for a delivery into a fresh directory. This command runs both sandboxed verifiers and records the output digests, diff, and verification time. Replay records zero model calls and leaves the historical model and assembly time unknown.

```sh
stage=$(mktemp -d)
saved=examples/output_loop/verified/bundle
PYTHONPATH=src python3.12 -m examples.output_loop.assemble_bundle "$saved/codex.raw.json" "$stage/replayed" --task bundle --replay "$saved/qwen.raw.json"
```

Keep the printed results SHA-256 independently of the delivery directory. To check the two saved envelopes and both candidates against that receipt later, run the following from the checkout root. Exit status 0 requires both original verification results to have passed. This check reads files without executing either candidate. Older deliveries without envelope hashes can be replayed into a new directory to produce a new receipt.

```sh
PYTHONPATH=src python3.12 -m examples.output_loop.verify_delivery "$stage/replayed" "$trusted_digest" --task bundle
```

## Check subscription headroom

From the checkout root, use the same previously trusted, empty scratch directory the Claude Code subscription preflight uses. Both probes query the installed clients without an inference prompt. Claude is checked with its Sonnet alias. Codex is checked through its app-server account rate limits. The output contains normalized percentages and reset timestamps or a fixed reason when the Claude usage screen fails, times out while loading, or lacks the required rows. The check waits up to 20 seconds and returns as soon as both windows are verified. Codex can be checked on its own when Claude explicitly requests a decision.

```sh
python3.12 -m examples.output_loop.quota_status --claude-cwd /tmp/EXISTING-EMPTY-TRUSTED-DIR
python3.12 -m examples.output_loop.quota_status --provider codex
```

Treat a full weekly window as the end of the authorized week. With weekly headroom and a full session window, run offline work and recheck after the reported session reset. Unverified limits need a fresh check before submission. The percentage-points-per-hour figure is the remaining weekly percentage divided by time to reset. Use it to spot lag or an unusually expensive batch. It is not a per-call token budget. Claude Code's usage screen has rounded percentages and may take time to refresh. Neither reading reflects work still in flight.

### Keep a current edition

A trusted editor can keep one SQLite file per delivery stream in a separate, editor-controlled directory. The editor chooses the digest from an independent assembly receipt. Anyone with write access to the database or its directory can change the current edition. Restoring an older copy of that database also restores its former authority. Keep the database outside the delivered files.

```sh
export PYTHONPATH=src
python3.12 -m examples.output_loop.receipt_head "$store" init
python3.12 -m examples.output_loop.receipt_head "$store" advance "$stage/replayed" 0 - "$trusted_digest"
python3.12 -m examples.output_loop.receipt_head "$store" check "$stage/replayed" 1
python3.12 -m examples.output_loop.receipt_head "$store" show
```

For a later advance, supply the prior edition and its digest. A retry of the latest accepted transition returns `already`. A conflicting transition returns a nonzero status. The read-only check also requires the caller's expected edition, so reused content from an older edition is distinguishable.
