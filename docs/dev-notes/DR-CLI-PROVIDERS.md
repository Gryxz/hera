# DR-CLI-PROVIDERS: subscription-CLI fallback

Date: 2026-12-02. Status: **ACCEPTED IN PART (2026-12-02):** OD-2, OD-3, OD-5, OD-8 and OD-11 approved as recommended (D-CLI-2 in
`OWNER-DECISIONS-2026-12-02.md`); OD-1, OD-4, OD-6, OD-7, OD-9 and OD-10 still open. Audience: the owners, and the agents who implement
the tickets in section 13. This file is a decision record (sections 1 and 2) and a design (sections 3 to 13). It
contains no code.

Short refs: GW = `src/hera/privacy/gateway.py`; ORCH = `src/hera/agent/orchestrator.py`; BASE =
`src/hera/providers/base.py`; OD = owner decision in section 14. Line numbers are at integration tip
`claude/happy-maxwell-l62nng` (code unchanged since af2fe2f). Implementers re-check them at their own base.

---

## 1. Decision record

**What is already decided.** Owner decision D-CLI (`OWNER-DECISIONS-2026-12-02.md`) approves in principle: when no
local model and no API key is available, HERA may fall back to a vendor's official CLI run headless. Its limits:

1. official CLIs only;
2. no tools and no file access for the CLI;
3. the gateway still decides, scans and logs the exact bytes sent;
4. default deny for private repositories;
5. HERA never extracts, reads, stores or passes on an OAuth token;
6. it is a bounded exception to AGENTS.md hard rule 3, and the bounds are part of the decision.

**What this record proposes.** A `cli` provider kind that fills a new FALLBACK role for the implementer only. The
CLI runs in a jail with no network of its own. Its only way out is a CONNECT relay run by GW, with a fixed host
allow-list per vendor. Claude Code ships first. Codex and Kimi stay disabled until named blockers are cleared.

**What this record does not do.** It does not make the CLI as private or as auditable as an API provider. Section
9 lists what is lost. The owner is asked to accept that list, not to believe it away.

**How it was made.** Three competing designs (privacy-first, minimal, operator) were scored. Privacy-first won and
took grafts from the other two. Two adversarial reviews (security, feasibility) then attacked the result. Every
high and medium finding is either fixed in this text or answered in section 16, which also says where this record
disagrees with a finding and why.

**Superseded wording.** D-CLI names `DR-CLI-PROVIDERS.md (in progress)`. This file is that design. AGENTS.md asks
for questions in `CODEX-PROGRESS.md`, which does not exist at the tip. Owner questions go to section 14 here, to
`OWNER-DECISIONS-2026-12-02.md` once answered, and to "Questions (for the owner)" in `WORK-QUEUE.md`.

---

## 2. What the owner is asked to approve

### 2.1 Scope: who actually gets the fallback

Read this table first. It is narrower than the original request ("if local models aren't able to be used for some
reason").

| Situation at task start | v1 outcome |
|---|---|
| Public repository, API key configured and permitted | API provider, as today. The CLI is never used. |
| Public repository, no API key, local model configured and available | Local model, as today. |
| Public repository, no API key, local model not configured | **CLI fallback.** |
| Public repository, no API key, local model configured but unavailable at start (host state `failed` or `no_room`, or a health probe fails) | **CLI fallback** (start-of-task probe, section 4.2). |
| Public repository, local model fails part-way through a task | Stops as today (PROVIDER_ERROR, continuable). A one-time hop to the CLI is OD-6, off by default. |
| Personal or proprietary repository | **Blocked. Never the CLI.** The repository label has an empty content hash (ORCH:382), so no grant can permit a remote implementer. |
| Sensitive or unlisted repository | **Blocked.** Unlisted repositories are sensitive by default. |
| `HERA_GATEWAY=rust` | **Blocked**, refused before anything starts (OD-9). |
| macOS | **Not available** until SANDBOX-1 is fixed and P10 lands (OD-7). |
| Linux where user namespaces are blocked (stock Ubuntu AppArmor) | **Not available**: no bwrap, no fallback. Doctor says so. |

In short: v1 serves **public repositories on Linux, with no usable API key and no usable local model.** Private
repositories stay local-only by design. Opening them to the CLI would need a new kind of grant (OD-11), which this
record does not propose to build.

### 2.2 What approving means

1. **A second network client with its own key.** A vendor program holds a long-lived OAuth credential and opens TLS
   end to end with the vendor. GW opens every outbound socket for it, but cannot see inside the TLS. HERA logs "these
   exact bytes were handed to pinned program X" plus per-tunnel metadata, not "these bytes went on the wire" (OD-1).
2. **A second listener.** On Linux, a listening socket exists inside the jail's private network namespace, and only
   GW accepts on it. On macOS (later), a loopback listener with a per-run token (OD-7). Both amend hard rule 3 (OD-2).
3. **Residual leakage** (section 9.2): the CLI's own wrapper prompt, telemetry and feature-flag traffic to allowed
   hosts, requests the CLI makes on its own, and exfiltration to **any account** at an allowed vendor host by code
   that manages to run inside the jail.
4. **Terms risk accepted as unknown** (section 10): Claude only, one person's own login, personal use, with the
   possibility of account action by the vendor without notice (OD-8).
5. **A shadow budget** for a plan that has no per-call price, with its own caps or shared with real money (OD-5).
6. **Scope as in 2.1** (OD-11 for private repositories, OD-6 for the mid-task hop).

---

## 3. Principles

1. **The gateway decides.** Every CLI call goes through `Gateway.send` and the full remote path in `_decide`:
   labels, grants, never-leaving, scanners, size. `gate.py` is unchanged. No grant is widened.
2. **No network of its own.** The CLI runs in a jail that cannot open a socket to anything outside it. Every
   outbound connection is opened by GW, to a fixed allow-list, and logged.
3. **HERA never touches the credential.** The vendor's own login command writes it; HERA never opens, reads, copies,
   hashes, logs or sends it. HERA only stats the directory, mounts it and names it.
4. **The CLI is a model endpoint, not an agent.** Tools off, constant argv, prompt on stdin, one turn. HERA's own
   agent loop runs every tool, under HERA's tool policy.
5. **Refuse rather than degrade.** When a check cannot be made, the call does not happen.
6. **Honest accounting.** A call that may have spent quota is never recorded as free.
7. **No model in the verdict or privacy path.** The CLI serves the implementer role only. Hard rule 7 is untouched.
8. **Core stays standard library.** Every new module uses the stdlib only (`subprocess`, `socket`, `selectors`,
   `ssl` for nothing but parsing a ClientHello, `fcntl`, `struct`).

---

## 4. Fallback order and detection

### 4.1 Roles and order

- A new provider kind `cli` under `[providers.*]`, and a new role FALLBACK. A `cli` provider is never default, alt,
  strong or local. The registry refuses one named after a reserved role.
- Order for the implementer, decided at task start: DEFAULT (API key, if permitted for this repository), then LOCAL
  (if configured **and** available, 4.2), then FALLBACK (if permitted), then blocked.
- A FALLBACK implementer gets no alt and no strong rung from the CLI. If a strong API provider exists and is
  permitted, the ladder may still use it as today; that is an existing paid path, unchanged (OD-10 covers it).
- Only the implementer role uses the CLI. Diagnosis, verdict, review and privacy roles never do.

### 4.2 Start-of-task local availability probe

`compute_routing` today picks LOCAL whenever one is configured (ORCH:401-405). A configured but dead local model
therefore never reaches FALLBACK. v1 adds a deterministic probe before routing:

- Input: the modelhost state for the local provider (`failed`, `no_room`), or one health request to the local
  server on 127.0.0.1. No generation, no model output is read. modelhost.py still talks only to 127.0.0.1.
- Output: one boolean, `local_available`, passed into `compute_routing` as a new keyword with default `True`, so
  every existing caller and test keeps today's behaviour.
- If `local_available` is false and FALLBACK is permitted, `impl` is FALLBACK. Otherwise as today.
- A failure on the first implementer call with `HostUnavailable` or `HostStartError`, before any tool has run, is
  raised as a new `LocalUnavailable(ProviderError)` subclass. P9 (with OD-6) may treat it as "unavailable at start";
  v1 does not re-route on it. `policy.py` stays pure.
- The probe result and the reason are printed in the route line (section 11).

### 4.3 Private repositories

- Personal and proprietary: never. `_permitted` builds the repository label with content hash `""`
  (ORCH:381-384), and `gate._for_label` grants nothing for an empty hash. Per send, only an exact-hash grant naming
  `cli:<name>` could pass, and the task never reaches a send because routing already blocked it.
- Sensitive or unlisted: never without a `declassified` grant.
- A grant naming `default` never covers `cli:*`.
- The blocked message names `cli:<name>` and suggests the local model or an API key.
- Opening private repositories is OD-11. Recommendation: not now.

### 4.4 Detection of the CLI

- `hera cli add <vendor>` finds the binary, resolves symlinks, and hashes it. **It never runs the binary.** The
  version is read from the install path when the vendor's layout puts it there (for Claude's native installer, the
  `versions/<ver>` file name), else shown as `unknown` until `hera cli check` reports it from inside the jail.
- `hera cli approve <name>` copies the verified file into `HERA_HOME/cli/<name>/bin/` (dir 0700, file 0500,
  byte-identical, unmodified), records its sha256 in `hera.toml`, and from then on only the copy is used. This
  closes the time-of-check gap between hashing and exec, and stops the owner's own interactive `claude update`
  from moving or pruning the file HERA runs.
- The copy is re-hashed before each run. A mismatch makes the provider absent until re-approval.
- Only a single native executable (ELF on Linux, Mach-O on macOS) is accepted, never a script. The loader and
  shared libraries it needs are read from its ELF headers with stdlib `struct` (no `ldd`, no execution) at approve
  time and pinned by path.

### 4.5 Registry: when the provider is absent

The registry returns an absent reason (never containing a value) when any of these hold:

- the vendor profile is unknown or disabled (Codex and Kimi in v1);
- the approved copy is missing, not 0500, or its hash does not match `binary_sha256`;
- the tier is `local` or `strong`, or its shadow price is zero;
- `key_env`, `url`, `extra_headers` or `local` is set on a `cli` provider;
- the provider name is a reserved role name;
- the sandbox mechanism is `none`, or is sandbox-exec before P10;
- bwrap cannot create a user and network namespace on this machine;
- the credential store is missing, not 0700, or holds a refused name (section 7.3);
- `HERA_GATEWAY=rust`;
- the binary hash is marked non-conformant, or the CLI is in cooldown or needs sign-in.

---

## 5. Per-CLI invocation

### 5.1 Claude Code (enabled first)

The prompt goes on stdin. The argv is constant and carries no task data:

```
<approved copy> -p --output-format json --model <model> --tools "" --disallowedTools "mcp__*"
  --strict-mcp-config --setting-sources user --settings {"disableAllHooks":true}
  --disable-slash-commands --permission-mode dontAsk --max-turns 1 --no-session-persistence
  --system-prompt <fixed constant>
```

- Add `--permission-prompts none` at version 2.1.259 or later.
- P8 tests whether `--setting-sources ""` (no settings source at all) keeps OAuth working. If it does, it replaces
  `user`. Either way the config directory the CLI sees is empty except for the credential (section 7.2), so no
  `settings.json`, plugins, skills, commands or agents can load.
- Never `--bare` (it turns off OAuth), never `--resume`, never `--dangerously-skip-permissions`.
- `--json-schema` is not used in v1. Structured output in `-p` is retried by the CLI (result subtype
  `error_max_structured_output_retries`), which conflicts with one turn and with no tools. P8 may test it; if it
  adds no callable tool and no extra request, it can replace the text contract.
- `<model>` matches `^[A-Za-z0-9._:-]{1,64}$`.

Environment, built from empty (complete list; nothing inherited):

| Variable | Value | Why |
|---|---|---|
| `PATH` | `/nonexistent` | No shell or tool is in the mount view anyway. |
| `HOME`, `TMPDIR` | the jail tmp | Nothing of the real home is visible. |
| `LANG`, `LC_ALL` | `C.UTF-8` | |
| `CLAUDE_CONFIG_DIR` | the jail config dir (7.2) | |
| `HTTPS_PROXY`, `https_proxy` | `http://127.0.0.1:<P>` | The only route out. |
| `NO_PROXY`, `no_proxy` | empty | |
| `SSL_CERT_FILE`, `NODE_EXTRA_CA_CERTS` | the one CA bundle file | Plain trust; no interception CA. |
| `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC`, `DISABLE_AUTOUPDATER`, `DISABLE_TELEMETRY`, `DISABLE_ERROR_REPORTING` | `1` | Noise reduction, not a guarantee. |
| `CLAUDE_CODE_DISABLE_CLAUDE_MDS`, `CLAUDE_CODE_DISABLE_AUTO_MEMORY`, `CLAUDE_CODE_SKIP_PROMPT_HISTORY`, `CLAUDE_CODE_DISABLE_BACKGROUND_TASKS` | `1` | |
| `ENABLE_CLAUDEAI_MCP_SERVERS` | `false` | claude.ai connectors are on by default for subscription logins. |
| `CLAUDE_CODE_DISABLE_ARTIFACT` | `1` | |
| `CLAUDE_CODE_MAX_RETRIES` | `0` | Every resend goes back through HERA's loop and gets its own handoff row. |
| `CLAUDE_CODE_MAX_OUTPUT_TOKENS` | the call's `max_tokens` | Per call; the only variable part. Argv stays constant. |

Variable names marked in section 15 are confirmed at the pinned version in P8. No `ANTHROPIC_*` variable, no
`CLAUDE_CODE_OAUTH_TOKEN`, no `apiKeyHelper` is ever set.

**Stdin protocol `hera-cli-1`.** One fixed header line, then one JSON document:
`{"protocol":"hera-cli-1","tools":[...],"messages":[...]}`. JSON escaping keeps `_check_body`/`_body_contains`
working (BASE:202-203, 366-383).

**Reply contract.** The CLI's JSON `result` must be exactly one JSON object `{"text": str, "tool_calls": [{"id",
"name", "arguments"}]}` and nothing else: no leading or trailing text, no second object, no fenced block. Ids must
match `_ID_OK`; `arguments` must be an object; names must be in the tool list HERA sent. Anything else is a
`provider_error` with a fixed message. This keeps a JSON snippet quoted from repository text from becoming a HERA
tool call. HERA's tool policy still applies to every call.

**Result mapping.**

- Exit 0, `is_error` false, reply valid: status 200, body is stdout.
- `is_error` true or non-zero exit: classified by the table below. Vendor text never reaches an exception message,
  log, ledger row or the terminal.
- Deadline: transport error, `may_have_arrived=True`, so BASE records the estimate.
- Stderr is drained and discarded.

| Kind | Signal | Outcome |
|---|---|---|
| `usage_limit` | `You've hit your` / `You’ve hit your`, `Credit balance is too low`, `budget_exhausted`, `rate_limit_event.status == "rejected"` | Cooldown set; attempt ends through the existing budget path (8.4). No resend, no escalation. |
| `auth` | `Not logged in`, `authentication_failed`, `OAuth session expired` | `sign-in needed` set; same path as `usage_limit`. |
| `rate_limit` | 429 throttle, `temporarily limiting requests` | ordinary provider error |
| `context_length` | `prompt_too_long` | as for API providers (out_of_turns) |
| `cli_nonconformant` | a post-spawn tripwire (6.6) | estimate recorded, provider error, no resend |
| `timeout`, `provider_error` | everything else | as today |

### 5.2 Codex CLI (disabled)

- Blocker: `codex exec` has no switch that removes all tools. Its read-only sandbox can read the whole disk. The
  outer jail would contain that, but D-CLI says "no tools", and a model that can run a shell inside the jail is
  exactly the code-execution risk in 9.2.
- Enable only after a verified configuration with no tools (P13), and after a person reads the OpenAI terms.
- The wizard recommends an OpenAI API key through the existing `openai_compat` kind first.

### 5.3 Kimi Code CLI (disabled)

- Blockers: no documented stdin or file prompt path (argv would put the prompt in `ps` and hit argv limits); `-p`
  auto-approves tools unless an isolated `config.toml` disables them; every `-p` run saves a session; token usage
  in output is undocumented.
- The npm install is a Node script. The single-native-file rule refuses it. P12 must find a native build or come
  back to the owner with a separate rule for script installs. Until then, Kimi is not available at all; this
  narrows the original request and is stated in OD-8.
- The wizard recommends a Moonshot API key through the existing kinds first.

### 5.4 Gemini CLI

Out of scope. Not named in the request.

---

## 6. Privacy and network containment

### 6.1 Gateway branch

- `CliProvider.complete` calls `gateway.send("cli:<name>", ...)`. `BaseProvider.complete` is unchanged. There is no
  third gateway entry point; `send` and `send_tool` stay the only ones (DR-RUST-2 section 4.2).
- `Destination` gains a `cli: CliEndpoint | None` field. `CliEndpoint` carries, as data: the approved copy path and
  hash, the pinned library paths, the vendor's host allow-list, the call caps, the timeout, and the jail paths.
  privacy/ may not import `hera.config`, `hera.ledger` or `hera.providers` (`tests/test_authority_isolation.py`),
  so everything it needs arrives on the Destination.
- A `cli` Destination's URL is the sentinel `https://cli.invalid/<name>`. `.invalid` never resolves. It passes the
  http(s) check at GW:888-889 without loosening it. `add_destination` refuses a `cli` Destination with any other
  URL, with `local=True`, with headers, or with a worker or tool endpoint; and refuses the `cli:` name prefix
  unless `cli` is set.
- `_post` tests `dest.cli` **first**, before the worker branch and before urllib. Without `record`/`refuse`
  callbacks nothing is sent. `send` writes the CLI's rows through those callbacks only, like the worker path
  (GW:704-715), so a call never gets a second default row.
- Any transport selector (DR-RUST-2 `auto`) must route `dest.cli` to Python, and the Rust client must refuse a
  `cli` Destination. Under `HERA_GATEWAY=rust` a CLI send is refused before anything starts, as under D-PROXY.
- A test proves the urllib path is never reached for a `cli` Destination, including when the branch is missing.

### 6.2 Jail (Linux, bwrap)

New builder in a new module `src/hera/privacy/vendorcli.py`. `sandbox.run`, `_bwrap_command` and `_sbpl_profile` are
not touched and not reused for the mount view.

- `--unshare-all`, `--die-with-parent`, `--new-session`, never `--share-net`. Never run under mechanism `none`.
- **Mount view for the CLI, complete list:** the approved copy (read-only); its ELF loader and pinned libraries
  (read-only, file binds); one CA bundle file (read-only); `/proc` and a minimal `/dev` (`null`, `zero`,
  `urandom`); a tmpfs for HOME and TMPDIR; the jail config directory (7.2). Nothing else. No `/usr`, `/bin`,
  `/sbin`, `/lib` directory binds, no `/etc` (only the CA file), no shell, no Python, no `curl`, no repository, no
  HERA_HOME except the credential binds in 7.2.
- Empty cwd. Environment from 5.1 only.
- Limits: `RLIMIT_CORE=0` (a host-side core handler would otherwise write the token and the prompt), CPU seconds,
  `RLIMIT_NPROC`, `RLIMIT_FSIZE`, a wall-clock deadline with process-group kill. **No `RLIMIT_AS`:** Bun- and
  V8-based programs reserve large address space and abort under 2 GB. This is a new jail, not a change to
  `sandbox.run`, whose limits stay as they are. Memory is bounded by a cgroup when `systemd-run --user` is
  available (P2 checks), else by the deadline only, and doctor says which.
- One call at a time per provider (an `fcntl.flock` on a lock file in `HERA_HOME/cli/<name>/`).
- `sandbox._default_deny` gains `hera_home()/cli`, so no `sandbox.run` candidate can read the store or the copy.
  This is a tightening.

### 6.3 Relay: the only way out

The network namespace of the jail has only its own loopback. The relay works without any listener on the host:

1. A small launch step inside the jail binds `127.0.0.1:<P>` in the jail's namespace, listens, sends that one
   listening socket to GW over an inherited socketpair (SCM_RIGHTS), closes the socketpair, and then starts the
   CLI.
2. GW accepts connections on that socket from the host side. A socket keeps the namespace it was created in, so
   accepted connections come from inside the jail only.
3. For each connection GW reads one `CONNECT host:443` line and checks the host against the exact allow-list
   (port 443 only). It resolves the name itself, requires every address to be global (`_checked_address`), reads
   the TLS ClientHello, and requires its SNI to equal the CONNECT host. A ClientHello split across segments is
   buffered up to a cap; anything unparsable fails closed. ECH would hide the inner SNI; the outer SNI is checked
   and the residual is noted in 9.2.
4. GW opens the outbound socket, replies `200`, and splices bytes in both directions with counters. With
   `HERA_HTTPS_PROXY` set, GW chains the tunnel through it (D-PROXY rule).
5. A CONNECT to any other host gets `403` and a blocked tunnel row. **The run continues**; the call fails only if
   the CLI's own result fails. Refused tunnels are counted for the tripwire in 6.6.

**The launch step must not stay visible to the CLI.** P4 starts with a spike and picks one of:

- (a) nested bwrap: an outer jail (network namespace, the launch helper) runs the inner bwrap without
  `--unshare-net`, so the CLI shares the namespace but gets the mount view of 6.2;
- (b) a static helper from the Rust workspace (`hera-gateway cli-listen`), the only extra file in the view, which
  can only bind, send one fd, and exec. No interpreter.

Python in the CLI's view is not acceptable. Acceptance: from inside the jail the fake CLI finds no `/bin/sh`, no
`python*`, no `curl`, and a direct TCP connect to anything fails.

**Fd checks.** GW accepts exactly one fd, once, per run. It checks `S_ISSOCK`, `AF_INET`, `SOCK_STREAM`, listening,
and sockname `127.0.0.1:<P>`. `MSG_CTRUNC` or a second fd is a refusal; extra fds are closed. The socketpair is
created `CLOEXEC`; only the launch step's end is passed, and it is closed before the CLI starts.

**One thread.** `_run_cli` is synchronous. One `selectors` loop in the calling thread handles the stdin write,
stdout, the listening socket, and every tunnel. No broker thread, so the translog keeps its single sqlite
connection (GW:595) and `translog.append`'s `BEGIN IMMEDIATE` (translog.py:35).

**Allow-list.** A code constant in the vendor profile, from the vendor's documented host table, with the doc
date. For Claude: `api.anthropic.com` (model calls, also feature flags and telemetry) and `platform.claude.com`
(OAuth exchange, refresh, revocation for claude.ai accounts). `hera cli check` reports observed hosts and refused
hosts. It never widens the list. A new host needs a code change and a review.

### 6.4 Transmission log

No schema change. Three kinds of row:

| Row | Destination | When | Content |
|---|---|---|---|
| Handoff | `cli:<name>` | Before the first stdin byte | SHA-256 and length of the exact stdin bytes; reason `transport: cli-python; bin <sha12>; jail bwrap`; decision `sent` |
| Tunnel open or refusal | `cli:<name>#tunnel` | At each CONNECT | Host, decision `sent` or `blocked`, reason |
| Tunnel close | `cli:<name>#tunnel` | At close | Bytes up and down |

- A `cli:*` handoff row means "these exact bytes were handed to pinned program X". It does not mean "these bytes
  went on the wire" (OD-1).
- The `#tunnel` suffix keeps the UI's sent and blocked counts (`ui/views.py:29-30`) and the call caps from counting
  tunnels as calls.
- A blocked decision before spawn writes one blocked handoff row and spawns nothing.

### 6.5 Response handling

- Stdout is capped. It passes the same response scanners as any provider's response.
- A vendor-token tripwire matches only the vendor's own credential formats in stdout (for Claude, the documented
  OAuth and API key prefixes). It does not use the generic secrets scanner, which public repositories with example
  keys would trip.
- On a match, the reply is discarded and the call ends as `cli_nonconformant` for this call only.

### 6.6 Tripwires

All tripwires discard the reply and write a blocked row. They differ in what they mark.

| Tripwire | Can content cause it? | Effect |
|---|---|---|
| A tool event or `permission_denials` in the CLI's output | No (tools are off) | Call fails; binary hash marked non-conformant |
| More than 8 tunnels in one call | No | Call fails; marked non-conformant |
| More than 4 refused tunnels in one call | No | Call fails; marked non-conformant |
| Upload bytes over `2.5 × len(stdin) + 512 KiB` | Partly (escaping) | Call fails; marked non-conformant after 3 trips in 24 hours |
| Vendor-token pattern in stdout | Yes (injection) | Call fails; nothing marked |

- A post-spawn tripwire returns `sent=True, transport_error=True, may_have_arrived=True` with reason
  `cli conformance: <kind>`. BASE then records the estimate (the call may have spent quota), and the provider's
  `_error_for` hook raises `ProviderError(kind="cli_nonconformant")`, which the loop never resends.
- `ProviderBlocked` is used only for refusals made before the spawn. A post-spawn trip is never reported as a
  privacy block (which would also send the ladder to LOCAL as "privacy refused a send").
- Clearing a mark needs `hera cli check`, which spends quota and says so first.
- The mark lives in a JSON state file, which a person can delete. Doctor and the registry also look for tripwire
  rows for that hash in the translog and report a mismatch.

---

## 7. Secret management

### 7.1 What HERA holds

| Item | Where | Secret? | HERA reads it? |
|---|---|---|---|
| Vendor OAuth credential | `HERA_HOME/cli/<name>/store/` (0700), written by the vendor's login | yes | **never** (stat, bind, name only) |
| Approved binary copy | `HERA_HOME/cli/<name>/bin/` (0500) | no | hashes it |
| Pin | `binary_sha256` in `hera.toml` | no | yes |
| State | `HERA_HOME/state/cli-state.json`: cooldown, sign-in needed, non-conformant hashes, `last_ok`, sign-in end date | no | yes |

- Nothing secret is written to `hera.toml`, the ledger, the translog, the events log or the terminal.
- No `setup-token`, `CLAUDE_CODE_OAUTH_TOKEN`, `CODEX_ACCESS_TOKEN` or `apiKeyHelper` route. HERA never stores a
  token, so it cannot "collect, store or intermediate" one.
- The child environment is built from empty; no `*_API_KEY`, `*_TOKEN` or proxy credential is inherited. A test
  plants sentinel variables and asserts they are absent in the child.
- No secret and no prompt on argv.
- Core dumps are off in the jail (6.2).
- `sandbox._default_deny` covers `HERA_HOME/cli` (6.2).
- Any HERA command that copies or archives `HERA_HOME` must skip `cli/`. P2 greps for such commands and adds a test.

### 7.2 What the CLI sees of the store

The store is a vendor config directory as well as a credential store. A `settings.json` there can set `env`
(including a base URL), `apiKeyHelper`, `statusLine` and other commands, plugins and permissions. So the CLI never
sees the store directory itself:

- Inside the jail, `CLAUDE_CONFIG_DIR` is a fresh tmpfs.
- Only the credential file (and the account file, if P8 shows the CLI needs it) is bound from the store into that
  tmpfs, read-write, so a token refresh can be written back.
- Everything else the CLI writes there (debug logs, caches, todos, projects, history) lands on the tmpfs and is gone
  when the jail exits. No task content stays in the vendor store.
- If P8 shows that refresh write-back fails on a single-file bind (an atomic rename across a bind mount), the
  fallback is to bind the store directory and mount tmpfs over every known content subdirectory. Then the name
  sweep in 7.3 runs after every run, and a new unknown name marks the provider absent until the owner looks.

### 7.3 Name sweep (no file is opened)

Before each run, HERA lists the store directory by name only. It refuses to run if any name is outside the
vendor profile's allow-list (credential file, account file, lock files), and in particular if `settings.json`,
`settings.local.json`, `CLAUDE.md`, `plugins/`, `skills/`, `commands/` or `agents/` exists. The doctor line names
the refused entry. HERA never deletes anything in the store.

### 7.4 Sign-in

- `hera cli login <name>` prints the vendor's own command, for example
  `CLAUDE_CONFIG_DIR=~/.hera/cli/<name>/store <binary> auth login`, and never runs it.
- It also prints: "Use this directory only for this login. Do not run the CLI interactively with it."
- `hera cli revoke <name>` removes the pin and the copy and prints the vendor's logout command.
- One person's own login per installation. No pooling, no rotation.

### 7.5 API keys (separate, optional)

The request also asked for proper secret management of API keys. Today keys come from `key_env`. P15 adds an
optional `key_ref` through a `SecretSource` Protocol in `src/hera/interfaces.py`, with stdlib backends that call
`security` (macOS) or `secret-tool` (Linux), aligned with DR-RUST-2 phase 2. It is independent of the CLI path.

---

## 8. Budget and usage limits

### 8.1 Why a shadow price

A subscription has no per-call price, but an unlimited fallback is not acceptable under hard rule 1. Each call is
priced at the model's API list price as a shadow cost. The tier must have a non-zero price; `$0` is refused.
Reported usage is recorded when present, else the estimate, never zero.

### 8.2 The real numbers (from the feasibility review)

| Input | Value |
|---|---|
| Agent loop | `max_turns=30`, `max_tokens=4096` (loop.py:163); each turn is one CLI call |
| Shadow cost per call at Sonnet list price | about $0.10 to $0.15, growing with the input |
| One long task | about $3 to $5 shadow |
| Current real-money caps | `per_task_usd=3.0`, `per_day_usd=4.0`, `per_month_usd=45.0` (config.py:10-12) |

With shared caps, the fallback stops near turn 20 to 30 of the first task and uses up the real-money day. A
20-calls-per-hour cap would stop any task over 20 turns.

### 8.3 Proposed caps (OD-5)

- **Separate cap set** `[budget.subscription]`: `per_task_usd = 10`, `per_day_usd = 30` (shadow). Rows with tier
  `subscription` are checked against this set and excluded from the real-money day and month sums in
  `Ledger.check`/`_held_since` (ledger.py:195-246). This is a new cap set for a new kind of spend, not a change to
  how real money is capped. No schema change: `model_calls` already has `tier` and `destination`.
- Reports label shadow rows `shadow` and never add them to real-money totals.
- **Call caps** in the vendor profile defaults, overridable lower in config: `max_calls_per_hour = 90`,
  `max_calls_per_day = 300`. Counted by GW **inside the per-provider flock** from the translog handoff rows for
  `cli:<name>` (written before stdin), not from `model_calls`. So a call that fails after spending quota is still
  counted, and two processes cannot both pass at the limit.
- If the owner prefers shared caps, the fallback is limited to small tasks, and that is accepted explicitly.

### 8.4 Usage limits and sign-in

- No retry, no rotation, no pooling.
- `usage_limit` sets a cooldown in the state file; `auth` sets "sign-in needed".
- Before spawning, `CliProvider` checks both and refuses without spawning.
- After a spawn, either kind ends the attempt by raising the ledger's `BudgetExceeded` with cap name
  `subscription-usage-limit:<name>` or `subscription-sign-in:<name>`. The loop maps this to `budget_censored`
  (loop.py:204-206) and the ladder stops as BUDGET_CENSORED (policy.py:195), which is continuable
  (ORCH:88). It never advances to a fresh candidate on the same exhausted CLI, and never escalates to paid strong.
- A vendor refusal served no tokens, so nothing is recorded in the ledger, as for an API non-2xx today. The handoff
  row still counts against the call caps.
- The next run skips that CLI until the cooldown ends or `hera cli check` passes.

---

## 9. Guarantees kept and lost

### 9.1 Kept

- The gate is unchanged; `cli:*` is never local; no grant is widened.
- Labels, grants, never-leaving, scanners and size checks run on every CLI send, before any process starts.
- The exact stdin bytes are hashed and logged before they are handed over.
- Every outbound socket is opened by GW, to an exact allow-list, with resolution, global-address and SNI checks,
  and logged per tunnel.
- The CLI sees no repository, no real home, no HERA_HOME except its credential, and no shell or interpreter.
- No tools in the CLI; HERA's own loop runs every tool under its own policy.
- HERA never reads the credential. No TLS interception.
- Budget caps apply, with a non-zero shadow price.
- Private repositories are never sent.

### 9.2 Lost (the residual the owner accepts)

HERA cannot see or log:

1. the wrapper prompt and environment block the CLI adds around HERA's bytes;
2. how many requests the CLI makes per call (retries are off, but a "continue the cut-off response" request,
   feature-flag fetches and other side calls can still happen);
3. telemetry and feature-flag traffic to `api.anthropic.com`, which carries model calls too and so cannot be
   refused by host;
4. anything inside TLS, including which account a request authenticates as;
5. the inner SNI if a future CLI uses ECH.

And:

6. **Same-vendor exfiltration.** Any code that runs inside the jail can reach `api.anthropic.com` through the relay
   with any credential, including one supplied by prompt injection, and upload whatever the jail can see: the prompt
   and the OAuth credential. The mount view (no shell, no interpreter), tools off, the name sweep and the pin make
   code execution unlikely; they do not make it impossible. A vendor regression that re-enables a tool is the
   likeliest path. The tool tripwire fires after the reply, which is after such a tool ran.
7. The bytes counted by the tunnels are an upper bound check, not proof of content.
8. Vendor flags only reduce noise. Privacy rests on the jail, the relay's allow-list and the pin.

Today's tests would pass a bare `subprocess.run(["claude", "-p"])` in providers/. P2 to P5 add tests that pin the new
boundary (section 12).

---

## 10. Vendor terms

Checked 2026-12-02. The Anthropic page changed four times in 2026; re-check at each release and record the date
next to the profile.

**Anthropic.** The legal page permits "an end user ... signing in to the unmodified Claude Code binary with their own
Claude subscription", and the support article says `claude -p` draws from subscription limits. It also says
advertised limits "assume ordinary, individual usage of Claude Code and the Agent SDK", forbids routing requests
through plan credentials "on behalf of their users", and reserves enforcement "without prior notice". Driving
`claude -p` with its system prompt replaced and tools off, as the model endpoint of another agent loop at up to 30
calls per task, is a **gray zone**. This record does not claim compliance. It claims only:

- the binary is unmodified (a byte-identical copy, hash-checked);
- sign-in goes through Anthropic's own flow, by the account holder;
- HERA never collects, stores or intermediates the token;
- one person's own subscription, for that person's own use;
- no pooling, rotation or limit evasion.

If HERA is ever given to anyone beyond its owners, the "offer Claude Code in products" conditions apply, and this
fallback must be re-decided.

**OpenAI and Moonshot.** Only search snippets were seen. A person must read the pages before P12 or P13. Kimi treats
a faked client identity as a violation; HERA never sets a User-Agent for a CLI.

---

## 11. Member experience

Commands, in a new module `src/hera/vendor_cmd.py`, registered in the `cli.py` dict dispatch (D-DISPATCH):

| Command | What it does |
|---|---|
| `hera cli add <vendor>` | Finds the binary, resolves symlinks, prints path, hash and the version from the path. Never runs it. Writes the config snippet. |
| `hera cli login <name>` | Prints the vendor's login command and the "only for this login" warning. Never runs it. |
| `hera cli approve <name>` | Shows the approval screen (below). The owner types the first 8 hash characters. Copies the binary and writes `binary_sha256`. |
| `hera cli check <name>` | States the quota cost first. One public canary call through the full path, plus one prompt that asks for a tool call (asserts no tool event and no denial). Prints the version, allowed and refused hosts, and tripwire results. Clears the non-conformant mark on success. |
| `hera cli which [--repo ID]` | Dry run of the routing decision and the local probe. No network, no spawn. |
| `hera cli revoke <name>` | Removes the pin and the copy; prints the vendor's logout command. |

**Approval screen** lists: program, path and hash; where the sign-in lives and that HERA never reads it; tools off;
the host allow-list and its doc date; the repository classes served (public only); the shadow cost and call caps;
the section 9.2 list; one person per subscription; the terms-checked date and the gray-zone note.

**Route line**, printed once per run that uses the fallback:
`route: impl = cli:fallback (subscription, Claude Code <ver>) - no API key; local: <not configured|unavailable: reason>`.

**Doctor** adds `check_cli_providers`: hash match, jail mechanism and whether user namespaces work, cgroup memory
bound or not, store mode and name sweep, cooldown and sign-in state, calls this hour and today, the sign-in end
date, the terms-checked date, and a stock-Ubuntu AppArmor hint when bwrap fails. Offline, stat only, never spawns a
CLI with network. Doctor's `check_provider` (doctor.py:386-401) stops telling a `cli` provider to add `key_env`.

**`hera providers check`** (providers/check.py) skips `cli` providers with a line pointing to `hera cli check`, so it
never spends quota with its three tool probes.

**Wizard** never adds a `cli` provider silently. It recommends an API key through the existing kinds first, and
offers the CLI only after the owner chooses it.

---

## 12. Tests

All new files. No existing test file is edited. Tests use `tmp_path`, the `conn` fixture and a fake CLI fixture.
No test calls a vendor.

| Boundary | Test |
|---|---|
| Static isolation | `tests/test_cli_isolation.py` (AST): no `subprocess`, `os.exec*`, `os.spawn*`, `pty` in `providers/` or `agent/`; only GW imports `vendorcli`; no `open` under `cli_dir`; no vendor binary name literal outside the vendor profile. |
| Jail | Planted `CLAUDE.md`, real HOME and the HERA_HOME db are unreadable; no `/bin/sh`, `python*`, `curl`; direct TCP connect fails; `RLIMIT_CORE == 0`; argv has `--unshare-all` and no `--share-net`; sentinel key variables absent; a `sandbox.run` candidate cannot read `HERA_HOME/cli`; the fake CLI starts under the real limits. |
| Store | Stray files the fake CLI writes into its config dir are gone after the run; a planted `settings.json` in the store refuses the run; nothing in the store is opened (audit hook). |
| Gateway | `payload_hash` equals the sha256 the fake CLI read; personal content without a grant, sensitive content, a scanner hit and hidden-check bytes each give one blocked row and zero spawns; a grant for `default` does not cover `cli:x`; `send_tool` refuses; urllib is never reached; a non-sentinel URL is refused; exactly one handoff row per call. |
| Relay | Non-allowed CONNECT gives 403 and a blocked tunnel row, and the run continues; allowed CONNECT gives open and close rows with bytes; non-global address and SNI mismatch refused; split ClientHello handled; a second fd or a non-socket fd refused; upload cap kills the run; a CLI that ignores the proxy has no route; `translog.verify` passes with concurrent model and CLI sends. |
| Provider | A stderr sentinel and a stdout sentinel are absent from the exception, translog, ledger and capsys; usage-limit fixtures (both apostrophes) set a cooldown and end as BUDGET_CENSORED without a second spawn; a tripwire records an estimate with usd > 0; a reply with text around the JSON is refused. |
| Routing | A `cli` provider is never default, alt, strong or local; a proprietary repository is blocked; `local_available=False` routes to FALLBACK for a public repository; default `True` changes nothing; doctor spawns nothing with network. |
| Budget | Shadow rows count against `[budget.subscription]` and not against the real-money day; call caps counted from handoff rows. |

Every acceptance run also includes `tests/test_network_isolation.py tests/test_authority_isolation.py
tests/test_sandbox.py`. `tests/test_continue.py` has 2 known failures at the tip (WORK-QUEUE A1:
`test_a_provider_error_stop_continues_from_the_next_rung`, `test_a_crash_right_after_the_continued_event_resumes`).
Acceptance that includes it means "no failures beyond those two, by name", until A1 is resolved.

---

## 13. Tickets

Common rules: branch from the integration tip after the current merge workflow finishes; never push to `main`; no
existing test file edited; command prefix `.venv/bin/python -m pytest -q -p no:cacheprovider`.

| Id | Scope | Owned files | Depends on | Acceptance |
|---|---|---|---|---|
| P0 | This DR. After the answers: OD rows in `OWNER-DECISIONS-2026-12-02.md`, questions in `WORK-QUEUE.md`, the AGENTS.md exception text (OD-2), the DR-RUST-2 dated note (OD-9). | `docs/dev-notes/DR-CLI-PROVIDERS.md`, `OWNER-DECISIONS-2026-12-02.md`, `WORK-QUEUE.md`, `AGENTS.md`, `DR-RUST-2.md` | owner | docs review |
| P1 | Kind `cli`, keys, `ProviderSpec` fields, `paths.cli_dir`, state-file helper, static registry validation (provider absent as "not available in this version"). | `src/hera/config.py`, `src/hera/paths.py`, `src/hera/providers/registry.py`, new `src/hera/providers/cli_state.py`, `config/hera.example.toml`, new `tests/test_cli_config.py` | none | `tests/test_cli_config.py tests/test_config*.py` |
| P2 | Jail and runner with no network: mount view from 6.2, ELF library pinning, approved-copy re-hash, env builder, limits (core 0, no AS, cgroup if present), flock, stdin, capped stdout, discarded stderr, deadline and group kill, refusal of `none`, config tmpfs and credential binds (7.2), name sweep (7.3), `_default_deny` tightening, HERA_HOME archive check. | new `src/hera/privacy/vendorcli.py`, `src/hera/sandbox.py` (deny list only), new `tests/test_cli_jail.py`, new `tests/fixtures/fake_cli*` | P1 | `tests/test_cli_jail.py` per section 12 |
| P3 | Gateway branch: `CliEndpoint`, `Destination.cli`, sentinel URL, `add_destination` checks, `_post` dispatch first, `_run_cli`, handoff row, response scanning, vendor-token tripwire, call caps from translog inside the flock, result mapping. | `src/hera/privacy/gateway.py`, new `tests/test_gateway_cli.py` | P2 | `tests/test_gateway_cli.py` per section 12 |
| P4 | Relay. Starts with a spike: listening-socket handoff under bwrap, and the choice between nested bwrap and a static helper (6.3). Then the selectors loop, allow-list, resolution, SNI, splice counters, tunnel rows, caps, refused-tunnel continuation, fd checks, `HERA_HTTPS_PROXY` chaining, refusal under `rust`. | `src/hera/privacy/gateway.py`, `src/hera/privacy/vendorcli.py`, new `tests/test_gateway_cli_relay.py`; the helper crate only if (b) is chosen | P3, OD-2, OD-3 | `tests/test_gateway_cli_relay.py` per section 12 |
| P5 | `CliProvider`; vendor profiles as data (Claude enabled; Codex and Kimi disabled with `unverified` lists and `checked="2026-12-02"`); `hera-cli-1`; strict reply parser; classifier; the `_error_for` hook in BASE (pure refactor; replaces the `_error_message` path for CLI); `cli_nonconformant` no-resend; usage-limit and auth via `BudgetExceeded`; cooldown pre-check; `LocalUnavailable` subclass; registry build. | new `src/hera/providers/cli.py`, `src/hera/providers/base.py`, `src/hera/providers/registry.py`, `src/hera/agent/loop.py`, new `tests/test_cli_provider.py`, new `tests/test_cli_isolation.py` | P3 | `tests/test_cli_provider.py tests/test_cli_isolation.py tests/test_providers*.py tests/test_ledger*.py` |
| P6 | Routing and UX: FALLBACK role, start-of-task local probe and `local_available`, route line, exit-2 checks, `hera cli` commands, doctor, `providers check` skip, wizard option. | `src/hera/agent/orchestrator.py`, `src/hera/cli.py`, new `src/hera/vendor_cmd.py`, `src/hera/doctor.py`, `src/hera/providers/check.py`, `src/hera/setup_wizard.py`, new `tests/test_cli_fallback_routing.py`, new `tests/test_cli_commands.py` | P5 | those files plus `tests/test_doctor*.py tests/test_setup_wizard.py tests/test_continue.py` (2 known A1 failures only) |
| P7 | Subscription cap set: `[budget.subscription]`, the `Ledger.check` branch, exclusion from real-money sums, `shadow` labels in reports. | `src/hera/config.py`, `src/hera/ledger.py`, report views, new `tests/test_cli_budget.py` | P5, OD-5 | `tests/test_cli_budget.py tests/test_ledger*.py tests/test_config*.py` |
| P8 | Live acceptance on Linux by the owner: `hera cli add/login/approve/check`. Settle the P8 items in section 15. Record observed hosts (they confirm, never widen, the list) and set `exercised`. Then the full suite. | `src/hera/providers/cli.py` (profile data), docs | P4, P6, P7, OD-1, OD-4, OD-5, OD-8, OD-10 | `hera cli check fallback` passes with only allow-listed hosts and no tool event; full suite |
| P9 | Mid-task hop and first-call `LocalUnavailable`: `Caps.fallback`, one `_advance` branch before the AGENTTOOLS-5 line, the `Rules` flag `[fallback] on_local_failure = false`, `route()` caps updates. Never under `local_only`, never for private repositories. | `src/hera/agent/policy.py`, `src/hera/agent/orchestrator.py`, tests in `tests/test_cli_fallback_routing.py` | P6, OD-6, A1 resolved | `tests/test_cli_fallback_routing.py tests/test_policy_ladder.py tests/test_continue.py` |
| P10 | macOS: Seatbelt profile for the CLI, loopback relay with a per-run token, Keychain behaviour with HOME changed, DNS-closure test. | `src/hera/privacy/vendorcli.py`, `src/hera/privacy/gateway.py`, tests | P8, SANDBOX-1 fix, OD-7 | jail and relay tests on macOS; live check |
| P11 | Rust port of the relay into `hera-gateway`, no new crate. | the gateway crate, `DR-RUST-2.md` | P8, DR-RUST-2 R10 | parity suite with `rust` |
| P12 | Enable Kimi: native build or a separate owner rule for script installs; stdin or file prompt; tools off; session handling; terms read. | `src/hera/providers/cli.py`, tests | P8, OD-8 | fixtures plus a live check |
| P13 | Enable Codex: only after a verified configuration with no tools; terms read. | `src/hera/providers/cli.py`, tests | P8, OD-8 | fixtures plus a live check |
| P14 | Optional, only if OD-11 says yes: a design note (not code) for a repo-scoped `cli:<name>` grant. | a new DR | OD-11 | owner review |
| P15 | Optional, independent: `key_ref` for API keys through a `SecretSource` Protocol (7.5). | `src/hera/interfaces.py`, new `src/hera/secret_source.py`, `src/hera/providers/registry.py`, `src/hera/config.py`, tests | none | new tests plus `tests/test_providers*.py` |

---

## 14. Owner decisions

| Id | Question | Recommendation |
|---|---|---|
| OD-1 | Meaning of "logs the exact bytes sent": the exact bytes handed to the pinned CLI, plus per-tunnel metadata; the residual is section 9.2. | Approve. If refused, there is no CLI provider. |
| OD-2 | Text of the rule-3 exception for AGENTS.md (below). | Approve this text. |
| OD-3 | Network bound before first real use: the relay (P4) is required. The alternative, an interim jail with `--share-net`, gives no host limit and no connection log on Linux. | Relay required. |
| OD-4 | Credential custody: mounting the vendor-written credential into that vendor's jail is not "passing on" a token; the CLI never sees the rest of the store (7.2); setup-token and environment-token routes stay unsupported. | Confirm. |
| OD-5 | Budget: shadow price at API list price; a separate `[budget.subscription]` cap set (per task $10, per day $30, shadow) excluded from real-money sums; call caps 90 per hour and 300 per day from handoff rows. Or: shared caps, accepting that the fallback stops near the end of one task per day. | Approve the separate cap set. |
| OD-6 | Mid-task hop: when local fails with a provider error, one hop to FALLBACK before paid strong. Never under `local_only`, never for private repositories. Note: with a strong API provider configured, today's ladder (AGENTTOOLS-5) escalates to paid strong on a provider error; the hop would put the CLI first. Touches WORK-QUEUE A1. | Approve as P9, with `on_local_failure = false` by default. |
| OD-7 | macOS: wait for SANDBOX-1. Then allow `securityd` only in the CLI jail profile, and a loopback relay listener with a per-run token for one call. | Wait for SANDBOX-1. |
| OD-8 | Vendors and terms as a **risk acceptance**, not a compliance claim: Claude only for now; personal use by the account holder; the "ordinary, individual usage" gray zone and possible account action without notice are accepted; re-check terms each release. Codex and Kimi, which the request named, stay unavailable until P12/P13, and Kimi's npm install is refused by the native-file rule. | Approve. |
| OD-9 | DR-RUST-2 note in sections 4.2 and 4.5: the CLI transport is Python-only and refused under `rust`. Accept that the fallback is unavailable between the D-DEFAULT flip and P11, or schedule P11 before the flip. | Accept the gap. D-OPERATIONAL says the CLI fallback is not an exit gate. |
| OD-10 | Paid-run permission: a `kind = "cli"` provider plus a hash-bound approval counts as the permission FULL-HANDOVER.md requires. The wizard never adds one silently. | Approve. |
| OD-11 | Private repositories: accept public-only, or ask for a design (P14) of a repo-scoped `cli:<name>` grant, created only by a local owner command, expiring, logged, never by a model. It would be a new grant kind in the privacy path. | Accept public-only for now. |

**OD-2 exception text** (to be added under hard rule 3 after approval):

> Exception (D-CLI): only `privacy/vendorcli.py`, called from `Gateway.send`, may start a vendor model CLI. The
> CLI is an official vendor binary, approved by sha256 and run from HERA's own copy. It runs in a bwrap jail
> (sandbox-exec after OD-7) with no network of its own, never under `none`; with gateway-approved stdin bytes,
> constant argv, an empty cwd and HOME, and no tools. `gateway.py` opens every outbound socket for it, through
> CONNECT tunnels to an exact host allow-list, each resolved, checked and logged. The CLI holds its own credential,
> which HERA never opens, and its TLS is end to end. Second permitted listener: a listening socket inside the jail's
> private network namespace, accepted on only by `gateway.py` (Linux), or a loopback listener with a per-run token
> (macOS, after OD-7). "worker/server.py is the only listener" is amended to name it.

The text does not claim that no other module starts a network-capable process. `workspace.py` (git), `modelhost.py`
(loopback servers), the setup wizard and doctor already start processes. The new AST test enforces the narrower,
true rule.

---

## 15. Unverified items

| Ticket | Item |
|---|---|
| P2 | Whether `systemd-run --user` gives a usable memory cgroup on members' machines. Whether the Claude native binary needs files beside it. |
| P4 | Whether Claude honours `HTTPS_PROXY` on every path, including token refresh. Whether bwrap brings up loopback in the new network namespace. Whether a listening socket passed out of the namespace accepts as expected under bwrap. Whether nested bwrap works where user namespaces are limited. |
| P8 | Whether `--setting-sources ""` keeps OAuth. Where `.claude.json` lands with `CLAUDE_CONFIG_DIR` set. Whether refresh write-back works on a single-file bind. The exact usage-limit text in `-p`. The variable names `ENABLE_CLAUDEAI_MCP_SERVERS`, `CLAUDE_CODE_DISABLE_ARTIFACT`, `CLAUDE_CODE_MAX_OUTPUT_TOKENS` at the pinned version. Whether `--json-schema` adds a tool or a request. That `platform.claude.com` refresh works through the relay (forced-expiry test, not one canary). |
| P10 | macOS Keychain lookup with HOME changed. Claude managed settings under `/Library/Application Support/ClaudeCode` (on Linux, `/etc/claude-code` is not bound). |
| P12, P13 | The Codex and Kimi blockers. The OpenAI and Moonshot terms. |
| Members' machines | Ubuntu's AppArmor user-namespace restriction disables bwrap and therefore the fallback. |

---

## 16. Review disposition

**Security review.**

| Finding | Action |
|---|---|
| H1 scope | Fixed: scope table (2.1), start-of-task probe (4.2), OD-11. |
| H2 store is a live config dir | Fixed: config tmpfs with credential binds only (7.2), name sweep (7.3), login warning (7.4), `--setting-sources ""` tested in P8. |
| H3 host allow-list is not an account allow-list; jail not minimal | Fixed: minimal mount view without shell or interpreter (6.2), launch step out of view (6.3), active tool check in `hera cli check`, residual 9.2 item 6. |
| M1 fallback to vendor URL | Fixed: sentinel URL, dispatch first, Rust refusal, line 888 unchanged (6.1). |
| M2 call caps undercount | Fixed: counted from handoff rows (8.3). |
| M3 tripwires as denial of service | Fixed: table in 6.6; vendor-token formats only. |
| M4 tool calls from free text | Fixed: strict reply contract (5.1). `--json-schema` stays out of v1, with the reason, and is tested in P8. |
| M5 core dumps | Fixed: `RLIMIT_CORE=0` and a test (6.2). |
| M6 data at rest | Fixed by 7.2. |
| M7 TOCTOU and unapproved probe | Fixed: approved copy (4.4); `hera cli add` never runs the binary. |
| M8 shadow vs real money | Fixed: OD-5 and P7. |
| M9 terms overconfident | Fixed: section 10 and OD-8 are a risk acceptance; the 5/5 score is dropped. |
| M10 OD-2 text inaccurate | Fixed: new text (section 14). |
| M11 fds over SCM_RIGHTS | Fixed and simplified: one listening socket, once, with checks (6.3). |
| L1 to L7 | Fixed in 6.3, 6.3, 6.3, 6.6, 5.1 and P5, 15, 2.1 and 11 respectively. |

**Feasibility review.**

| Finding | Action |
|---|---|
| 1 `test_continue.py` fails at the tip | Fixed: acceptance names the 2 known failures; P9 depends on A1. |
| 2 caps cannot finish a task | Fixed: 8.2 numbers, 8.3 caps, OD-5. |
| 3 main case not delivered | Fixed: 2.1, 4.2, OD-11. |
| 4 tripwire records a paid call as free | Fixed: 6.6. |
| 5 usage limit does not stop | Fixed: 8.4 (pre-spawn check; `BudgetExceeded` path, no advance, no escalation). |
| 6 allow-list from one canary | Fixed: documented host table; observation only confirms (6.3); residual 9.2 item 3. |
| 7 refused CONNECT kills every call | Fixed: refuse the tunnel, continue the run (6.3). |
| 8 `RLIMIT_AS` | Fixed: not set in the CLI jail; cgroup where available (6.2). |
| 9 broker thread and sqlite | Fixed: one selectors loop, no thread (6.3). |
| 10 upload cap false positives | Fixed: retries 0, new cap formula, marks only on repeats (5.1, 6.6). |
| 11 TOCTOU and installer pruning | Fixed: approved copy (4.4). |
| 12 OD-2 text | Fixed (section 14). |
| 13 `hera cli add` runs the binary | Fixed: hash only (4.4). |
| 14 terms | Fixed: section 10, OD-8. |
| 15 credential dir collects content | Fixed: 7.2. |
| 16 `max_tokens` not enforced | Fixed: per-call `CLAUDE_CODE_MAX_OUTPUT_TOKENS` (5.1), verified in P8. |
| 17 forwarder import in the jail | Superseded: no Python in the CLI's view (6.3). |
| 18 doctor and `providers check` | Fixed in P6 (section 11). |
| 19 call-cap race | Fixed: counted inside the flock (8.3). |
| 20 small gaps | Tunnel rows get `#tunnel` (6.4). Kimi script install stated (5.3, OD-8). **Disagree** on the URL: the review proposes `https://api.anthropic.com/` on the Destination. A real vendor URL means any dispatch miss sends the stdin document to the vendor through urllib, outside the jail. The sentinel `https://cli.invalid/<name>` passes the same check and cannot reach anything. |

**Other disagreements.**

- Security M11 asked for per-connection fd checks. This record removes per-connection fd passing instead (one
  listening socket, once), which leaves less to check.
- Security H3 suggested moving the Rust port earlier. This record keeps P11 late and offers a static helper (6.3
  option b) for the one piece that must not be Python, so the CLI does not wait on DR-RUST-2 R10.
- Feasibility 5 suggested a new no-advance provider-error kind. This record uses the existing `BudgetExceeded`
  path, which already stops without advancing and is continuable, so `policy.py` needs no change in v1. The label
  "budget" is imperfect for a sign-in failure; the cap name says which it was.

---

## 17. References

Checked 2026-12-02. [DOC] fetched; [SNIPPET] search summary only.

- Claude Code: headless https://code.claude.com/docs/en/headless; CLI reference
  https://code.claude.com/docs/en/cli-reference; authentication https://code.claude.com/docs/en/authentication;
  environment variables https://code.claude.com/docs/en/env-vars; errors https://code.claude.com/docs/en/errors;
  permissions https://code.claude.com/docs/en/permissions; network config
  https://code.claude.com/docs/en/network-config; legal and compliance
  https://code.claude.com/docs/en/legal-and-compliance; Agent SDK https://code.claude.com/docs/en/agent-sdk/overview
  and https://code.claude.com/docs/en/agent-sdk/typescript [DOC].
- Anthropic support: https://support.claude.com/en/articles/15036540-use-the-claude-agent-sdk-with-your-claude-plan;
  consumer terms https://www.anthropic.com/legal/consumer-terms [DOC].
- Secondary: https://www.theregister.com/2026/02/20/anthropic_clarifies_ban_third_party_claude_access.
- Codex: https://developers.openai.com/codex/noninteractive, https://developers.openai.com/codex/auth,
  https://developers.openai.com/codex/auth/ci-cd-auth, https://developers.openai.com/codex/config-reference,
  https://openai.com/policies/terms-of-use/, https://help.openai.com/en/articles/11369540 [SNIPPET]; source
  https://raw.githubusercontent.com/openai/codex/main/codex-rs/exec/src/cli.rs and
  https://raw.githubusercontent.com/openai/codex/main/codex-rs/protocol/src/protocol.rs.
- Kimi Code: https://github.com/MoonshotAI/kimi-code;
  https://raw.githubusercontent.com/MoonshotAI/kimi-code/main/docs/en/reference/kimi-command.md;
  https://raw.githubusercontent.com/MoonshotAI/kimi-code/main/docs/en/configuration/config-files.md;
  https://www.kimi.com/help/kimi-code/third-party-agents [SNIPPET].
- Gemini CLI: https://raw.githubusercontent.com/google-gemini/gemini-cli/main/docs/cli/headless.md.
