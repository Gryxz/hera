# Offline collection preflight

The inspection used installed Claude Code and Codex CLI help and version commands. Configuration files, credentials and inference were outside this pass.

| Requirement | Claude Code | Codex |
| --- | --- | --- |
| Request shape | Help documents print mode, JSON output and a response schema. The local export passes the frozen byte check. Effective system context and the provider request remain unobserved. | Help documents stdin, JSONL events and an output schema. The local export passes the same frozen byte check. Effective system context and the provider request remain unobserved. |
| Tools and additions | Help documents an empty built-in tool list and strict MCP config. Prior collector code requests connector disablement and safe mode. Managed settings and effective plugin, hook, and extension behavior remain unverified. | Prior collector code requests feature disables and inspects a prompt preview. The installed help documents feature overrides and a sandbox for model-generated commands. Effective tools, MCP, apps, plugins, hooks and extensions remain unverified. |
| Working directory and settings | Prior collector creates an external scratch cwd and requests empty setting sources. Help describes limits of safe mode and of bare mode. Effective file access and discovery remain unverified. | Help documents a working directory override, ephemeral mode and an option to skip user config. These options cover different surfaces. Effective settings isolation and file access remain unverified. |
| Subscription and egress | Prior collector checks first-party Pro status. Help says bare mode uses API-key authentication on the Anthropic route, so bare mode provides no subscription evidence. Current headroom, credential fallback, outbound destinations and payload remain unverified. | Help says ignoring user config still uses the Codex home for authentication. Prior collector checks ChatGPT login. Current headroom, credential fallback, outbound destinations and payload remain unverified. |
| Deterministic budget | Both providers use the frozen importer and scorer locally. Output size, malformed traces, duplicates, and the machine-transition cap are enforced there. | Same local enforcement. |

Run from the checkout root with an independently retained digest of the exact proposed route descriptor and an independently pinned evidence file.

```sh
PYTHONPATH=src python3 -m examples.document_handoff.preflight claude 2.1.332 neutral \
  --route-sha256 "$route_sha256" --evidence "$evidence_file" --evidence-sha256 "$evidence_sha256"
```

The route descriptor should identify the executable and version, invocation settings and model, isolation controls, authentication boundary, and allowed egress. Keep it local. The evidence binds its digest to the client, variant, exact export, freeze and policy. Each check field is the digest of an independently reviewed passing receipt. The caller supplies the evidence pin from the trusted verifier. The validator checks file identity and bindings. Trust in the receipt observations comes from that verifier. Evidence expires after 30 minutes. Synthetic success has a distinct status and a nonzero exit code. A real evidence match still requires separate authorization for a hosted submission.

**Next real-route step.** In a separately authorized session, run one instrumented synthetic preflight against the exact intended client version and route in an empty external directory. Use canaries to check denied file reads and absence of private context, inspect the effective outbound request and destinations, verify the subscription and no paid fallback using sanitized status, and pin the resulting receipts. If the route cannot expose evidence for a check, its eligibility stays blocked. Use the synthetic preflight payload for this check and reserve the frozen exercise for later collection.

All 18 focused tests passed. The original scorecard was byte-identical to the prior commit at SHA-256 `f913bc9dc1d9065efa781e6e8407aff48959b02fd997722c2297dc5fd2b92f7b`. Both provider arms remain uncollected.
