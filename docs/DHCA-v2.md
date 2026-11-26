# DHCA — Distributed Heterogeneous Compute Architecture, version 2 (draft)

Draft for unit W4.S, 2026-11-22, from the eight research reports (`dhca-Q1.md` … `dhca-Q8.md`), `LONG_HORIZON.md` and
HERA main `f24c460`. v1 (`docs/DHCA.md`, unmerged bundle) was not available, so this may contradict it. Target:
`docs/DHCA.md`. Revised 2026-11-22 (W4.S-fix): review (section 13) folded in; D1–D5 approved. Revised again 2026-11-22
(W4.S-fix2): second coordinator review applied to the labelling rules (section 5) and the W4 acceptance tests (section 12).

## 1. Scope and status

**What DHCA is.** A way for one owner's coordinator (MacBook Pro M1 Pro, 16 GB) to use the owner's other machines. The
first worker is a Windows PC with an NVIDIA GPU, running the worker inside WSL2.

| Tier | Meaning | Status in this spec |
|---|---|---|
| 1 | Independent jobs (sandboxed commands, visible-check runs, later rollouts) sent to a worker | Designed here; built in W4.1–W4.7 |
| 2 | A whole model served from one worker, called by the coordinator as a model provider | Designed here; built in W4.8–W4.9 |
| 3 | One model split across machines | Measurement only (W4.X), never a deliverable |

**Fixed by the plan, not re-decided here:** SHA-256 via `hashlib`; core stays standard library; schema numbers v7
trajectories, v8 artifact index, v9 experiment ledger, v10 tool packs, **worker leases at the next free version** (expected v12; numbers are assigned at merge, not reserved — owner-approved 2026-11-23; Q2 proposed v7, tool packs took v10, the decision log takes v11); verdicts only
from the coordinator's oracle; workers are remote destinations under the privacy rules; one coordinator per owner, and a
worker serves one coordinator.

**Status.** Spec only. G4 passed 2026-11-22 (owner approved D1–D5 and the section 10 wording). No DHCA code until gate
G1 (pilot). Every "unverified" item and everything still open is collected in section 11.

## 2. Decisions page (for the owner, gate G4)

### D1 — Who connects to whom, and where the listener lives — Approved by owner 2026-11-22 (A)

| Option | What it means | Fit with README rule 3 |
|---|---|---|
| A. Coordinator dials workers through the gateway; the worker program listens | Worker is one more gateway destination | Good: no coordinator listener; gate, scanners, grants and transmission log apply unchanged |
| B. Worker dials the coordinator; coordinator listens | Like BUILD_PLAN 0.3's "outbound connection" if read from the worker's side | Worst: a listener on the machine holding keys, and an inbound path that skips the gateway |
| C. Worker listens on loopback; an overlay or tunnel carries the traffic | Reuses the loopback pattern | Hazard (see below) |

Facts: the isolation test allows network imports only in `gateway.py` plus one loopback-only file, asserted to stay one
file (Q1). The gateway sends one non-redirecting POST and reads the whole body (Q1, Q5). exo and Hivemind are meshes
where every node listens; Hivemind's `client_mode` refuses incoming requests, closest to HERA's hub (Q1).

**Hazard found while merging reports (option C).** If a tunnel makes a worker appear at `127.0.0.1` on the Mac, the
gateway's `is_loopback_url` would mark it local, and a local destination skips the privacy gate (MODELHOST.md via Q5).
So a worker must never be reachable through a loopback address on the coordinator.

**Recommendation: A.** The coordinator makes every connection. The only new listener is `src/hera/worker/server.py`, run
only by the worker program on the PC. So heartbeats are coordinator polls (section 4) and transfers coordinator-driven
(section 5). The WSL2 worker must be reachable inbound: mirrored networking (Q8; D4). **Condition (review):** the owner
confirms Windows 11 22H2+ on the PC before W4.4b; if not, W4.4b first specifies the `netsh portproxy` fallback.
**Checked 2026-11-22:** `gate.py` has no destination classes; a worker is a plain destination name, which personal or
proprietary content reaches only through a grant naming it.

### D2 — TLS and authentication on worker endpoints — Approved by owner 2026-11-22

| Option | Facts | Weakness |
|---|---|---|
| mTLS with pinned certificates, stdlib `ssl` | Gateway already imports `ssl`; worker side can use `ssl` too; pinning gives peer identity without a CA (Q1) | Owner handles cert creation and rotation; stdlib cannot generate certs, so a one-time `openssl` command is needed (Q1) |
| Private overlay (WireGuard / Tailscale) | NAT traversal and key-based peer auth below HERA (Q1); Tailscale recommends running on the Windows host, not inside WSL2 (Q8) | Invisible to the privacy gate; third-party control plane (not evaluated) |
| Bearer API key over HTTPS | llama.cpp has `--api-key` and TLS flags (TLS needs an OpenSSL build); vLLM's key leaves `/invocations` open; Ollama has neither (Q5) | Covers model servers only, unevenly |

**Disagreement.** Q1 wants mTLS on every non-loopback hop, even inside an overlay; Q5 settles for an API key plus HTTPS
for tier 2. **Pick: Q1's mTLS everywhere**, possible for tier 2 through D3's front door: one auth method per worker,
since model-server auth is inconsistent and client-cert support in llama.cpp and vLLM is unverified (Q5).

**Recommendation.** TLS on every worker endpoint; mutual auth with a pinned per-worker server certificate and a
per-coordinator client certificate. Plain `http://` to a non-loopback worker is refused (as the gateway already does,
Q5). Never open a router port to the internet. No overlay on the home LAN at first; add Tailscale on the Windows host
only to reach a machine off the LAN. **Unverified:** stdlib pinning gaps on macOS/Windows; Tailscale with WSL2 mirrored
mode.

### D3 — Tier 2 reachability — Approved by owner 2026-11-22, as amended

| | (a) Relay over the worker's own outbound connection | (b) Coordinator calls the worker as a remote provider |
|---|---|---|
| Network code | New relay and coordinator listener | None new; existing outbound HTTPS path |
| Privacy logging | New component must re-do label, grant, scanner, log | Unchanged gateway path |
| Streaming | Possible, needs framing | Not today: gateway reads whole body |
| Failures | Tunnel drops, broker as single point of failure, replay ambiguity | Offline, timeout, cert expiry: map onto existing `transport_error` / `may_have_arrived` |

(All rows from Q5.) **Decision: (b) plus a forwarder:** the model server (llama-server, vLLM, Ollama) binds to
`127.0.0.1` inside WSL2, and the worker program's mTLS listener forwards only `POST /v1/chat/completions` to it (a
refinement of Q5, which exposed the server directly behind TLS and a key). This closes vLLM's unprotected paths and
Ollama's lack of auth, and reuses the D2 certificates. **Amendment (review):** the forwarder is a loopback HTTP *client*
in the worker program, a second network use besides the listener, allowed only to `127.0.0.1` on the configured
model-server port; it lives in `hera/worker/server.py` and is listed in section 10. Tier 2 is non-streaming in v1
(section 6). **Unverified:** forwarder latency (small, not measured).

### D4 — Windows workers run in WSL2 only — Approved by owner 2026-11-22, as reworded

Facts (Q8): GPU in WSL2 needs only the Windows driver; WSL1 has no GPU. Mirrored networking (needed for inbound reach
under D1) requires Windows 11 22H2+; NAT mode needs a manual `netsh portproxy`. Claude Code's sandbox runs bwrap on WSL2
and rejects WSL1 (indirect evidence that bwrap works). Idle timeouts can stop services; sleep/hibernate can hang WSL
(issue #9429).

**Recommendation: keep D4, reworded:** "Windows workers run in WSL2 on Windows 11 22H2 or later, mirrored networking; no
native Windows worker and no WSL1." The worker refuses to start if the sandbox probe returns `none`. **Disagreement:**
Q8 notes a dial-out worker works in NAT mode; D1 makes the worker a listener, so mirrored mode (or port proxy) is
required. Picked D1: the rule-3 gain outweighs one setting. **Unverified:** WSL2 user namespaces with HERA's bwrap
flags; a long task across host sleep; vLLM on WSL2.

### D5 — May a worker's verification count toward a verdict? — Approved by owner 2026-11-22 (No)

Facts (Q6): INTELLECT-2 treats every inference worker as untrusted and validates with TOPLOC proofs on sampled batches;
BTARD needs every peer to see the full dataset; with one trusted coordinator, recompute there is simpler and stronger
than peer voting. Hidden checks never leave the coordinator (rule 6), so a worker cannot produce a full verdict anyway.

**Recommendation: No.** A worker's check result is "advisory": it may order or skip candidates and be shown as
visible-check feedback; a worker "pass" never skips the coordinator's run. Revisit only with attested, reproducible
worker runs. **Unverified:** keeping hidden checks, the check store and receipts out of every grant (Q6; section 11 item
1).

## 3. Capability record and deterministic scheduling

The worker answers `probe` (`CapabilityProvider.probe() -> dict`, interfaces.py). The record is a **claim**: a lie can
waste time or fail a job, but never changes a verdict or privacy decision (section 7). Fields about trust come from the
coordinator's own config, never from the probe.

| Field | Req. | Source | Notes |
|---|---|---|---|
| `worker_id`, `schema_version`, `protocol_version`, `worker_program_version` | yes | probe | stable id; version mismatch → ineligible |
| `probe_time`, `probe_hash` | yes | probe / coordinator | hash of canonical JSON (SHA-256) |
| `os`, `arch`, `sandbox_mechanism` | yes | probe | `bwrap` / `sandbox-exec`; `none` → ineligible |
| `sandbox_ok` | yes | probe | result of a fixed self-test job |
| `cpu_cores`, `total_ram_bytes`, `free_ram_bytes_at_probe` | yes | probe | frozen at probe time, never live |
| `backends` ⊂ {metal, cuda, rocm, vulkan, cpu} | yes | probe | |
| `gpus[]`: vendor, name, `vram_bytes` (or unified memory + usable fraction) | yes | probe | |
| `runtimes[]`: MLX, llama.cpp, vLLM, Ollama with versions | yes | probe | |
| `mode`: `jobs` or `serve` | yes | worker config | one mode at a time in v1: tiers 1 and 2 exclusive per worker (section 6) |
| `endpoint_url`, `cert_fingerprint`, `allowed_labels`, `enabled` | yes | **coordinator config** | never taken from the probe |
| CPU features, driver and CUDA versions | no | probe | scoring only |
| benchmarks: tokens/s per (model, quant, backend, runtime version), checks/s | no | coordinator-measured event | used only when versions match |
| disk free, power class (laptop/desktop) | no | probe | |
| operator labels (e.g. `pinned`) | no | coordinator config | |
| `max_concurrent` | no | probe | default 1 |

Missing required field → worker ineligible (default-deny). Missing optional field → ignored, never ineligible.

**Scheduling rule** (Q4; Ray's filter-then-score split, minus Ray's random top-k choice):
1. **Snapshot.** At assignment time freeze the capability records, the coordinator's own in-flight assignments (from
   SQLite) and the job's requirements; store the snapshot hash with the job. Same snapshot, same job → same assignment,
   so replay is exact.
2. **Requirements are data:** job kind (sandboxed command, visible checks, inference), backend set, model id, quant,
   minimum memory (weights + KV cache at the context cap), OS needs, privacy labels.
3. **Hard filter, pure predicates, in this order:** privacy gate permits this worker for every label; enabled; versions
   match; OS/arch; backend; runtime; memory fits with 15% headroom; `sandbox_ok`; mode; not at `max_concurrent`. The
   coordinator itself is a candidate (`worker_id = "local"`). Empty set → job blocked with the named reason, never
   silently downgraded.
4. **Score, integers only:** backend rank from a fixed table per model family; then headroom in 1 GiB buckets; then
   benchmark in 10% bands if versions match.
5. **Tie-break:** lexicographic `worker_id`. Never random, never "least recently used" from a clock.
6. **Busy at dispatch:** move to the next worker in the frozen ranked list; log the move as an event. Live load never
   changes the order.
7. A new benchmark changes assignments only from the next snapshot and only if it crosses a bucket.

Past about 3 machines, 2 backends per family, jobs competing under deadlines, or a model split across machines, replace
the table with a small deterministic optimiser over the same snapshot (Q4). The 15% headroom and bucket sizes are
unmeasured policy constants.

## 4. Leases, heartbeats, fencing, exactly-once acceptance

**Unit of lease.** Q2 keyed leases by `task_id`, but a task holds many attempts and commands, so v2 leases a **job**:
one unit of remote work (one `WorkerRuntime.run` call, one visible-check run, later one rollout), with a
coordinator-issued `job_id` and a parent `task_id`.

**Principles (Q2, adapted to D1).**
- Delivery is at-least-once; **acceptance is exactly-once**, enforced by SQLite. A duplicate run costs compute, not
  correctness, because verdicts come from the coordinator's oracle.
- **Fencing token = `epoch`**, an integer bumped and persisted *before* every offer, so it never goes backward, even
  after a crash (Kleppmann via Q2). Each offer also carries a random `lease_nonce` (`secrets`).
- **Only the coordinator judges time**, with its monotonic clock. Wall-clock `at` is stored for audit only.
- **Heartbeats are coordinator polls** (D1: the worker cannot call in). The worker **self-fences**: if no poll with the
  current epoch arrives within `ttl` by its own monotonic clock, it stops the job and discards output.
- The worker refuses any message whose epoch is lower than the highest it has seen for that job.
- **Acceptance is not a verdict** (Q2 ran the Oracle there): it checks integrity only (epoch, schema, sizes, hashes).

**State table (per job attempt).**

| State | Event | Next | Action / event logged |
|---|---|---|---|
| QUEUED | scheduler picks a worker | OFFERED | epoch += 1 persisted; `offer` sent; `lease_offered` |
| OFFERED | reply `accepted` | RUNNING | deadline = now + ttl; `lease_started` |
| OFFERED | reply `busy` or `refused(reason)` | QUEUED | next ranked worker; `lease_declined` |
| OFFERED | transport error, `may_have_arrived` | OFFERED (unsure) | poll same epoch; worker knows job → RUNNING, unknown → QUEUED |
| OFFERED | no answer within ack window | EXPIRED | `lease_expired` |
| RUNNING | poll reply `running`, same epoch | RUNNING | deadline renewed; log on change or every 10th poll |
| RUNNING | poll reply `done` | COLLECTING | fetch result descriptor |
| RUNNING | poll reply `failed(reason)` | FAILED_ATTEMPT | `attempt_failed` |
| RUNNING | poll reply `fenced` or `unknown job` | EXPIRED | `lease_expired` |
| RUNNING | no successful poll before deadline, or `max_lease_total` passed | EXPIRED | send `release` (best effort) |
| COLLECTING | outputs pulled and verified; compare-and-set succeeds | ACCEPTED | `result_accepted`; send `release` |
| COLLECTING | hash/size/schema mismatch or oversize | FAILED_ATTEMPT | `result_rejected`; worker fault counted |
| COLLECTING | compare-and-set changes 0 rows | (unchanged) | `result_rejected_stale`; keep payload hash only |
| FAILED_ATTEMPT / EXPIRED | attempts left | QUEUED | after backoff and one poll interval of margin |
| FAILED_ATTEMPT / EXPIRED | attempts exhausted | FAILED | terminal; a failure, not a verdict |
| any | task hits a budget cap | BUDGET_CENSORED | `release` sent; rule 7, not a failure |
| ACCEPTED | any repeat | ACCEPTED | terminal; repeats acknowledged idempotently |

**Late results.** Because the coordinator pulls, a stale worker cannot push anything. The coordinator collects only from
the current epoch; Q2's optional "accept a same-epoch late result" relaxation is not adopted.

**Exactly-once in SQL (next free schema version, expected v12).** In one `BEGIN IMMEDIATE` transaction: `UPDATE job_leases SET state='ACCEPTED'
WHERE job_id=? AND epoch=? AND state='COLLECTING'`, accept only if one row changed, insert into `job_results(job_id
PRIMARY KEY, epoch, output_manifest_hash)` and insert the event. The primary key makes a second accept fail at the
database level.

**Schema: next free version, expected v12 (proposed).** `workers` (id, name, endpoint, cert fingerprint, allowed labels, enabled, added_by);
`capability_snapshots` (hash, canonical JSON); `job_leases` (job_id PK, task_id, worker_id, epoch, attempt_no, state,
snapshot_hash, granted_at, last_poll_at); `job_results`. Deadlines stay in memory (monotonic time does not survive
restarts). Events go into `task_events` under the parent task with `job_id` in the detail.

**Defaults (unmeasured, Q2).** ttl 90 s; poll every 30 s; ack window 15 s; `max_lease_total` 30 min; `max_attempts` 3
(Ray's default retries); backoff 5 s doubling; reassign only after ttl + one poll interval.

**Crashes.** Coordinator restart: every OFFERED/RUNNING row is suspect; give each a fresh ttl and poll it; right epoch
continues, others expire. Worker restart: no leases held, answers `unknown job`, deletes its disposable workspace (rule
6). Partition: worker self-fences at ttl, coordinator expires at ttl + margin.

## 5. Artifact transfer v1

Facts (Q3): OCI resumes chunked uploads from the committed offset and checks digest and size at the end; OCI descriptors
(media type, digest, size) match HERA's manifest entry; DVC dedups per file; Xet's content-defined chunking saved 30–85%
on fine-tunes and checkpoints (LoRA adapters untested). Q3 proposes HEAD and `Range` GETs streamed to a temp file, but
the gateway is POST-only and reads the whole body (Q1, Q5). **Pick:** Q3's design (whole file, resumable, verify at end)
carried as **bounded slices over POST**, which needs no streaming change.

**Protocol.** All requests start at the coordinator, so all go through the gateway and its log. Needs W1.1's streaming
store (`put_file`, `open`, `has`, `verify`) on both sides; framing (JSON header plus raw or base64 bytes) is set in
W4.1.
1. `blob/has {hash}` → present + size, or absent. Present → skip (file-level dedup).
2. Upload (coordinator → worker): the gate checks the artifact's label permits this worker *before any byte*; then
   `blob/put {hash, offset, bytes}` in 1 MiB slices (1,048,576 bytes; last may be shorter). The worker appends to
   `artifacts/tmp/<hash>.part` **only if `offset` equals the committed `.part` size**; otherwise it refuses
   (`bad_offset`, with the committed size) and writes nothing. Each slice is appended whole and fsynced before the
   reply; on restart a `.part` is truncated to the last whole slice. Resume: `blob/has` reports the committed size.
3. Download (worker → coordinator): `blob/get {hash, offset, length}`, `length` ≤ 1 MiB, into the coordinator's `.part`,
   resuming from its size, same offset rule.
4. At the end the receiver checks size first, then SHA-256 against the expected hash, and only then renames into
   `artifacts/sha256/ab/cdef…` (W1 layout). Mismatch → delete and refuse.
5. Multi-file artifacts: transfer and verify the manifest first, then each missing file by its own hash. Refuse absolute
   paths, `..`, and symlinks (W1.2 rules).
6. The expected hash comes from the sender's manifest and label record, never from the transfer channel. Worker outputs
   take the strictest label of the job's inputs (existing `derive`) and are recorded in the v8 index as `worker-output`
   with origin = worker_id.

**Slice size: 1 MiB, not a per-destination cap.** The gateway refuses payloads over `max_payload_bytes`, default
2,000,000 (`privacy/gateway.py:112`), checked on segments and enveloped payload, so 8 MiB slices would all fail. 1 MiB
is 1,398,104 bytes even as base64: it fits with header room and no privacy-module change. A per-destination cap was
rejected for v1 as one more knob in the gateway's decision path. Cost per GiB: ~1,024 log records of size and hash only
(`translog.append`, ~0.5 MB) and ~1,024 LAN round trips. W4.5 measures throughput; the cap is the fallback if too slow.

**Response cap (W4.4a).** `Gateway._post` calls `resp.read()` uncapped. W4.4a adds `max_response_bytes` for worker-kind
destinations (read at most cap + 1; over → body dropped, `oversize response`), default 2,000,000, enough for a 1 MiB
`blob/get` slice in either framing or a tier 2 completion. The codec caps all other replies at 64 KiB.

### Privacy labels for DHCA messages (settles former open question 2)

Every DHCA request is a plain `Gateway.send(worker, segments, purpose="dhca:<kind>", envelope=…)`; nothing in `gate.py`
or `Gateway._decide` changes. Each segment needs a label whose `content_hash` matches its bytes; scanners run on each;
then the gate decides.
1. **Control messages are a fixed schema with no free text.** Segment 1 is canonical JSON (sorted keys, no spaces) of a
   `dhca/protocol.py` dataclass, with only integers, booleans, closed enums, SHA-256 hex, UUIDs (`job_id`, `task_id`),
   `worker_id` from coordinator config (`[a-z0-9-]{1,32}`) and `lease_nonce = secrets.token_hex(32)`; no string from a
   repository, model or worker. A job's command, environment, timeouts and check list are a **job spec artifact**,
   labelled by `derive` from the task's inputs, recorded in the v8 index, scanned like any artifact (rule 5) and sent
   by `blob/put`; the `offer` carries its hash. New `label_control(store, data, *, allowed_hashes)` in `labels.py`,
   beside `label_builtin`, re-decodes with the strict codec (refuses on failure), checks rule 2, then labels public,
   `derived_from = ("hera-dhca-control",)`. **It computes its own id, `dhca-control:<content_hash(data)>`, and takes
   no `artefact_id` from the caller**; the caller uses the returned label's id for segment 1. A caller-chosen id could
   name `artifact:<hash>` and, because `LabelStore.put` is `INSERT OR REPLACE`, overwrite that artifact's label with
   public (the v8 `labels_artifact_mirror` trigger, ARTIFACTS.md section 6, refuses that too).
2. **Name only hashes this worker may see, checked at labelling time.** Every artifact-hash field of the decoded
   message (fields typed `ArtifactHash` in `dhca/protocol.py`; `lease_nonce` and `probe_hash` are not artifact
   hashes) must be in `allowed_hashes`, else `label_control` raises and writes nothing. `dhca/transfer.py` builds
   `allowed_hashes` for the destination worker as: artifacts whose `artifact:<hash>` label the gate permits for that
   worker now (`permitted_destinations` with current grants), plus outputs that worker itself reported for a job it
   holds. A bare hash could confirm a guessed proprietary file.
3. **Slices carry their artifact's label, read from the store.** Segment 2 of `blob/put` is the slice, labelled by
   new `label_slice(store, artifacts, content_hash, offset)` in `labels.py`, which replaces `derive` with
   caller-supplied bytes. It reads the slice itself from the artifact store (`open`, verified: `offset` a multiple of
   1,048,576 and below the object size, length `min(1 MiB, size - offset)`), sets `artefact_id =
   slice:<hash>:<offset>` itself, and derives from `artifact:<hash>` only: same class and findings, the slice's own
   content hash. The caller passes the returned label's id and the same bytes in the segment; any other bytes fail
   the gateway's `content changed since labelling` check. Grants are hash-bound, so for personal/proprietary the grant
   helper puts the artifact hash plus every 1 MiB slice hash (from the verified file) in the one owner grant. Public
   needs none; sensitive never leaves.
4. **Unlabelled = never sent:** no label row → `unlabelled segment`; no class → `derive` gives `None` → blocked. The
   envelope only frames the two segments (pure function, tested in W4.1), as its output is not scanned.
5. **No transfer of an unscanned artifact.** `dhca/transfer.py` refuses `blob/has`, `blob/put` and the `offer`
   naming an artifact (including a job spec) whose v8 `scanned_at` is `NULL`, and `label_slice` refuses too, before any
   byte. `blob/get` of a worker's own reported output is inbound and exempt; once stored, that output too is scanned
   before it is sent to any worker. Slice-level scanning alone would pass a secret split across two slices; the whole-artifact scan puts its
   findings into the `artifact:<hash>` label, which every slice inherits, so such a secret blocks every slice.
6. **No local worker.** `Gateway._decide_local` skips labels, grants, scanners and the gate. W4.4a makes
   `add_destination` refuse a worker-kind destination with `local=True` or a loopback URL (`ValueError`), and
   `_decide` blocks (`worker destination marked local`) if one is ever found, so a worker never reaches
   `_decide_local`.

**What the scanners see:** the control message's canonical JSON (the secrets scanner skips hex hashes and UUIDs via
`_HASH_HEX` / `_UUID`, hence those forms) and, for `blob/put`, the raw slice bytes, never the base64. Each whole
artifact must be scanned once before its first transfer, findings stored in its label and `scanned_at` set (rule 5),
so a secret split across slices still blocks. Raw binary (weights, adapters) may give false findings; they block, no grant overrides them, W4.5 measures
this on a real GGUF and adapter, and any fix (e.g. the gateway's `blocking` hook) is the owner's call. Replies are
inbound, not scanned; they are size-capped, hash-checked and labelled per protocol step 6.

**Not in v1:** content-defined chunking; revisit at W6 only if measured overlap between successive checkpoints or
adapters exceeds ~30% (Q3's guess). If added, file SHA-256 stays the identity and labels stay per file.

## 6. Tier 2 design

- The PC runs a model server bound to `127.0.0.1` in WSL2 (llama-server first: CUDA build, 90–100% of native speed per
  one secondary source, Q8). Models live on the WSL ext4 filesystem, not `/mnt/c` (Q8).
- The worker program in `serve` mode forwards only `POST /v1/chat/completions` from its mTLS listener to the local
  server, with a request-size cap. No other path is reachable. The forwarder is a loopback HTTP client (D3 amendment)
  that may connect only to `127.0.0.1:<configured port>`; its response is size-capped too.
- On the coordinator the worker is a `[providers.<name>]` entry using the existing OpenAI-compatible adapter and a
  worker-kind destination (mTLS context, pinned fingerprint). The gate treats it as remote: sensitive and unlabelled
  payloads are blocked; personal and proprietary need explicit grants naming this worker.
- Every call appears in the cost ledger (at $0 for own hardware) and the transmission log.
- **Mode.** v1 workers are in `jobs` or `serve` mode, not both, set in the worker's config; this sidesteps the
  undesigned interaction between a DHCA lease and the model-host lease (Q2). So **tiers 1 and 2 are exclusive per worker
  in v1**: on one PC they cannot run together, W4.9 must not assume both, and switching is an owner config change.

**The non-streaming limitation.** The gateway reads the whole response body, 60 s default timeout (Q5). So: no
token-by-token output; long generations need a per-destination timeout (W4.8 adds one, e.g. 300–600 s, bounded by
`max_tokens`); no mid-generation cancel except by timeout; a mid-generation transport error is `may_have_arrived` and a
retry repeats it. Acceptable for HERA's turn-based loop; streaming needs a gateway change and is out of v1.
Loopback providers now have a per-destination timeout too: `Destination.timeout_s` (at most 600 s), set from a
provider's `timeout_s` in hera.toml and 600 s by default for `local = true` providers; a timeout reads
`transport error: timed out`, and the agent loop does not resend a local request that timed out.

## 7. Security model and threat table

**Stance (Q6).** A worker is remote, like an API provider: trusted only with the bytes it may see; all it returns is a
claim. Never sent to a worker: sensitive (except an approved declassified text), unlabelled, hidden checks, the frozen
check store, oracle receipts, keys, policy, approvals, the gateway log. Proprietary: hash-bound grant naming the worker,
never a friend's machine by default. Personal: explicit grant. Public: allowed.

| Threat | Impact | Mitigation | Re-check on coordinator |
|---|---|---|---|
| Forged "pass" from a worker | False PASS | Worker results are advisory (D5); verdict is a pure function of the coordinator's receipt | Always |
| Forged or lazy inference output | Bad code or rollouts | Output is untrusted text; code reaches the oracle as a candidate; rollouts later: sampled recompute or TOPLOC-style proofs (Stage C) | Candidates always; rollouts sampled |
| Source code copied by the worker | Code leak | Gate before sending; per-worker grants; log every send. No control after delivery | n/a |
| Hidden checks leaked | Overfitting | Hidden checks never leave; only visible sets run on workers | Hidden checks only there |
| Sandbox escape on the worker | Worker machine and its copies exposed | bwrap with `--unshare-all`, `--die-with-parent`, `--new-session`, resource limits; one job per session; nothing else of value in reach | Treat worker as compromised |
| **Seccomp gap** | bwrap is "not a complete sandbox" and HERA passes no seccomp filter (code shows none, Q6) | Accept for the owner's own PC (the same code would run sandboxed on the Mac anyway); **required before any friend's worker**: a seccomp filter or the per-run VM planned for 0.2 | n/a |
| Replay or duplicate results | Double credit | Epoch fence, nonce, coordinator pulls, `job_results` primary key | Yes |
| Poisoned rollouts (Stage C) | Degraded model | Reward recomputed from the oracle on the coordinator; seeded job assignment; range checks; weight-version check | Yes |
| Worker cherry-picks jobs | Biased data | Coordinator assigns jobs and seeds; result must match the job | Yes |
| Lying capability record | Wasted time | Record affects scheduling only; trust fields come from coordinator config | n/a |
| Worker floods the coordinator | Coordinator DoS | Response cap in the gateway (W4.4a); size caps on descriptors and slices; strict codec; per-worker limits | Yes |
| Free text smuggled in control messages | Repo content leaves unscanned as "public" | Fixed schema, no free strings; `label_control` re-decodes before labelling and sets its own `dhca-control:` id; job specs are labelled artifacts (section 5) | Yes |
| Label overwritten to public | Proprietary artifact sent as public | No caller-chosen label ids (`label_control`, `label_slice`); v8 `labels_artifact_mirror` trigger; `record()` writes both label rows in one transaction | Yes |
| Secret split across slices | Secret leaves in pieces | Whole-artifact scan before first transfer (`scanned_at`); slices inherit its findings | Yes |
| Worker reached via a loopback tunnel | Gate skipped | Gateway refuses a worker-kind destination with a loopback URL or `local=True` (`_decide_local` skips every check) | Yes (config check) |
| Network tampering | Injected results | mTLS with pinned certs (D2) | Yes |
| Stolen worker key or cert | Impersonation | Per-worker cert; revoke by removing the pin; keys stay out of the repo (rule 8) | Yes |
| Colluding workers | Fake agreement | No voting between workers for anything | Yes |
| Tier 3 `rpc-server` (unauthenticated, "fragile and insecure", Q7) | Remote code paths on LAN | Experiment only, outside HERA, wired LAN, public prompts, stopped afterwards | n/a |

## 8. WSL2 worker requirements (Q8)

| Area | Requirement |
|---|---|
| OS | Windows 11 22H2+; WSL2 only (not WSL1); GeForce/RTX in WDDM mode |
| GPU | Windows NVIDIA driver only; inside WSL install `cuda-toolkit` only, never `cuda` or `cuda-drivers` |
| `.wslconfig [wsl2]` | `networkingMode=mirrored`; `firewall=true` plus a Hyper-V firewall inbound rule for the worker port; explicit `memory`, `swap`, `processors` (default memory is 50% of host); `vmIdleTimeout=-1` |
| `.wslconfig [general]` | `instanceIdleTimeout=-1` (needed besides `vmIdleTimeout`, per a Microsoft engineer in WSL#13291) |
| `.wslconfig [experimental]` | `autoMemoryReclaim` = `disabled` or `gradual` (effect unverified) |
| `/etc/wsl.conf` | `[boot] systemd=true`, so the worker service starts with the distro |
| Power | Windows sleep and hibernate set to never while the worker runs |
| Files | Repos and models on the WSL ext4 filesystem (`/mnt/c` reported 3–5x slower) |
| Sandbox | `bubblewrap` installed; worker refuses to start unless `detect_mechanism()` returns `bwrap` |
| Overlay | If used, Tailscale on the Windows host, not inside WSL2 |
| Ports | Avoid ports mirrored mode never forwards (e.g. TCP 135, 1900, 2869, 5357, 5358); some VPNs are incompatible |
| Smoke test | bwrap job, GPU (`nvidia-smi`), reach from the Mac over mTLS, one job across a host sleep |

Windows workers count as less reliable for long jobs until the sleep test passes. These steps go in the W0.3 runbook.

## 9. Tier 3 time-boxed experiment (Q7, unit W4.X)

**Question.** Does llama.cpp RPC across Mac and PC beat the PC alone? For a model that fits the GPU, no: the only
published Mac + NVIDIA data (10GbE, one author) shows decode falling 43–47% when split (7B: 92 → 53 tok/s) while prefill
rose 4.2x (Q7). So test only a model that does not fit (30B-A3B MoE Q4 or dense 32B Q4), against PC-RAM offload.

**Box.** Half a day of owner time; LONG_HORIZON allows two sessions at most. Run outside HERA by hand.
1. Wired, one switch, same llama.cpp commit; log `nvidia-smi`, `ping`, `iperf3`. Mac `-DGGML_RPC=ON -DGGML_METAL=ON`.
2. WSL2 `-DGGML_RPC=ON -DGGML_CUDA=ON`. Baseline on the PC: `llama-bench`, partial offload (`-ngl` tuned, `--n-cpu-moe`
   for the MoE).
3. Split: PC `rpc-server -p 50052`; Mac `llama-bench … -ngl 99 --rpc <pc-ip>:50052`; then the reverse and
   `--tensor-split` variants. One 9B split run to confirm the ~40% penalty.
4. Ethernet and Wi-Fi; three runs each, drop the first; report pp512, tg128, memory. Close Mac apps (swap).

**Stop rule.** Drop tier 3 unless the split is at least ~1.3x faster than PC-RAM offload on the same model and reaches
~8 tok/s decode. Security: `rpc-server` has no auth; bind it to the LAN address, public prompts only, stop it
afterwards. exo, distributed-llama and Petals are skipped (no usable Mac + CUDA path, Q7).

## 10. README / BUILD_PLAN wording changes (approved by owner 2026-11-22, G4)

**Network uses after DHCA v1** (complete): `privacy/gateway.py`, the coordinator's only client; `modelhost.py`, loopback
only; `hera/worker/server.py`, worker process only: mTLS listener plus the forwarder, an HTTP client to `127.0.0.1` only
(D3).

| Where | Today | Approved |
|---|---|---|
| README rule 3 | One exception, `modelhost.py`, loopback only | Add: "The second exception is the worker program, `hera/worker/server.py`: an mTLS listener, plus an HTTP client to 127.0.0.1 only, for forwarding to a local model server. It runs only in the worker process; a test checks that no coordinator module imports `hera.worker`." |
| README rule 10 | Each member runs their own coordinator | Add: "A worker serves one coordinator, whose client certificate it pins." |
| `tests/test_network_isolation.py` | Allow-list asserted to be one file | Keep `LOOPBACK_ONLY == {"modelhost.py"}`; add a second one-file list, `WORKER_LISTENER`. |
| BUILD_PLAN 0.3 | "outbound connection over a private network" | "the coordinator connects out to the worker through the egress gateway, over mutually authenticated TLS on a private network; the worker listens, the coordinator does not" |
| BUILD_PLAN 0.3 | "(WSL2 or Linux)" | "(Linux, or WSL2 on Windows 11 22H2+ with mirrored networking; no native Windows, no WSL1)" |
| BUILD_PLAN 0.3 | — | Add: "Tiers 1 and 2 are exclusive per worker in v1." |
| BUILD_PLAN 0.4 | Two-machine split, split across homes, 80B pooled across 3+ machines | "Whole-model endpoints on the PC called as remote providers (tier 2, non-streaming at first). Splitting one model across machines is a time-boxed measurement only (tier 3); the cross-home and pooled-80B items are dropped unless that measurement passes." |
| BUILD_PLAN "Later" | Capability-aware scheduling | "Capability-aware scheduling beyond the rule table" (the rule table comes in W4.9) |
| BUILD_PLAN after 0.1 | — | Note: "A worker's check result never counts toward a verdict; hidden checks run only on the coordinator." |

## 11. Open questions and unverified claims

| # | Item | From | Who settles it |
|---|---|---|---|
| 1 | A class no remote grant can ever cover (hidden checks, receipts)? `gate.py` read 2026-11-22: only `sensitive`, and a declassified grant still opens it, so W4.4 must keep these out of `send` entirely | Q1, Q6 | W4.4 |
| 3 | Can append-only triggers be added to `task_events` without breaking existing writes? | Q2 | W4.2 test |
| 4 | stdlib `ssl` pinning on macOS and Windows; cert creation needs the `openssl` CLI | Q1 | W4.4, W0.3 |
| 5 | WSL2 kernel user namespaces with HERA's bwrap flags | Q6, Q8 | Owner smoke test |
| 6 | A long job across Windows sleep; Modern Standby; autostart without a logged-in user | Q8 | Owner smoke test |
| 7 | Seccomp filter without a third-party library (bwrap takes a compiled BPF program; building one in stdlib is my inference, not checked) | Q6 | Before any friend's worker |
| 8 | Tailscale with mirrored mode; WireGuard in WSL2 | Q1, Q8 | Only if off-LAN reach is needed |
| 9 | vLLM on WSL2; llama.cpp / vLLM client-cert support (not needed under D3's front door); exo's partitioning, Hivemind allow-lists, prime-rl stale rollouts, Ray's at-least-once wording | Q1, Q2, Q4, Q5, Q8 | Not needed for v1 |
| 10 | Lease numbers (ttl 90 s, poll 30 s, 3 attempts, 30 min cap), 15% headroom, buckets; 1 MiB slice throughput | Q2, Q3, Q4 | Measure in W4.5–W4.7 |
| 11 | Late same-epoch results: rejected in v1; worth relaxing? | Q2 | After real runs |
| 12 | Dedup gain on LoRA adapters and checkpoints | Q3 | W6 |
| 14 | Any Mac M1 Pro + consumer GPU split benchmark; 1 GbE and Wi-Fi effects; Mac usable memory (~8–10 GB, estimate) | Q7 | W4.X |
| 15 | Contents of v1 `docs/DHCA.md` and `src/hera/capability.py` (both in the unmerged bundle) | — | Coordinator, after W0.1 |
| 16 | Whether a worker may hold `jobs` and `serve` mode at once (exclusive in v1) | Q2 | After tier 2 runs |
| 17 | Scanner false findings on raw binary slices (weights, adapters) | this revision | W4.5 |

**Still open after the review** (former item 2 is settled in section 5; item 13 merged into 9)
- Owner confirms Windows 11 22H2+ on the PC before W4.4b; otherwise W4.4b first specifies `netsh portproxy` (D1).
- Diff this spec against v1 `docs/DHCA.md` once the bundle is merged (W0.1).
- W4.1: slice framing; W4.5: binary-slice scanner findings (item 17) and 1 MiB throughput (item 10).

## 12. Mapping to LONG_HORIZON units

| Unit | What it now builds |
|---|---|
| W4.1 | `dhca/protocol.py`: dataclasses for `probe`, `offer`, `poll`, `result`, `release`, `blob/has`, `blob/put`, `blob/get`; strict codec (unknown fields, wrong types, free strings, oversize rejected; 64 KiB reply cap); slice framing; `label_control` (own `dhca-control:` id, `allowed_hashes` check) and the job spec artifact (section 5). `dhca/leases.py`: the section 4 table as a pure function, coordinator side and worker self-fence side, table-driven tests |
| W4.2 | Schema next free version, expected v12 (`workers`, `capability_snapshots`, `job_leases`, `job_results`); compare-and-set acceptance; `dhca/scheduler.py` per section 3 with snapshot hash and `worker_id` tie-break |
| W4.3 | `src/hera/worker/` runtime (no network): fetch by hash, verify, run in the sandbox, refuse when mechanism is `none`, outputs as artifacts, self-fence, disposable workspace |
| W4.4 | Suggest splitting. **W4.4a** gateway client: worker-kind destination, mTLS context, pinned fingerprint, per-destination timeout, `max_response_bytes`, refusal of loopback or `local` workers (section 5 rule 6). **W4.4b** (after the owner confirms 22H2+) `worker/server.py` listener and the isolation-test change (`LOOPBACK_ONLY` kept, `WORKER_LISTENER` added) |
| W4.5 | `dhca/transfer.py`: section 5 transfer in 1 MiB slices, resumable, `blob/put` refuses offset ≠ committed `.part` size, slice labels via `label_slice`, `allowed_hashes` builder, `scanned_at` refusal, `adopt_part(expected, size)` at the end, grant helper with slice hashes; whole-artifact scan in windows; measure throughput and binary-slice scanner findings |
| W4.6 | Conformance: same check set, same results on both machines; two-process loopback version in CI |
| W4.7 | Failure tests: worker dies, poll lost, unsure offer, duplicate result, coordinator restart, stale epoch, clock jump (monotonic only) |
| W4.8 | Tier 2: `serve` mode forwarder in the worker (loopback HTTP client, `127.0.0.1` only); provider entry on the coordinator; non-streaming; gate treats it as remote |
| W4.9 | Rule table choosing local model vs worker model, recorded in `task_events`; must not assume tiers 1 and 2 run together (exclusive per worker in v1) |
| W4.X | Section 9 measurement; report only; go/stop on tier 3 |
| Prerequisites | W1.1/W1.2 (streaming store, manifests); W1.3 (v8 index with `scanned_at` and `labels_artifact_mirror`); W0.3 runbook includes section 8; gate G4 passed 2026-11-22 (D1–D5 and section 10 approved) |

**Acceptance tests from the second review** (section 5 labelling rules)

| Unit | Test |
|---|---|
| W4.1 | `label_control` has no `artefact_id` parameter; the returned id is `dhca-control:` + SHA-256 of the bytes. No call can write an `artifact:*` row: a direct `LabelStore.put` of `artifact:<h>` as public when the index says proprietary raises (v8 trigger) |
| W4.1 | A message whose artifact-hash field (e.g. the `offer`'s job spec hash, `blob/has` hash) is not in `allowed_hashes` makes `label_control` raise and write no label row; the same message with the hash allowed is labelled. `lease_nonce` is not checked against the set |
| W4.4a | `add_destination` raises for a worker-kind destination with `local=True`, and for one with a loopback URL; a worker-kind destination forced into `destinations` with `local=True` is blocked in `_decide` and `_decide_local` is never called (spy) |
| W4.5 | `label_slice` reads the bytes from the store: its label's `content_hash` equals the SHA-256 of the stored bytes at that offset; a segment with other bytes under that id is blocked (`content changed since labelling`). An offset not a multiple of 1 MiB, at or past the end, or a malformed hash raises |
| W4.5 | Transfer of an artifact with `scanned_at` `NULL` is refused before any `blob/has` or `blob/put` (no transmission log record with `decision='sent'`); after the scan it proceeds |
| W4.5 | A test secret split across the boundary of two 1 MiB slices: each slice passes the scanners alone, the whole-artifact scan finds it, and both slices are blocked (the inherited finding makes the gate permit nothing: `destination not permitted for these labels`) |
| W4.5 | `allowed_hashes` for a worker contains a public artifact, a proprietary one only while a grant names that worker, that worker's own reported outputs, and never another worker's outputs or a sensitive artifact |

## 13. Coordinator review (Fable, 2026-11-22)

**Decisions**
- **D1: agree (A).** Only option keeping every byte on the gateway path. Condition: owner confirms the PC runs Windows 11 22H2+ before W4.4b; otherwise specify the portproxy fallback.
- **D2: agree.** Pinned mTLS on the LAN; no overlay yet.
- **D3: amend.** Accept (b) plus forwarder, but the forwarder is a loopback HTTP *client* in the worker, a network use section 10 omits.
- **D4: agree**, as reworded.
- **D5: agree (No).** Worker results stay advisory.

**Fix before W4.1+ is briefed**
1. **Slice size is wrong.** Gateway `max_payload_bytes` defaults to 2,000,000 (`src/hera/privacy/gateway.py:112`); 8 MiB `blob/put` slices would be refused. Choose ~1 MiB slices (about 1,000 log records per GB) or a per-destination cap for worker-kind destinations.
2. **Open question 2 blocks W4.1:** how control messages and binary slices get labels and pass scanners under default-deny. Settle it in the brief.
3. `blob/put` must reject an offset not equal to the committed `.part` size (draft says only "appends").
4. Gateway reads response bodies uncapped; W4.4a needs a response cap for `blob/get` and results.
5. Jobs-or-serve mode on one PC means tiers 1 and 2 cannot run together; W4.9 must not assume both.
6. Diff against v1 `docs/DHCA.md` after W0.1.

**Wording for owner approval** (section 10 as drafted, plus)
- README rule 3, replacing the proposed text: "The second exception is the worker program, `hera/worker/server.py`: an mTLS listener, plus an HTTP client to 127.0.0.1 only, for forwarding to a local model server. It runs only in the worker process; a test checks that no coordinator module imports `hera.worker`."
- Isolation test: keep `LOOPBACK_ONLY == {"modelhost.py"}`; add a second one-file list, `WORKER_LISTENER`.
- BUILD_PLAN 0.3, add: "Tiers 1 and 2 are exclusive per worker in v1."

Applied to body 2026-11-22.

Second coordinator review applied 2026-11-22.

**Amendment 2026-11-23 (coordinator review of W4.1):** `label_control` lives in `src/hera/dhca/protocol.py`, not `privacy/labels.py` (moving it would make `privacy/` import `dhca/`, a cycle). It computes its own id `dhca-control:<sha256>`, accepts only closed-schema request kinds, refuses replies, and checks every artifact-hash field against `allowed_hashes` before labelling.
