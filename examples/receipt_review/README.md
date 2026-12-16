# Printer challenge, closed trial

Run from the checkout root using Python 3.11+. Replay consumes local allowlisted data only.

```sh
shasum -a 256 -c examples/receipt_review/freeze.sha256
shasum -a 256 -c examples/receipt_review/result.sha256
PYTHONPATH=src python3.12 -m examples.receipt_review.replay examples/receipt_review/evidence
```

| Arm | Verified defective cases / 3 | Control false alarms | Candidate + reference transitions | Submission |
| --- | --- | --- | --- | --- |
| Receipt probe | 1 | 0 | 20 + 20, cap 32 + 32 | Local only |
| Claude Code | Unscored | Unavailable | 0 + 0 | One; stream rejected |
| Codex | Unscored | Unavailable | 0 + 0 | Zero; preview failed |

On the M1 Pro, offline replay took 0.06 s wall and 16.16 MiB peak RSS. The local probe first saw J fail at event five: stage, print, lose, retry, poll. After the receipt was lost the implementation required a nonempty staging buffer to queue its replacement, even though printing had consumed the buffer. Poll returned false. The oracle returned true. The verified trace has a focused regression test.

The CLI preflight checked Claude Code 2.1.332 and Codex 0.171.0-alpha.13.2, subscription headroom and lack of usage credits. The public input digest is independently checked before starting a client. Each client has its own scratch directory and allowlisted environment. Claude used first-party Pro auth, safe mode, empty tools, no settings sources or MCP connectors; the stream verifier additionally required empty tool and MCP inventories. Claude exited 0, but its stream failed validation after 7.36 s with maximum child RSS 204.63 MiB. This run retained a generic rejection; its exact event, token usage and cost are unavailable. The collector now preserves fixed reason labels for known Claude rejections. Codex stopped at its pre-submission context-exclusion check; the preview's triggering condition, duration and memory are unavailable. Its status is transcribed from the observed preflight exception. Neither client was retried. Zero usable reviewer replies means there is no measured reviewer advantage or prompt effect.

## Validate a manual public reply separately

Put only the native JSON reply to the frozen public.txt exercise in a local file. Use a NEW directory for this provenance. Replace the two example paths below. The offline importer accepts four case IDs, null or one bounded prediction per case, allowlisted event names and two invariant names. It validates before writing, atomically occupies a reviewer slot, and rejects conflicting replacements. It cannot send a model request.

```sh
PYTHONPATH=src python3.12 -m examples.receipt_review.replay /tmp/new-manual-printer --import-reply claude --source /path/to/manual-public-reply.json
```

For a separately authorized future collection, use `examples/recovery_critics/collect_public.py REVIEWER NEW_DIRECTORY --trial printer` after verifying safe-mode or preview isolation, current subscription room and fee constraints. The runner accepts a fixed exercise identifier and hashes the exact assembled bytes. Never include project paths, hidden fixtures or the oracle. Keep future and manual evidence separate from the closed report. Unknown events, unexpected tools and partial streams are rejected. Reviewers and the local probe share the native event vocabulary; no format conversion is required.

Focused verification: 34 tests passed covering the native reply schema, a first-visible regression, idempotent/conflicting imports, malformed and interrupted replies, rejected tool events, Codex lifecycle, and network boundaries. These are synthetic results separate from the historical recovery experiments and live DACP.
