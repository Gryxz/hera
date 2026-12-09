# Offline client-stream diagnosis

Use the installed versions for this evidence: Claude Code 2.1.332 and Codex CLI 0.171.0-alpha.13.2. No subscription inference or reviewer calls were made. Raw client output is not part of the evidence bundle.

| Local experiment | Result |
| --- | --- |
| Codex with the collector flags, empty scratch directory, privacy preview and outbound network denied by Seatbelt | thread.started, item.completed (type error), turn.started. The item's message announces the enabled experimental omit_skill_descriptions and skip_host_skill_discovery features. |
| Same Codex experiment with suppress_unstable_features_warning=true | thread.started, turn.started. The subsequent blocked transport still emitted errors and turn.failed. Both privacy flags remained enabled, and the preview passed. |
| Claude against a synthetic loopback Messages service with a five-second delay and normal success | ui.render notice, init, assistant, result. The existing parser accepted the real client stream. |
| Same Claude executable, first synthetic request returns HTTP 529 and the second succeeds | ui.render notice, init, system/api_retry, assistant, successful result (exit zero). The previous parser rejected this real client stream with the recorded reason “unknown Claude event”. The revised parser rejects it with “upstream retry reported”. |
| Claude subscription client denied all network by Seatbelt | init followed by multiple system/api_retry records before local timeout. |

The loopback experiments used a synthetic key and disposable config; the client sandbox allowed outbound TCP only to the stub port. Numeric retry metadata in the single-transient reproduction included attempt 1, maximum 10, HTTP 529 and 515 ms reported delay. The parser records bounded numeric metadata and rejects the turn without persisting the free-text error. It continues to reject arbitrary pre-turn items. The Codex change only suppresses the unstable-feature announcement at its source.

The historical Codex event counts match this pre-turn warning. The historical Claude rejection is reproducible with a transient upstream response even when the client ultimately reports success. Neither closed record contains the original item kind or subtype, so these are local identifications rather than forensic proof about discarded streams. Thirty targeted tests passed, including privacy previews, unknown tools, and rejection of a successful-looking turn after a retry.
