# Replay the recovery critic trial

From a clean checkout, use a Python 3.11+ interpreter. The following Mac command uses only standard-library modules. It starts HERA through its console entry point, loads the saved claims, and prints the five arm results and minimized traces. An installed checkout also supports `hera recovery-critics examples/recovery_critics/replies`.

```sh
PYTHONPATH=src python3.12 -c 'from hera.cli import main; raise SystemExit(main())' recovery-critics examples/recovery_critics/replies
```

Run `shasum -a 256 -c examples/recovery_critics/freeze.sha256` at the repo root to verify the frozen model, exercise and protocol. Each case begins with a fresh invented coordinator. A replay slot covers one proposed event sequence. Only the final observable divergence is credited. See protocol.md for the predeclared scoring rules. The ledger in a trace belongs to the fixture. Import uses an immutable local reply per reviewer and recomputes findings, without writing synthetic events into the operational HERA ledger.

## Fresh collection for a separate trial

This trial is closed. To run a new collection explicitly, first verify subscription headroom and no paid overflow in the installed clients. Check the account is first-party and managed plugins or policies cannot add context. Use the same reviewed client versions or verify their isolation behavior again. The external Mac runner uses native subscription clients outside HERA. The only user prompt it can send is the hash-pinned public.txt. Each client runs in a separate temporary directory with environment variables allowlisted. HERA can replay imported claims entirely offline. No tool-enabled client is required for replay.

```sh
python3.12 examples/recovery_critics/collect_public.py claude /tmp/new-claude-trial
python3.12 examples/recovery_critics/collect_public.py codex /tmp/new-codex-trial
PYTHONPATH=src python3.12 -c 'from hera.cli import main; raise SystemExit(main())' recovery-critics /tmp/new-trial-replies --import-reply claude --source /tmp/new-claude-trial/reply.raw
```

Import a verified Codex reply the same way with the codex reviewer slot. Use a fresh directory per trial. Do not retry a failed arm in the same trial. A caller-supplied source is local data, never a prompt. The importer rejects malformed outer envelopes, stores only allowlisted fields and maps invalid entries to null. Concurrent identical imports are idempotent. Conflicting replacements are rejected.
