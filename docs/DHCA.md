# DHCA: worker protocol and inference specification
Distributed Heterogeneous Compute Architecture. Version 1, 2026-11-18. Specification only. Where the owner's DHCA notes and the
repository disagree, the repository wins.

## 1. Scope and status
DHCA lets machines with different hardware (Apple Silicon Macs, Windows or Linux PCs with NVIDIA or AMD GPUs, CPU-only machines)
and remote model APIs contribute work and inference to one member's coordinator. It must exist before milestone 0.3
(`docs/BUILD_PLAN.md`, "After 0.1"). Fixed constraints:

1. **No distributed code until milestone 0.1 passes its S10 gate** (BUILD_PLAN ground rule 1). S10 has not run; no real model has
   been called. This file is specification only.
2. **One coordinator per member** (README rule 10; HANDOVER section 5). A shared coordinator is under "Not planned". A worker serves
   one coordinator at a time.
3. **Every outbound call goes through the egress gateway** (README rule 3). Workers never make privacy decisions and never produce
   verdicts (rule 5). The coordinator's oracle re-verifies or receipt-checks every worker result. Restricted and personal content
   stays on the machine unless the existing grant rules allow it (`src/hera/privacy/gate.py`).
4. **The coordinator is an M1 Pro with 16 GB.** Workers are optional and may have no local model. HERA must work with zero workers.
5. **Fixed staging.** Tier 1: independent task distribution. Tier 2: a whole model served by one worker as an OpenAI-compatible
   endpoint. Tier 3: one model split across machines (experimental, but HANDOVER section 5 says it must stay possible).

A worker is **remote** under the privacy rules, like an API provider. The gate's `LOCAL` means "never leaves this process".

### Where the repository contradicts or limits the brief
- README rule 3 and `tests/test_network_isolation.py`: only the gateway (and `modelhost.py`, 127.0.0.1 only) may touch sockets. A
  coordinator that accepts worker connections needs a listener, inside the gateway package or as a second narrow tested
  exception. That is a rule change: owner approval before 0.3.
- `Gateway.add_destination` refuses a non-loopback `http://` URL, so worker endpoints need TLS.
- The four protocols in `src/hera/interfaces.py` this design extends have no implementation and no use elsewhere in `src` or `tests`.
- `docs/SANDBOX.md` covers `sandbox-exec` and `bwrap` only; Windows means WSL2 (BUILD_PLAN 0.3).

## 2. Worker model
A worker runs bounded jobs for one coordinator. It holds no API keys, policy, grants, check store or ledger, and can be killed at
any time without losing coordinator state.

### 2.1 Capability record
Each field has a `source`: `probed`, `benchmarked`, `coordinator` (measured by the coordinator) or `declared` (typed by the operator).
Placement uses only the first three.

| Group | Fields |
|---|---|
| Identity, platform | `worker_id`, `worker_version`, `protocol_version`, `probed_at`, `os`, `os_version`, `arch` (`arm64`, `x86_64`), `wsl2`, `container` |
| CPU and memory | cores, `features` (`avx2`, `avx512`, `neon`, ...), `ram_total_gb`, `ram_available_gb`, `unified_memory` |
| GPU | list of `{vendor, name, driver, vram_total_gb, vram_free_gb, api}`; `api` in `metal`, `cuda`, `rocm`, `vulkan` |
| Runtimes, sandbox | `{name, version}` for python, node, git, bwrap, sandbox-exec, mlx, llama.cpp, vllm, cuda, rocm, vulkan; the sandbox mechanism in use (`none` makes the worker ineligible: SANDBOX.md says it "isolates nothing") |
| Models | `{model_id, file_hash, format, quant, size_gb, runtime, context_max, loaded}` |
| Network | `rtt_ms`, `mbps_up`, `mbps_down` to the coordinator (coordinator-measured); `same_lan`; `metered` |
| Throughput | per `(runtime, model_id)`: `prompt_tps`, `gen_tps`, `n`, `measured_at`; per job kind: runs per minute on a reference set |
| Load | `jobs_running`, `jobs_max`, `cpu_load`, `ram_available_gb`, `on_battery`, `sampled_at` |

### 2.2 Probed, not declared
- Platform, CPU, memory and GPU come from OS calls and vendor tools on the worker, as `available_memory_bytes()` in
  `src/hera/modelhost.py` reads `/proc/meminfo` and `vm_stat`. A failed probe leaves the field absent, never guessed. Absent
  means "no" (default-deny, README rule 4).
- Registration triggers a **calibration job**: a fixed public check set (an invented toy repository like `tests/toyrepo.py`) and,
  if models are claimed, a fixed prompt. The coordinator compares result hashes with its own reference run and records time and
  tokens per second. Failure puts the worker in `quarantined`: registered, given no work.
- Memory, VRAM and load are re-sampled per heartbeat. A record older than `capability_ttl_s` (default 300) is **stale**: absent.

**Extending `CapabilityProvider`.** Today: `probe(self) -> dict` ("measured: OS, arch, memory, GPU, runtimes"). Keep it, document its keys as the 2.1 groups, and add
`probe_load(self) -> dict` (cheap, called per heartbeat). Values are wrapped as
`Capability(value, source: "probed"|"benchmarked"|"declared"|"coordinator", measured_at: float)` frozen dataclasses. The
coordinator has its own provider (the M1 Pro), so the scheduler treats all machines alike.

## 3. Protocol
### 3.1 Transport and authentication
- **Outbound only from the worker.** The worker opens one long-lived HTTPS connection to the coordinator and all control messages use
  it (long poll or WebSocket, chosen in 0.3; the message list does not change). The worker listens on nothing for control traffic.
- **Private network only.** The coordinator binds a private-network address, never a public one. TLS is required; the worker pins the
  coordinator's certificate fingerprint. Control traffic is logged in the hash-chained transmission log (`privacy/translog.py`):
  metadata and a hash, never payload.
- **Registration key**: random, one per worker, created by a local user command on the coordinator, shown once, stored hashed, valid
  for that coordinator only. The worker reads it from an environment variable, never a repository file (rule 8). Removing a worker
  deletes the key. Workers never receive provider API keys.
- **Session**: a token valid 1 h, bound to the key. Every message carries `worker_id`, `session_id`, a strictly increasing `seq` and an
  HMAC under the session key. A repeated or lower `seq` is rejected.

### 3.2 Leases, heartbeats, cancellation, loss
- **Lease**: `lease_id`, `job_id`, `attempt`, `job_kind`, input hashes, `limits` (wall seconds, memory, output bytes), `issued_at`,
  `expires_at` (wall limit plus 60 s; heartbeats extend it up to a per-job maximum). A result is accepted only for the current,
  unexpired, uncancelled lease of that job. A late result is stored as evidence and never used.
- Heartbeat every 10 s with load and lease status. Three missed: worker `suspect`, no new leases. Lease expiry with no result: the job
  is requeued as `attempt + 1`.
- `cancel(lease_id)`: the worker kills the job's process group (as `sandbox.run` does) and acknowledges. No acknowledgement in 15 s:
  the coordinator revokes the lease anyway and ignores anything later under it.
- A returning worker re-registers with a new `session_id` and drops all old leases. Leases live in the SQLite state store (a schema
  bump with a migration), so a coordinator restart re-checks each lease against the clock. The one-runner-per-task lock (`_task_lock`
  in `src/hera/agent/orchestrator.py`) stays; workers never touch task state.

**3.3 Idempotency and versioning.**
- `job_id` = hash of `(task_id, job_kind, input hashes, limits, protocol_version)`. `submit_result` carries `(job_id, attempt,
  lease_id)`; the first valid result per `(job_id, attempt)` wins and duplicates get the stored answer. Only side-effect-free jobs
  are valid: check runs and sandboxed commands in a fresh checkout.
- `protocol_version` (integer) is in every message; the coordinator states its accepted range at registration. Unknown message types
  or required fields: reject. Unknown optional fields: ignore. An unsupported worker is `quarantined` with the reason shown.

### 3.4 Messages

| Message | Direction | Content | Reply |
|---|---|---|---|
| `register` | W to C | `worker_id`, key proof, `protocol_version`, capability record | `registered` or `rejected` |
| `registered` | C to W | `session_id`, session key, accepted versions, heartbeat interval, calibration job | none |
| `heartbeat` | W to C | `seq`, load, lease statuses | `ack` (may list cancels) |
| `lease_offer` | C to W | the lease and its artifact hashes | `lease_accept` or `lease_refuse` (busy, no runtime, too large) |
| `artifact_fetch` | W to C | hashes (only those in an active lease) | `artifact_data` (hash, length, chunked bytes) |
| `submit_result` | W to C | `lease_id`, `job_id`, `attempt`, result hashes, timings, runtime versions | `result_accepted` or `result_rejected` |
| `cancel` | C to W | `lease_id`, reason | `cancel_ack` (a `drain` message likewise stops new leases) |

`error` (either way) carries a code and short text, never payload. Tier 2 inference is not a control message: it is an ordinary gateway call (6.2).

## 4. Artifacts
### 4.1 Content-addressed exchange
Every blob is immutable and named by `sha256` of its bytes, the function the labeller uses (`content_hash` in
`src/hera/privacy/labels.py`). Job inputs and results are lists of hashes; workers cache by hash.

| Job kind (tier 1) | Inputs | Result |
|---|---|---|
| `run_checks` | checkout tree built from a commit hash (SANDBOX.md guarantee 1), check set hash, adapter, limits | per-check statuses, junit or TAP bytes, exit codes, runtime versions |
| `run_command` | checkout tree, argv, limits | exit code, capped output |

**Extending `ArtifactStore`.** Today `put(data) -> hash` and `get(hash) -> bytes`; both hold a whole blob in memory, too much for 16 GB. Keep both (`get` verifies
the hash) and add `has(hash)`, `size(hash)`, `open(hash, offset, length)` returning a binary stream, and
`put_stream(chunks, *, max_bytes) -> hash` that aborts over the cap.

**4.2 Integrity.**
- Every receiver recomputes the hash; a mismatch discards the blob and counts against the sender.
- Size is declared before transfer and capped per job and per worker; over the cap: abort and `result_rejected`.
- A tree artifact is a sorted manifest of `(path, mode, blob hash)`. Paths with `..`, absolute paths, `.git` entries and links
  leaving the tree are rejected (the verification-checkout rules in SANDBOX.md).
- The coordinator never executes a worker's artifact; it parses results as size-limited data.

**4.3 What may be shipped.**
The coordinator decides per artifact with the ordinary `permitted_destinations(labels, grants, destinations, now)` (`gate.py`), the
worker being a remote destination named for it. The worker decides nothing.

| Label | Ship to a worker? |
|---|---|
| `public` | Yes, to any registered, eligible worker. |
| `personal`, `proprietary` | Only with an unexpired grant naming that worker, bound to the exact content hash. Otherwise the job stays on the coordinator. |
| `sensitive` | No, unless a `declassified` grant covers that exact sanitised text. |
| Unlabelled, any restricted finding; API keys, policy, grants, ledger, `hera.toml` | Never. |
| Hidden checks, frozen check store | Not in 0.3 (below). |

A hidden check on a worker is readable by whoever controls the worker, which also holds the candidate; README rule 6 keeps hidden checks
out of implementer workspaces. Rule for 0.3: **hidden checks and final verdict runs stay on the coordinator.** Workers run visible
checks, the project's own tests and sandboxed commands (question 3).

## 5. Scheduling
Deterministic baseline: same inputs, same assignment. No learned component in 0.3 or 0.4.

1. **Eligible** if all hold: state `ready`; calibrated; capability fresh; sandbox not `none`; required runtime at the required version;
   free RAM, VRAM and disk at least the job's limits plus 20 percent; the gate permits the artifact set (4.3); `jobs_running <
   jobs_max`; not on battery unless the member allowed it.
2. **Rank** by: (a) most input hashes already cached; (b) lowest `jobs_running / jobs_max`; (c) highest measured throughput for the job
   kind; (d) lowest `worker_id` (makes it reproducible).
3. **Fallback**: no eligible worker, or a wait over `max_wait_s`: the coordinator runs the job itself.
4. No migration mid-job except by lease expiry; no preemption. Worker compute is not a dollar cost in `src/hera/ledger.py`.

A learned scheduler (BUILD_PLAN, "Later, gated by measurements") is accepted only if, on recorded job traces, it beats this baseline on
makespan or utilisation with no more failed or re-run jobs.

### 5.1 Absent is not a fault (R9.4)
Checked against `scheduler.py`, `dispatch.py`, `reliability.py` (the five tier-1 gaps from the R9 research):

1. **No queue or backpressure view: confirmed.** A worker at `max_concurrent` is dropped by the hard filter (`at_max_concurrent`). The
   dispatcher re-snapshots a few rounds, then falls back to local or returns BLOCKED. Nothing waits and nothing reports why.
2. **`max_concurrent` is a worker claim: confirmed.** It comes from the probe record (default 1); the coordinator has no cap of its own.
3. **No pause, quiet-hours or battery flag the friend can set: confirmed.** The only switch is the coordinator-side `enabled`.
   `power_class` is validated but not used for eligibility.
4. **A sleeping laptop looks like a lost lease: partly confirmed, now fixed.** The snapshot already probed each worker (a silent worker
   got no record and was dropped without any trace), but the offer came later with no recheck, and a transport loss at the offer or
   a poll ended as `attempt_failed` / `lease_expired`, scored LOST on availability. Now a worker that misses the ready poll is
   skipped and recorded as a `worker_absent` event.
5. **No fairness between own machines and a friend's tolerance: confirmed.** Ranking has no own-first rule and no per-friend cap.
   Not changed here.

The ready poll is the existing `probe` message through the existing gateway path (no new message kind, listener or network path).
It runs once at the snapshot and again just before each PICK. A worker that does not answer is excluded for that job only, with a
`worker_absent` task event (`stage` is `snapshot` or `ready_poll`). It creates no lease or epoch and writes no `worker_outcome`, so
neither availability nor correctness moves. If nobody is ready the job falls back exactly as when nobody is eligible (local run,
else BLOCKED). A worker that accepts a lease and then disappears keeps the old accounting (lease expiry, LOST).

## 6. Inference tiers
Models are called only through `ModelProvider.complete` and the gateway; a worker-hosted model is a remote provider.

### 6.1 Tier 1: independent task distribution
No model leaves the coordinator. Workers run verification and sandboxed commands (4.1); model calls keep using the existing providers
and local host. This is all of milestone 0.3, and it frees the 16 GB Mac from sandbox jobs (see `docs/MODELHOST.md`).

### 6.2 Tier 2: a whole model on one worker
- The worker runs a supervised OpenAI-compatible server (llama.cpp server, MLX server or vLLM) under the rules of
  `src/hera/modelhost.py`: one child, health check, restart budget, lease, evict. It advertises `served_models` with URL, context cap
  and weight `file_hash`; the coordinator compares the hash with one pinned in its configuration and refuses a mismatch.
- The coordinator registers a `Destination` (https, `local=False`) and builds an `OpenAICompatProvider` from a `[providers.<name>]`
  section (`registry.py`, `ProviderSpec`: `kind`, `url`, `model`, `tier`, `key_env`). Price zero.
- Privacy is the ordinary remote rule: `public` freely; `personal` and `proprietary` need a grant for that destination; `sensitive`
  never. Model output is data (rule 5); the oracle verifies every candidate whatever model wrote it.
- **Direction.** The coordinator opens this connection, so the worker must be reachable on the private network. The alternative,
  relaying HTTP over the worker's outbound control connection, keeps "outbound only" (question 2).
- `MODELHOST.md` "Known limits" apply: the model server is not sandboxed and sees the text sent to it. It must be trusted software on
  a machine its operator controls.

### 6.2a Tier 2 as built (unit W4.8; DHCA-v2 D3 and section 6 supersede 6.2 where they differ)
- **Worker.** `mode = "serve"` in the worker config (`worker/server.py`), with `serve_port` (the model server on 127.0.0.1),
  `serve_model` (a `models.lock` entry name), `serve_model_path` (the file or folder; checked against the worker's lock at start,
  SEC.3) and optionally `models_lock`, `serve_timeout_s` (at most 600) and `serve_max_tokens`. The mTLS listener then also answers
  `POST /v1/chat/completions` after the same pin check; `worker/serve.py` forwards only the chat-completions subset (re-encoded;
  unknown fields, non-function tools, a non-local `$ref` in tool parameters at any depth, content part lists, `stream: true`
  and another `model` are refused) through `modelhost.loopback_post`, which can reach only `127.0.0.1` and holds one total
  deadline (`serve_timeout_s`, recomputed before every receive, so a slow-drip reply cannot hold the listener longer). No model-server port is exposed. Requests over 2,000,000 bytes are
  dropped unread; replies over the tier 2 completion cap (2,000,000 bytes) are not forwarded. A model taken out of the lock stops
  being served at the next request.
- **Modes are exclusive.** A serve worker refuses every `offer` (`wrong_mode`) and answers no other job or blob request (409); a
  jobs worker has no chat route (404) and refuses serve settings.
- **Coordinator.** `registry.build_tier2_pool` reads each worker's URL and pin from the `workers` table and registers a worker-kind
  destination `tier2:<worker_id>` (`providers/worker.py`): remote for the gate (sensitive and unlabelled blocked; personal and
  proprietary need a grant naming `tier2:<worker_id>`, not the DHCA name), a total deadline of 300-600 s (default 600), the reply
  cap. `WorkerProvider` is non-streaming with bounded `max_tokens`; every call is a transmission log row and a cost ledger row
  under its tier (price `worker` at $0).
- **Routing** (`dhca.policies.tier2_route`, pure): eligible = paired, ready, model present, not cooling down; lowest in-flight per
  slot, tie by `worker_id`. A transport error or 503 cools the worker down 5 s, doubling on repeats (at most 320 s), and the next is
  tried. No free worker: `Tier2Busy` (no queue). A local fallback is used only when configured, and is logged (`on_event`, and the
  ledger purpose `<purpose>:tier2_fallback:<reason>`). A privacy block is raised, never retried elsewhere or downgraded.
- **Ready poll.** Before each request the picked worker gets the existing DHCA `probe` (as R9.4) over `tier2-ready:<worker_id>`,
  5 s total with connect; no serve-mode reply means not ready and a cooldown, so a sleeping worker costs at most 5 s, not the
  generation deadline.
- **Not yet:** `build_tier2_pool` has no production caller (wiring into routing is W4.9). A worker that falls asleep after a
  good probe still holds a request until the 300-600 s deadline: a separate connect bound needs a gateway change. The
  single-threaded listener serves one request at a time, so a probe waits during a generation.

### 6.3 Tier 3: one model split across machines (experimental)
Unmeasured: nothing below claims it works on the group's networks.

| Split method | Traffic | Fit for home networks |
|---|---|---|
| Layer (pipeline): machine A holds layers 1..k, B the rest | one activation tensor per stage boundary per token | Plausible. Bandwidth is small; latency is the cost. |
| Tensor parallelism: each layer's matrices split across machines | several all-reduces inside every layer, every token | No. Needs datacentre links (NVLink, 100 Gbit or faster). |

**Why round trips dominate.** Decoding is sequential: each token passes every stage in order. A hidden state is about `hidden_size x 2`
bytes (4096 x 2 = 8 KB), so bandwidth is rarely the limit. S stages cost at least S-1 round trips per token. Illustration, to be
measured: 2 boundaries at 20 ms add about 40 ms per token, capping speed near 25 tokens per second even with free compute. Two homes
over the internet commonly see 20 to 60 ms with jitter. One request cannot overlap its own stages, so a pipeline raises throughput only
with several requests in flight, which HERA's single implementer loop rarely has. Prefill sends many positions at once, so bandwidth
matters there: a long context moves megabytes per boundary.

**When it is worth trying.** (1) Fit: no single machine holds the model at a usable quantisation (the 80B coder in BUILD_PLAN 0.4).
(2) Speed: only where per-stage compute per token is much larger than the round trip, typically one wired LAN with round trip near
1 to 2 ms and at least 1 Gbit. These are hypotheses for the benchmark. Between homes it is unlikely to suit interactive generation.

**Heterogeneity.**
- Backends: a Metal/MLX Mac and a CUDA PC rarely share a runtime. Split inference needs one runtime on all stages, or a shared
  activation format, tokenizer and layer layout.
- Quantisation: every stage runs the same weights in the same format (MLX and GGUF differ). Memory per layer sets the split points,
  so a small machine may hold only a few layers. KV cache lives per stage; moving a stage means recomputing it.
- Numerics: different kernels and float orderings change activations slightly, so output is not bit-identical across hardware mixes,
  even with greedy decoding. HERA never relies on identical generations; it relies on the oracle.

**Failure mid-generation.** A lost stage loses its KV cache. Baseline: fail the request and retry the whole generation. Later option:
re-prefill the lost stage from the prompt and tokens so far (costly for long contexts). The split model is one `ModelProvider`; a
mid-stream failure surfaces as `ProviderError`, so the orchestrator's provider-error handling and resume apply (`docs/AGENT.md`).
Each request has a deadline; a stage that misses it is declared lost and its lease cancelled. Group membership changes only between
requests.

**Existing open-source work** (not verified; from memory):

| Project | Approach as I understand it |
|---|---|
| llama.cpp RPC backend | One llama.cpp process places layers on remote machines exposing their devices over RPC. Layer split. |
| exo | Peer-to-peer inference across consumer devices, partitioning a model over heterogeneous machines including Apple Silicon. |
| Petals | Pipeline-style serving of large models over volunteer machines on the internet, with fault-tolerant routing. Pays the latency cost above. |

HERA would use one as a replaceable runtime behind a `ModelProvider`, not write tensor code (README rule 1).

**Go/no-go rule.** A split model is adopted only if, on a fixed benchmark on the real machines and network, the floor holds and at least
one of these holds:

1. **Speed**: median generated tokens per second is at least 20 percent above the best single-machine option, same weights and
   quantisation; or
2. **Fit**: the model cannot be loaded at the target quantisation on any single machine, and the split meets the floor.

Floor (default, changeable by the owner): at least 8 generated tokens per second at the implementer's context length, p95 time to first
token under 20 s, at most 1 failed generation in 50. The best remote API is also compared on dollars per verified task (`hera report`);
if it wins and no privacy rule forces local, the split is not adopted. Record results with date, hardware and network figures. No measurement, no adoption.

## 7. Conformance and security tests
**7.1 Conformance.**
- **Same check set, same results.** A fixed public check set (toy repository) run on the coordinator and on each worker gives the same
  per-check statuses, verdict and `Receipt` fields (`src/hera/types.py`), ignoring timings. This is the BUILD_PLAN 0.3 test. Repeat
  3 times per machine, as check validation does, on every OS and arch pair in use (macOS arm64, Linux x86_64 under bwrap, WSL2).
- Record runtime versions; a version difference that changes a result quarantines the worker for that adapter. Tier 2: fixed prompts at
  temperature 0 are compared for protocol conformance (valid JSON, tool-call shape), not identical text.

**7.2 Malicious or faulty workers.**

| Case | Required result |
|---|---|
| Wrong result (claims PASS) | The oracle re-verifies or checks the receipt on the coordinator. Mismatch: discarded, worker `quarantined`. A worker never produces a verdict. A sample (default 5 percent) of results is re-run regardless. |
| Receipt for another commit or check set | Fields differ from the lease inputs: `result_rejected`. |
| Replayed lease, result or `seq`; late result after expiry | Rejected or stored as evidence, never used; first valid result per `(job_id, attempt)` wins. |
| Oversized artifact or endless output | Aborted at the cap, lease cancelled, worker counted. |
| Stale capability claim (says 24 GB VRAM, has 8) | Calibration or measured peak contradicts it: marked stale, excluded until re-probed. A `declared` capability or sandbox `none` never qualifies. |
| `artifact_fetch` for a hash outside its lease | Refused. |

Tests use a fake worker process like `tests/fake_model_server.py` and invented data (rule 8); the network-isolation test needs updating for the listener.

## 8. Mapping to milestones
**8.1 Milestone 0.3, first worker.** Tier 1 only: one worker on the x86 PC (WSL2 or Linux), the messages in 3.4, calibration, `run_checks` and `run_command` on visible
checks. Tests: 7.1 and the tier-1 cases of 7.2. Preconditions: S10 gate passed; owner decisions on the listener and private network.
**8.2 Milestone 0.4, shared inference**
- 0.4a: 9B and 30B endpoints on the PC (tier 2). 0.4b: two-machine split on one network, measured against the go/no-go rule; if it
  fails, record that and stop. 0.4c: split across two homes; then the 80B coder pooled over three or more machines. Each step only if
  the previous one passed. BUILD_PLAN cites a decision rule in `08_MODEL_MATRIX` section 7; that document is in the owner's Claude project, not this repository,
  and was not read for this file.
**8.3 Changes needed in `src/hera/interfaces.py` (described, not applied)**
1. `CapabilityProvider`: add `probe_load()`; document the `probe()` keys (2.1); keep `dict`.
2. `ArtifactStore`: add `has`, `size`, `open`, `put_stream` (4.1); `get` verifies the hash.
3. `WorkerRuntime`: `run(argv, *, cwd_artifact, limits) -> dict` has no lease, result artifact or cancel. Replace with `accept(lease)`,
   `run(lease) -> ResultRef`, `cancel(lease_id)`, plus `Lease` and `ResultRef` dataclasses. Add a coordinator-side `WorkerRegistry`
   Protocol: `register`, `heartbeat`, `eligible(job)`, `issue`, `revoke`.
4. `ModelProvider`, `PrivacyGate`, `EgressGateway`: unchanged for tier 2; workers register as remote destinations. Tier 3 may add an
   optional `capabilities()` and a `StageLost` subclass of `ProviderError`.

## 9. Open questions
1. **Private network.** WireGuard, a Tailscale-style overlay, or LAN only? It decides how the https rule is met.
2. **Tier 2 direction.** Coordinator dials the worker's endpoint, or inference tunnels over the worker's outbound connection?
3. **Trusted workers.** May a worker the member owns run hidden checks or hold personal-class content under a standing grant?
4. **Listener and rule 3.** Inside the gateway package, or a second narrow exception?
5. **Windows and floor.** Is WSL2 acceptable for every Windows member (no native sandbox)? Is 8 generated tokens per second at
   implementer context length the right tier 3 floor?
