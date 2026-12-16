# DACP milestone 1: design

Written 2026-12-01 against repository snapshot `26d0d50` (import of HERA `60e82f1`), branch `dacp-design`.
Design only: no production code. The ticket list is [DACP-TASKS.md](DACP-TASKS.md).

Sources: the code and docs cited by path and line; `docs/DHCA-v2.md` (D1 to D5); the research report *Device aware
local fine tuning* (cited below as "research report, 2026-12-01"). "Unverified" marks every claim that could not be
checked from this repository. No test suite was run; the only measurements are three small stdlib snippets, each
labelled "measured here".

## 1. Summary

**What is built.** A new package `src/hera/dacp/` that lets one member's coordinator fine-tune a small open-weight
model with LoRA on that member's own two or three machines, DiLoCo-style, on top of the existing DHCA worker protocol.

- A training job is a content-addressed **job manifest**. Each round the coordinator hands every free worker a
  **round lease** (an ordinary DHCA offer), the worker runs H local steps in the sandbox, and the coordinator pulls the
  result (a **B-only LoRA delta**, 1.4 to 2.8 MB) with `blob/get`.
- The coordinator screens each delta with stdlib code, measures it on its own machine in a sandboxed evaluation job,
  averages the survivors, applies a Nesterov outer step, and commits a **checkpoint** that names its predecessor.
- A second member's coordinator can take the job over from checkpoints mirrored to its machine, after re-verifying
  them itself.
- **No new wire message kind and no new listener.** DACP uses the eight DHCA request kinds unchanged
  (`dhca/protocol.py:393-397`). Everything DACP-specific travels as a labelled, scanned artifact.

**What milestone 1 proves** (section 8 has the numbers):
1. workers join and leave mid-run, and a slot is reassigned or dropped when its lease expires;
2. a deliberately corrupted worker is detected and its update rejected, in CI (simulated) and on hardware;
3. a bad round is rolled back and any earlier checkpoint can be restored byte for byte;
4. accuracy on a fixed held-out list improves over the base model;
5. bytes on the wire per accepted training step, and verification cost as a share of useful compute;
6. a second coordinator takes the job over and continues it.

**What it explicitly is not.**

| Cut from roadmap section 8 | Why |
|---|---|
| Three coordinators working together, DHT, automatic failover | A worker pins exactly one coordinator certificate and coordinators have no listener (DR1). Takeover is owner-triggered. |
| Other members' machines as training workers | The seccomp gap (`docs/DHCA-v2.md:344`) is still open. Workers are each member's own machines. Another member only lends storage (a mirror that runs no job). |
| Public internet, NAT traversal | D2: LAN first (`docs/DHCA-v2.md:64-68`). |
| Signed receipts | The stdlib has no public-key signature. Who sent a result is already proven by the pinned mTLS pull; correctness is never proven by a signature (D5). Deferred until credits need third-party audit. |
| Credits and economy, TEEs, mixture of experts, gradient compression | Out of scope; deltas are megabytes, so full precision costs little. |
| Confidential data | Job creation refuses any input that is not labelled `public` (DR6). |
| Promotion of the adapter to "incumbent" in the experiment ledger | `evaluations` rows need an oracle receipt (`store/db.py:324-327`). Building oracle checks for model evaluation is unit W5.B3. M1 reuses the pure rule `experiments.promotion.decide` and records its result as ledger events, but writes no `decisions` row. |
| Resuming a half-finished round on another machine | A worker's workspace is deleted when its job ends (`worker/runtime.py:310-311`). A lost round costs one worker H steps; DiLoCo lost 2.1% quality with half of all updates dropped (research report, 2026-12-01). |
| Heterogeneous ranks, quantized bases, time-boxed rounds | Each needs maths or measurements M1 does not have (DR4, DR7). |

## 2. Decision records

Format as `docs/DHCA-v2.md` section 2. Every record ends with a blank owner line. A ticket marked `BLOCKED-ON: DRn`
is skipped by Codex until that line is filled in.

### DR1: several coordinators versus rule 10

Facts from the code:
- A worker trusts one coordinator. `WorkerConfig.coordinator_cert` is "exactly one certificate, the only trust anchor
  loaded" and `coordinator_pin` is its SHA-256 (`worker/server.py:105-110`). Every connection whose client certificate
  does not hash to the pin is closed before a byte is read (`worker/server.py:9-13`, `223-241`).
- A coordinator has no listener: the only listener is `worker/server.py` (`tests/test_network_isolation.py:11-13`), and
  no coordinator module may import `hera.worker` (`tests/test_worker_server.py:190-192`). D1 is approved
  (`docs/DHCA-v2.md:29`).
- So two coordinators cannot talk to each other, and a second coordinator cannot drive the first one's workers.
- A worker's output can never be forwarded to another worker: `allowed_hashes` skips every artifact whose origin is
  another worker (`dhca/transfer.py:372`).
- Coordinator arithmetic in pure Python on IEEE doubles, stored as float32, gives the same bytes on every machine, so a
  second coordinator can recompute a checkpoint and compare hashes.

| Option | What it means | Rule 10 / rule 3 | Failure handling | Cost |
|---|---|---|---|---|
| A. Shared coordinator service or shared key | One authority for the group | Breaks rule 10 | Automatic | Not acceptable |
| B. Coordinators listen and replicate to each other (Raft-like), DHT | Roadmap section 2 as written | New listener on the machine that holds keys: breaks D1 and rule 3 | Automatic | Large; consensus among 4 home machines that sleep |
| C. Workers pin several coordinators | Any coordinator can drive any worker | Breaks "a worker serves one coordinator" (`README.md` rule 10 wording); a stale coordinator could issue leases, so epochs would need a shared order | Automatic in principle | Changes the fencing model of `dhca/leases.py` |
| **D. Independent coordinators; checkpoint mirror; owner-triggered takeover** | Each member runs a whole job alone. Coordinator A pushes each checkpoint to a *mirror*: an ordinary worker program on member B's machine, paired to A, in a new mode that stores blobs and runs nothing. If A is gone, B's owner imports the mirrored chain into B's coordinator, which re-verifies it and continues with B's own workers on a forked lineage | Fits both: A dials the mirror through its gateway like any worker; B reads local files | Manual (`hera dacp import`); no automatic failover | Small: one worker mode, two commands |

**Recommendation: D.** "Several coordinators" in milestone 1 means: several independent coordinators, each the only
authority over its own job, that **replicate checkpoints and cross-verify, with no shared authority**.
- **Replication.** After each commit A uploads the new objects to every mirror with the existing `transfer.upload`,
  then a small `dacp/head` record last.
- **Mirror mode.** New `mode = "mirror"` in `worker/server.py`: answers `probe` and `blob/*`; refuses every `offer`
  with `wrong_mode`. No code from A ever runs on B's machine, so the seccomp gap does not apply to a mirror.
- **Takeover.** B's owner runs `hera dacp import --mirror-store PATH`. B treats everything there as a claim (D5
  extended to coordinators). It checks every hash, strictly decodes every record, follows the predecessor links to the
  genesis checkpoint, recomputes every aggregation from the mirrored deltas and requires byte-identical state, then
  runs its own held-out evaluation. It adopts the newest checkpoint that passes and writes a `dacp/handover` record.
- **Fork, not merge.** B's first new checkpoint has `lineage = imported lineage + 1` and B's `coordinator_id`. If A
  returns, A's chain and B's chain are two forks. Nothing merges them in M1.
- **Canonical head** (each coordinator decides alone, deterministically): among the checkpoints of a job that *this*
  coordinator has verified, the one with the greatest `round`; ties go to the greatest `lineage`, then to the
  lexicographically smallest checkpoint hash.
- README rule 10 wording to add: "A mirror is a worker that stores checkpoints for another member's coordinator and
  runs no job."

**Unverified.** That pure-Python aggregation is bit-identical on macOS arm64 and Linux x86_64 (expected from IEEE 754
and CPython; T06 pins it with fixed vectors, and CI runs both). Mirror upload throughput for a base model (1 to 3 GB in
1 MiB slices): not needed, because the mirror never receives the base model, only its hash.

Owner decision: Approved as recommended (Connor, 2026-12-02 00:22 EST, "approve all").

### DR2: where training libraries live (rule 1)

Facts: `pyproject.toml` has `dependencies = []` and one extra, `dev`. Boundaries are `Protocol`s in `interfaces.py`.
The worker accepts only `command` job specs and chooses nothing about argv (`worker/server.py:405-423`). The sandbox
makes the Python prefix readable (`sandbox.py:122-127`, `176-177`) but denies reads under `/Users` and the home
directory (`sandbox.py:173-175`), which is where an editable install's source lives.

| Option | Isolation | Worker-side risk | Cost |
|---|---|---|---|
| **A. In-tree edge modules** `src/hera/dacp/trainer/{mlx,torch}_backend.py` behind a new `interfaces.TrainerBackend`, imported lazily, installed by extras `dacp-mlx` / `dacp-cuda`; run only as `python -m hera.dacp.trainer` inside `sandbox.run` | Import allow-list test: third-party names appear only in those two files, inside functions | The worker builds argv itself from a fixed table; the coordinator supplies data, never code | Two extras; one static test |
| B. Separate distribution `hera-dacp-trainers` | Strongest packaging boundary | Same as A | A second repository and release for four users |
| C. Trainer shipped by the coordinator as a job artifact (a `command` job) | None new | A coordinator-chosen script runs with GPU access on the worker: the "malicious job manifest" threat at its worst | Smallest |

**Recommendation: A.** Coordinator maths (aggregation, screening, gate) stays stdlib (`array`, `struct`, `math`,
`hashlib`). The one thing the stdlib cannot do is run the model. **Loss and accuracy are therefore measured by a
sandboxed job on the coordinator's own machine** (`dacp/localrun.py`, which calls `sandbox.run` directly and does not
import `hera.worker`), and only the integers it reports feed the deterministic verdict code. This is the same shape as
the oracle running pytest and reading results: a third-party program is the instrument, the model is the subject, and
neither is the judge (rule 5).

**Unverified.** Exact package versions. T33 and T34 record the pins from the owner's working installs; none is
invented here. Whether PyTorch MPS beats MLX on the M1 Pro (one blog measured 2.2 to 5.7 times; research report,
2026-12-01): measure first, MLX is the default.

Owner decision: Approved as recommended (Connor, 2026-12-02 00:22 EST, "approve all").

### DR3: GPU access inside the sandbox

Facts from the code:
- macOS profile starts with `(allow default)` (`sandbox.py:181`), then denies network, POSIX shm, mach-register,
  preference writes, the pasteboard, file writes and file reads under the home roots (`sandbox.py:182-202`). **IOKit
  and all other mach lookups are open today**, which is exactly open bug SANDBOX-1 (`OPEN-BUGS.md`, keychain through
  securityd). So Metal probably works in today's profile, and will stop working when SANDBOX-1 is fixed by denying
  mach lookups, unless the two rules below are added.
- bwrap: `--unshare-all`, read-only `/usr /bin /sbin /lib*`, then `--proc /proc --dev /dev --tmpfs /tmp`
  (`sandbox.py:234-244`). A fresh `/dev` has no GPU node.
- Limits: `cpu_s = 300` and `memory_mb = 2048` by default (`sandbox.py:61-66`); `RLIMIT_AS` is enforced on Linux
  (`sandbox.py:315-316`). A training job needs both lifted. A job spec cannot unset `memory_mb` (integers ≥ 1 only,
  `inference/__init__.py:243`).
- `LocalWorkerRuntime` passes no `read_only`, `env` or device option to `sandbox.run` (`worker/runtime.py:286-287`).

Evidence (research report, 2026-12-01): MLX hard-aborts when Metal is hidden. A community profile adds exactly
`(allow iokit-open (iokit-user-client-class "AGXDeviceUserClient"))` and
`(allow mach-lookup (global-name "com.apple.MTLCompilerService"))`, tested on an M4 only; shader caches stay blocked.
In WSL2 the GPU is `/dev/dxg` with libraries under `/usr/lib/wsl/lib`, not `/dev/nvidia*`; no published example runs
CUDA under bwrap on WSL2.

| Option | Change | Risk |
|---|---|---|
| A. Run training outside the sandbox | None | Breaks the fixed constraint; rejected |
| **B. An opt-in `gpu=` argument on `sandbox.run`**, default off, with the narrowest known rules per platform | macOS `gpu="metal"`: the two rules above, placed after every mach or IOKit deny. WSL2 `gpu="wsl-cuda"`: `--dev-bind-try /dev/dxg /dev/dxg` right after `--dev /dev`; `--ro-bind-try /usr/lib/wsl /usr/lib/wsl`; `LD_LIBRARY_PATH=/usr/lib/wsl/lib` | Both untested on this hardware |
| C. Wait for the per-run VM of milestone 0.2 | None now | No GPU training in M1 |

**Recommendation: B, gated by a preflight.**
1. `gpu` is never chosen by the coordinator. The worker's own config says which value it uses, and only for the
   `train` workload.
2. The base model directory is passed as `read_only` (it lifts the `/Users` deny for that path only,
   `sandbox.py:177`, `200-201`).
3. For `train` jobs the worker sets the limits itself: `memory_mb=None`, `cpu_s = wall_s × cpu_cores`,
   `max_file_mb=4096`.
4. **Preflight before any round**: a `train` job with entry `preflight` runs a tiny GPU computation *inside* the
   sandbox and returns a `dacp/preflight` record. A worker without a passing preflight for the job's base model gets
   no round lease.
5. Order with SANDBOX-1: T14 depends on the SANDBOX-1 fix. If that fix adds `(deny mach-lookup)` or `(deny iokit*)`
   lines, the GPU allows must be emitted after them (last match wins, `sandbox.py:166-167`).
   (Architect note, 2026-12-02: T14 is split. This point binds T14b, the Seatbelt half. T14a adds only the bwrap
   half, `gpu="wsl-cuda"`, and leaves the Seatbelt profile byte-identical, so it does not wait for SANDBOX-1.
   Until T14b lands, `"metal"` is not a value `sandbox.run` accepts.)

**Unverified, to be measured by the opt-in live-device checks:** the two Seatbelt rules on an M1 Pro (fallback class
`IOGPUDeviceUserClient` named by the research report); whether `(deny ipc-posix-shm*)` (`sandbox.py:187`) breaks MLX;
`/dev/dxg` inside a user namespace with `--unshare-all`; whether the recursive `--ro-bind /usr /usr` already carries
the `/usr/lib/wsl` mounts; whether CUDA needs `/sys`. Native-Linux NVIDIA (`/dev/nvidia*`) and ROCm are not designed.
Raising `iogpu.wired_limit_mb` needs sudo and is never done.

Owner decision: Approved as recommended (Connor, 2026-12-02 00:22 EST, "approve all").

### DR4: delta format and outer optimiser

Facts (research report, 2026-12-01): averaging LoRA `A` and `B` separately is wrong (the mean of products is not the
product of means). Exact options are stacking (rank grows), SVD re-factoring (not practical in stdlib), or **FFA-LoRA**:
freeze `A` as a shared random matrix, train only `B`, and plain averaging of `B` is exact with half the payload. A
LoRA-specific poisoning attack hides in the product of `A` and `B` and evaded norm and spectral checks (0 to 1.2%
detection); a frozen `A` removes that route. PEFT and mlx-lm store transposed layouts and mlx-lm's `scale` defaults to
20. DiLoCo: outer Nesterov, learning rate 0.7, momentum 0.9, H of 100 to 500.

Measured here (pure Python 3.13, one x86_64 core, 688,128 float32 values = rank 8 on q and v of a 28-layer,
1536-wide model): mean of 3 deltas 0.07 s; Nesterov step 0.10 s; coordinate-wise median 0.11 s; three norms 0.08 s;
generating `A` from SHA-256 0.13 s; SHA-256 at 775 MB/s.

| Option | Exact in stdlib | Payload per slot-round | Notes |
|---|---|---|---|
| Full LoRA (A and B), average factors | No (biased) | 2× | Rejected |
| Full LoRA, average products, SVD | Needs SVD | 2× | Rejected for M1 |
| Pseudo-gradient of full weights | Yes | Gigabytes | Rejected |
| **FFA-LoRA: B-only delta, A from a coordinator seed** | Yes | 1× | Recommended |

**Recommendation.**
- **Adapter.** Rank 8, `scale = alpha / r = 2.0` written explicitly, targets `q_proj` and `v_proj` on every layer,
  `B` initialised to zero. All of this is in the job manifest; a worker cannot change it.
- **A.** Generated once by the coordinator from the job seed with SHA-256 in counter mode (section 4.4), uniform in
  ±1/√fan_in, written as a hashed file and shipped to every worker, so both backends load identical bytes.
- **File format `HDT1`** (section 4.3): our own canonical float32 container (magic, canonical JSON header, raw
  little-endian data, sorted names, PEFT orientation `B = [out, r]`, `A = [r, in]`). One tensor set has one byte
  encoding, which content addressing needs; safetensors allows several.
- **Delta** = `B_after − B_before`, float32, full precision.
- **Outer step** (exact arithmetic in section 5.3): `v' = μ·v + Δ̄`, `θ' = θ + η·(Δ̄ + μ·v')`, η = 0.7, μ = 0.9.
- **Inner optimiser.** AdamW, state reset every round, so a worker is stateless and can join or leave between rounds.
- **Aggregator.** Plain mean of the screened, clipped deltas (DR5 explains why not median or Krum).

**Unverified.** FFA-LoRA with a DiLoCo outer step has no published test (research report, 2026-12-01). Resetting
AdamW every round (DiLoCo keeps inner state) may cost quality; H = 50 is below DiLoCo's tested range. Section 8
measures both against a single-machine baseline before the numbers are trusted. The inner learning rate (2e-4) is a
starting value.

Owner decision: Approved as recommended (Connor, 2026-12-02 00:22 EST, "approve all").

### DR5: verification strategy and cost budget

Facts (research report, 2026-12-01): with 4 clients and 1 attacker Krum is invalid, Bulyan is invalid at 6 or fewer,
and trimmed mean equals the median; ALIE defeats median, trimmed mean, Krum and Bulyan while plain averaging held up
best. INTELLECT-1 verified nothing; INTELLECT-2 used seeded data assignment, bounds, schema and SHA-256.
Proof-of-Learning has been spoofed; exact re-execution (Verde) works only on CUDA in fp32 at 67 to 374% overhead.
A second worker's agreement is still a claim. Public data means the coordinator can recompute and evaluate.

| Layer | What | Decides acceptance? | Cost |
|---|---|---|---|
| 1. Integrity | Lease epoch and nonce, exact byte size, strict `HDT1` decode, expected names and shapes, all values finite, value and norm caps, receipt matches the round | Yes (hard) | Negligible, stdlib |
| 2. Seeded assignment | The shard a slot trains on is derived from the job seed, never chosen by the worker | Yes (by construction) | Negligible |
| 3. Per-delta probe | The coordinator's own sandboxed job measures loss of `θ + Δᵢ` on a probe set and a wrong-label canary set it never sends to any worker | Yes | n × 96 forward passes per round |
| 4. Spot-check recompute | With probability 1/4 per round, the coordinator's evaluator re-runs one randomly chosen slot in full and compares deltas by relative L2. The draw is an HMAC under a key that never leaves the coordinator, made after the deltas are collected | Yes | One slot per 4 rounds |
| 5. Hygiene statistics | Clip each delta to 2× the median norm; log cosine to the mean | No (logged; clipping only bounds influence) | Negligible |
| 6. Round gate | The aggregate must not be worse than the current head on the probe set beyond a tolerance, must not fit the canary, must stay inside a drift budget and a regression budget; otherwise the round is rolled back | Yes | 128 forward passes per round |
| 7. Final gate | `experiments.promotion.decide` on per-item held-out verdicts, candidate against the base model | Reported, not enforced (see cuts) | 200 forward passes every 5 rounds |

**Recommendation: all seven layers, with two rules about tolerances.**
- Every numeric tolerance (probe, canary, regression, drift, spot-check L2) starts in **calibration mode**: the
  manifest field `enforce = false` makes layers 3, 4 and 6 compute and record "would reject" without acting. The owner
  runs honest Mac and CUDA rounds, reads the recorded spread, sets the tolerances, and only then creates a job with
  `enforce = true`. Layer 1 is always enforced.
- **A rolled-back round restarts the momentum.** An outer step with momentum 0.9 overshoots, and a gate that
  refuses regressions would then refuse the same overshoot again and again. Simulated here on the toy objective of
  T29 (3 honest workers, 30 rounds): keeping the momentum after a rollback, 29 of 30 rounds are rolled back and the
  run stalls; setting the momentum to zero for the round after a rollback, 1 round is rolled back and the loss falls
  to 10⁻¹⁴ of its start. So the rule is: the round after a ROLLED_BACK round starts from the head state with zero
  momentum, and its checkpoint records `momentum_reset = true`. This is function-value adaptive restart, a known
  technique for accelerated methods (from memory, unverified citation: O'Donoghue and Candès, 2012).
- **The round gate guards against gross regressions; it does not demand that loss falls every round.**
  `round_tol_e6` must sit above honest noise, which is one more reason it is calibrated and not guessed.
- **A lazy worker is caught only by the spot check.** A zero delta does not make the probe worse, so layer 3 accepts
  it. At a rate of 1 in 4 a persistently lazy worker is caught within 4 rounds on average; until then it only dilutes
  the mean. There are no credits to steal in M1.
- **Cost budget:** at most 25% of useful compute, counted in forward-pass equivalents. With n = 3, H = 50, batch 8
  (one training step ≈ 3 forward passes, a rough figure): useful ≈ 3,600 per round; probe 288 + gate 128 + spot check
  300 + held-out 40 ≈ 756 ≈ 21%. Wall-clock share is larger when the coordinator's machine is the slower one, plus one
  model load per evaluation job: measured in section 8, target 25%, fail above 35%.

**Unverified.** Every tolerance value. Whether the wrong-label canary separates a label-flipping worker from honest
noise at n = 2. The 3× forward-equivalent figure.

Owner decision: Approved as recommended (Connor, 2026-12-02 00:22 EST, "approve all").

### DR6: privacy label of deltas and checkpoints

Facts: a LoRA update reveals training-set membership almost perfectly (AUC 1.0 from one round; research report,
2026-12-01). The gate permits nothing remote for an unlabelled artifact or one with any restricted finding
(`privacy/gate.py:22`). A downloaded worker output takes the strictest class of the job's inputs
(`dhca/transfer.py:660-682`; parents from `inference.label_parents`, `inference/__init__.py:320-325`). An artifact is
scanned whole before its first transfer (`dhca/transfer.py:283-305`). Control headers are scanned through typed
placeholders (`privacy/control_scan.py:39-49`); artifacts are scanned as raw bytes.

Measured here with `default_scanners()`: a JSON object holding one random SHA-256 hex value is blocked 40 times in
20,000; an 8-member `hera-tree/1` manifest 47 times in 3,000; 20 random float32 windows of 1 MiB, never. So a DACP
record that names hashes would be unsendable about once in 500 per hash, permanently (appendix A, F1).

| Question | Options | Recommendation |
|---|---|---|
| Label of a delta | (a) always public; (b) strictest of its inputs; (c) always one class stricter | **(b)**, the existing `derive` rule: job manifest, round spec, state, shard and base model are the parents |
| Label of a checkpoint, bundle, state file | same | **(b)** with parents = the deltas aggregated and the previous state; kind `checkpoint`, origin `local:dacp` |
| What M1 allows | (a) any class with grants; (b) public only | **(b)**: `hera dacp job create` refuses unless base model, token files and held-out list are all indexed as `public`. Refused in code, default-deny, because a delta leaks its data |
| Hashes inside record artifacts versus the scanners | (a) salt: every coordinator-written DACP artifact has an integer `salt`, increased until the gateway's own scanners pass its bytes; worker-written hashes never appear in an outbound artifact; (b) a typed scan copy for artifacts inside `privacy/`; (c) encode hashes with letters only | **(a)**: no change to `privacy/`, scanners untouched, same idea as `dispatch._draw` (`dhca/dispatch.py:204-212`). A dirty hash that cannot be salted away (a base model file) fails loudly with the fix: install the model on the worker by hand |

**Unverified.** Scanner false findings on real adapter bytes beyond the 20 MiB sampled. If a state file is ever
blocked, the round is rolled back as `unsendable` and retried.

Owner decision: Approved as recommended (Connor, 2026-12-02 00:22 EST, "approve all").

### DR7: cross-backend numerics

Facts (research report, 2026-12-01): bitwise-equal training exists only on one CUDA machine in fp32 with special
kernels. No study compares MLX and CUDA LoRA training. MLX 4-bit and bitsandbytes NF4 are different quantizers, and a
QLoRA adapter learns to correct its own base's quantization error. The M1 probably lacks native bf16 GPU maths. TOPLOC
calibrated honest cross-GPU noise before fixing a threshold (worst honest error 28 against a threshold of 38).

| Option | Reproducible means | Cost |
|---|---|---|
| A. Bitwise equality | Identical delta hashes | Impossible across vendors |
| B. Same quantized base on both | n/a | Quantizers differ; rejected |
| **C. Same unquantized fp16 base, fp32 adapter and deltas, tolerance-based comparison** | (1) Coordinator arithmetic is bitwise reproducible. (2) Worker training is *statistically* reproducible: same seed, shard, `A` and state give deltas within a calibrated relative L2, and probe losses within a calibrated gap | One calibration run |

**Recommendation: C.** One model of 0.5B to 1.5B parameters, the same fp16 weight files (same tree hash) on both
machines, fp16 compute on the Mac, fp16 or fp32 on CUDA, float32 `B`, `A`, deltas and accumulation. CUDA determinism
flags stay off (about 1.6× cost). Evaluation always runs on the coordinator's machine, so two candidates are always
compared on one backend. Tolerances are measured, never guessed (DR5).

**Unverified.** The size of honest Mac-versus-CUDA divergence after H steps: this is the main risk of the milestone.
If relative L2 after 50 steps is large (say above 0.5), layer 4 cannot tell lazy from honest across backends, and
spot checks must then be compared against a same-backend recompute only.

Owner decision: Approved as recommended (Connor, 2026-12-02 00:22 EST, "approve all").

### DR8: model, dataset and task for milestone 1

Facts (research report, 2026-12-01): an M1 Pro with 16 GB has about 11 GB usable and runs 0.5B to 1.5B at 16-bit in
3.5 to 7.1 GB; it cannot train above 1.5B while the owner's 9B inference server is loaded. The code needs a task where
a deterministic checker gives one PASS or FAIL per held-out item, because `promotion.decide` consumes
`(task_id, verdict)` pairs (`experiments/promotion.py:61-72`, `122`).

| Option | Per-item verdict | Evaluation cost | Corruption demo |
|---|---|---|---|
| Next-token loss on a public text corpus | None (loss only) | Low | Weak |
| Free-text answers with exact match | Yes | High (generation) | Medium |
| **Classification written as text: a prompt, then one label token from a closed set** | Yes: argmax over the label tokens equals the answer key | One forward pass per item | Strong: a label-flipping worker lowers loss on the wrong-label canary |

**Recommendation.** A text-classification dataset with a public licence and 4 to 14 classes, in the neutral file
format of section 4.5, with a 0.5B instruct model in fp16 (first choice Qwen2.5-0.5B-Instruct; 1.5B as the second
run). The code is dataset-agnostic: the owner supplies `{id, text, label}` lines and a prompt template.

**Unverified.** The licences of the model and of any dataset (owner to confirm before download; DBpedia-14 and
Banking77 are candidates, neither checked here). The model's width and layer count (896 and 24 assumed for sizes).

Owner decision: Approved as recommended (Connor, 2026-12-02 00:22 EST, "approve all").

## 3. Architecture

### 3.1 Components

New code, all under `src/hera/dacp/`:

| Module | Pure? | Role |
|---|---|---|
| `records.py` | yes | Closed-schema record artifacts and their strict codec (section 4.2) |
| `tensorfile.py` | yes | `HDT1` float32 container and `HTK1` token file (sections 4.3, 4.5) |
| `seeds.py` | yes | SHA-256 stream, `A` values, shard order, spot-check draw (section 4.4) |
| `aggregate.py` | yes | Norms, clipping, mean, median, outer step (section 5.3) |
| `verify.py` | yes | Screening verdicts from integers (section 5.2) |
| `gate.py` | yes | Round gate and final gate; calls `experiments.promotion` |
| `rounds.py` | yes | Round and slot state machine (section 4.7) |
| `eligibility.py` | yes | Yield policy and per-device settings policy (section 7) |
| `store.py` | no | Schema v15 tables |
| `checkpoints.py` | no | Build, verify and walk checkpoint chains; canonical head |
| `labels.py` | no | Record and label coordinator-written artifacts; salt-until-clean |
| `localrun.py` | no | Run a trainer entry on this machine through `sandbox.run` |
| `coordinator.py` | no | The round driver |
| `mirror.py` | no | Replicate to mirrors; import and take over |
| `sim.py` | yes | End-to-end simulation with the fake trainer |
| `cli.py` | no | `hera dacp ...` |
| `trainer/__main__.py`, `trainer/core.py` | stdlib | Entry point run inside the sandbox |
| `trainer/fake_backend.py` | stdlib | Deterministic toy trainer |
| `trainer/mlx_backend.py`, `trainer/torch_backend.py` | third-party, lazy | The only files that name an ML library |

Hooks in existing modules (each is one ticket; nothing else outside `dacp/` changes):

| File | Hook | Ticket |
|---|---|---|
| `tests/test_network_isolation.py`, `tests/test_authority_isolation.py`, new `tests/test_dacp_boundaries.py` | DACP boundaries | T01 |
| `dhca/protocol.py` | Public aliases of the codec building blocks (names only); `mode` enum gains `mirror` | T02, T16 |
| `interfaces.py` | `TrainerBackend` Protocol | T12 |
| `inference/__init__.py` | Workload `train` in the job spec | T13 |
| `sandbox.py` | `gpu=` argument | T14a (bwrap, `wsl-cuda`), T14b (Seatbelt, `metal`, after SANDBOX-1) |
| `worker/runtime.py`, `worker/server.py` | `train` plan with fixed argv, GPU option, model directory, listed outputs, yield flag | T15 |
| `worker/server.py`, `dhca/scheduler.py:113` | `mirror` mode | T16 |
| `dhca/dispatch.py` | `Job.pin_worker` and `Job.expect_sizes`; `start` / `advance` split of `run_job`; `train` specs; output size check before download; `censor(run)` | T17 |
| `store/db.py` | `SCHEMA_VERSION = 15` and its migration | T10 |
| `artifacts/index.py` | `REFERENCING_TABLES` gains the v15 columns | T10 |
| `capability.py` | Thermal state, free GPU memory by backend | T31 |
| `cli.py` | `dacp_cli.add_parser(sub)` and its dispatch, as `setup_wizard.add_parser(sub)` at `cli.py:182`; `artifact gc --apply` refuses while a DACP run holds its lock (`cli.py:1575`) | T28, T25 |
| `dhca/sim.py` | `--scenario dacp-*` delegates to `dacp/sim.py` | T29 |
| `pyproject.toml` | Extras `dacp-mlx`, `dacp-cuda` | T33, T34 |

### 3.2 Data flow

```
 coordinator A (member A's Mac)                     worker w1 (A's PC, WSL2)      worker w2 (A's Mac, local job)
 ─────────────────────────────                      ─────────────────────────     ──────────────────────────────
 job create ─ manifest, A file, genesis ckpt
      │
 round r: build per-slot input tree
      │  blob/has, blob/put (1 MiB slices) ───────────────► store
      │  offer(job_spec_hash) ────────────────────────────► lease slot ─► sandbox.run(gpu) ─► trainer: H steps
      │  poll every 30 s ◄──────────────────────────────── running | done | failed
      │  result ◄─────────────────────────────────────────  record, stdout, stderr, out/delta.hdt, out/receipt.json
      │  blob/get ◄───────────────────────────────────────  delta (exact expected size)
      │  release
      ▼
 verify.screen (stdlib) ─► localrun: eval of θ+Δi (sandboxed, own machine) ─► verify.probe verdicts
      ▼                                  ▲
 aggregate (stdlib) ─► localrun: eval of θ' ─► gate ─► commit checkpoint r  or  roll back
      │                                                                 │
      │  every 4th round on average: localrun recompute of one slot     ▼
      ▼                                                       experiment ledger events, dacp tables
 mirror.replicate: blob/put new objects, then dacp/head ──► mirror m (member B's machine, mode = mirror)
                                                                    │  (local files, no network)
                                             coordinator B: hera dacp import ─► re-verify ─► continue with B's workers
```

Every arrow that crosses machines is a `Gateway.send` (`dhca/dispatch.py:726-748`), so labels, scanners, the gate
and the transmission log apply unchanged.

### 3.3 Reuse, by name

| Need | Existing function |
|---|---|
| Lease state machine, fencing | `dhca.leases.coordinator_step`, `worker_step`, `LeaseConfig` |
| Lease rows, exactly-once acceptance | `dhca.scheduler.save_lease`, `load_lease`, `accept_result` |
| Sending and collecting one job | `dhca.dispatch.Dispatcher` (with the T17 hooks), `Job`, `JobOutcome`, `new_job_id`, `wire_task_id` |
| Transfer | `dhca.transfer.upload`, `download`, `allowed_hashes`, `scan_artifact`, `record_worker_output` |
| Control labels | `dhca.protocol.label_control` |
| Worker reliability | `dhca.reliability.record_outcome`, `estimates` |
| Pairing and certificates | `dhca.pairing`, `hera pair`, `hera worker pair`, `certs.make_keypair` |
| Store, trees, index, pins, gc roots | `artifacts.store.LocalArtifactStore`, `artifacts.manifest.put_tree` / `load_tree` / `materialize`, `artifacts.index.record` / `pin`, `REFERENCING_TABLES` |
| Ledger | `experiments.store.create` (kind `diloco`) / `link` / `append`, `experiments.records.add_contribution` (role `train-shard`) |
| Gate statistics | `experiments.promotion.decide`, `sign_test_p`, `Evidence`, `Thresholds` |
| Held-out list format | `experiments.read.heldout_tasks` (`hera-heldout/1`) |
| Sandbox | `sandbox.run`, `Limits`, `detect_mechanism` |
| Wire accounting | `transmissions.bytes` by `task_id` (`privacy/translog.py:20-41`) |
| Deterministic draws in simulation | `dhca.sim.draw_permille`, `SimWorker` profiles |

## 4. Protocol

### 4.1 No new control message

Adding a request kind means changing `MESSAGES` (`dhca/protocol.py:393-397`) and the gateway's scan table, which
must stay equal at import (`dhca/protocol.py:527-538`, `privacy/control_scan.py:39-49`). Milestone 1 needs none:

| DACP concept | Carried by | Labelled through |
|---|---|---|
| Job manifest, round spec, shard, state, `A` | Artifacts in the slot's input tree, sent by `blob/put` | `artifact:<hash>` label from `dacp.labels.record`; each slice by `transfer.label_slice` |
| Training-round lease | `offer` naming the `train` job spec | `label_control`: the job spec hash must be in `allowed_hashes` |
| Heartbeat | `poll` | `label_control` |
| Delta upload | `result` lists it; the coordinator pulls it with `blob/get` | `label_control` with `reported=[reply]` (`dhca/transfer.py:381-396`) |
| Receipt | A file in the output tree, pulled the same way | same |
| Checkpoint announcement, handover | Artifacts pushed to a mirror with `blob/put` | as the first row |
| Shard assignment | Derived from the job seed (section 4.4); the shard file is in the input tree | as the first row |

`label_control` is used exactly as today. No field of any DACP record is ever copied into a control header.

### 4.2 Record artifacts

Records use the same building blocks as the wire codec (`_Kind`, `_f`, `_Message`; exported under public names by
T02): integers, booleans, closed enums, 64-hex hashes, UUIDs, worker-id-shaped names, version numbers. **No free
string, no float.** Reals are scaled integers (`_e6` = millionths, `_milli` = thousandths). Canonical JSON with
reserved keys `kind` and `v` (`RECORD_VERSION = 1`); `decode` refuses anything that does not re-encode byte for byte.
Every coordinator-written record has `salt` (integer 0 to 4095).

**Field-name rule (architect answer, 2026-12-02).** No field name of any record, at any nesting depth, may contain
`password`, `passwd`, `secret`, `token`, `api_key`, `apikey` or `api-key`, in any letter case. These are the key
words of the gateway's secret scanner (`privacy/scanners/secrets.py`, rule `secret:generic_assignment`): a JSON key
containing one of them, followed by a value of 8 or more characters (a 64-hex hash, a list of ids, a long number),
is read as an assigned secret. The finding is restricted, the artifact can then never be sent, and a salt cannot
help because the key name is the cause. The scanner is not changed (DR6, option (a): nothing in `privacy/` is
touched); the records are named around it. `records.register` refuses a class that breaks the rule, and
`tests/test_dacp_labels.py` fails if the scanner's key-word list and `records.CREDENTIAL_WORDS` ever differ.
This is why the manifest says `train_set` and `label_ids`, the receipt `tok_count`, and the preflight `tok_per_s`
and `vocab_probe` (first drafts: `tokens_train`, `label_tokens`, `tokens`, `tokens_per_s`, `tokenizer_probe`).
File names (`out/tokens.tok`, `shard.tok`) and the entry name `tokenize` are not JSON keys followed by `:` and do
not trip the rule (tested). `RECORD_VERSION` stays 1: no record of the first drafts was ever stored outside a test.

Columns below: C = content-addressed (the record is an artifact named by its SHA-256); "Fence" = what stops replay.

| Record `kind` | Cap | Writer | C | Expiry | Fence |
|---|---|---|---|---|---|
| `dacp/job` | 16 KiB | coordinator | yes | none (a job is its hash) | `job_id` UUID; every other record names the manifest hash |
| `dacp/round` | 4 KiB | coordinator | yes | the lease's ttl | names job, round, slot, attempt, base checkpoint and state hash; the lease epoch and nonce fence the delivery |
| `dacp/receipt` | 4 KiB | worker | yes | none | must name the round spec hash and state hash of the slot's current lease; accepted once (`job_results` primary key) |
| `dacp/preflight` | 4 KiB | worker | yes | used only within the coordinator process run that fetched it | names the base model tree hash |
| `dacp/eval` | 4 KiB | coordinator | yes | none | n/a (local) |
| `dacp/eval-report` | 64 KiB | coordinator's own sandboxed job | yes | none | names the request hash |
| `dacp/checkpoint` | 16 KiB | coordinator | yes | none | names predecessor and round; `round` must be predecessor's + 1 |
| `dacp/head` | 4 KiB | coordinator | yes | superseded by a greater `seq` | `seq` strictly increasing per job and coordinator |
| `dacp/handover` | 4 KiB | importing coordinator | yes | none | names both checkpoints and the new lineage |

"Signer" for every row: none. Authenticity is the pinned mTLS channel on which the bytes were pushed or pulled, plus
the content hash recorded in SQLite at acceptance. A mirror store holds only what the pinned coordinator put there.

**`dacp/job`** (the job manifest)

| Field | Type | Meaning |
|---|---|---|
| `job_id` | UUID | drawn with `dispatch.new_job_id` |
| `coordinator_id` | WORKER_ID pattern | the owner's short name for this coordinator |
| `created_ms` | int | wall clock, audit only |
| `seed` | NONCE (64 hex) | public job seed |
| `base_model` | ARTIFACT_HASH | tree manifest of the fp16 model directory |
| `train_set`, `eval_sets`, `heldout_list` | ARTIFACT_HASH | `HTK1` train file; `HTK1` file with sets `probe`, `canary`, `regress`, `heldout`; `hera-heldout/1` list |
| `a_file`, `genesis_state` | ARTIFACT_HASH | `HDT1` files |
| `rank` (1..64), `scale_milli`, `targets` (list of enum `q_proj k_proj v_proj o_proj gate_proj up_proj down_proj`, ≤ 7), `layer_from`, `layer_to`, `n_tensors`, `n_params` | int / enum | adapter shape; `n_params` is the float count of `B` |
| `compute_dtype` | enum `fp16 fp32 bf16` | |
| `label_ids` | list of int, 2..64 | one token id per class |
| `inner_opt` | enum `adamw` | |
| `lr_e9`, `wd_e9`, `beta1_e6`, `beta2_e6`, `eps_e12`, `warmup_steps`, `batch`, `seq_cap`, `steps_h`, `min_steps` | int | inner loop; `min_steps` is the least a yielded slot may deliver |
| `outer_opt` | enum `nesterov sgd` | |
| `outer_lr_milli`, `outer_mu_milli` | int | 700, 900 |
| `slots` (1..8), `rounds_max`, `round_deadline_ms`, `min_accept` | int | |
| `aggregator` | enum `mean median` | |
| `clip_milli`, `value_cap_e6`, `norm_cap_e6` | int | hygiene and hard caps; `clip_milli = 0` turns clipping off |
| `probe_tol_e6`, `canary_tol_e6`, `regress_tol_e6`, `round_tol_e6`, `drift_cap_e6`, `spot_num`, `spot_den`, `spot_rel_l2_e6` | int | tolerances (DR5) |
| `enforce` | bool | false = calibration mode |
| `eval_every` | int | rounds between held-out evaluations |
| `salt` | int | |

**`dacp/round`**: `job`, `base_checkpoint`, `state`, `shard` (ARTIFACT_HASH); `round`, `slot`, `attempt`, `steps_h`,
`shard_examples` (int); `salt`.

**`dacp/receipt`**: `job`, `round_spec`, `state`, `delta` (ARTIFACT_HASH); `round`, `slot`, `steps_done`, `examples`,
`tok_count`, `loss_first_e6`, `loss_last_e6`, `wall_ms`, `peak_mem_mb` (int); `backend` (enum `mlx torch-cuda torch-cpu
fake`); `compute_dtype`; `trainer_version` (VERSION); `yielded` (bool).

**`dacp/preflight`**: `base_model` (ARTIFACT_HASH); `backend`; `compute_dtype`; `device_ok` (bool); `mem_total_mb`,
`mem_free_mb`, `model_load_ms`, `steps_per_ks`, `tok_per_s`, `peak_mem_mb` (int); `vocab_probe` (SHA256 of the
token ids of a fixed probe text).

**`dacp/eval`**: `job`; `n_candidates` (1..9); `sets` (list of enum `probe canary regress heldout`); `salt`.
**`dacp/eval-report`**: `job`, `request`; `backend`; `scores` (list ≤ 9 of nested `CandidateScore`: `index`,
`probe_loss_e6`, `probe_correct`, `probe_n`, `canary_loss_e6`, `regress_loss_e6`, `heldout_correct`, `heldout_n`,
`heldout_pass` (list of bool ≤ 4096, in held-out list order)).

**`dacp/checkpoint`**: `job`, `state`, `momentum` (ARTIFACT_HASH); `predecessor`, `bundle`, `eval_report` (optional
ARTIFACT_HASH; absent only at genesis); `round`, `lineage`, `steps_total`, `wire_bytes_total`, `probe_loss_e6` (int);
`momentum_reset` (bool: this round started from zero momentum instead of the predecessor's);
`accepted_slots`, `rejected_slots` (lists of int ≤ 8); `heldout_correct`, `heldout_n` (optional int);
`coordinator_id`; `salt`.

**`dacp/head`**: `job`, `checkpoint`; `round`, `seq`; `coordinator_id`; `salt`.
**`dacp/handover`**: `job`, `from_checkpoint`, `adopted_checkpoint`, `own_eval_report`; `verified_rounds`, `lineage`;
`recomputed_ok` (bool); `from_coordinator`, `to_coordinator`; `salt`.

### 4.3 `HDT1` tensor file

`b"HDT1"`, then a little-endian u32 header length, then the header, then the data.
- Header: canonical ASCII JSON `{"dtype":"f32","salt":N,"tensors":[[name,[dims]],...]}`, keys sorted, no spaces.
  Names match `[a-z0-9_./-]{1,96}` and are strictly ascending by byte order; at most 4096 tensors; each dimension 1 to
  2³¹−1; at most 2 dimensions in M1.
- Data: each tensor's values in row-major order as little-endian float32, in header order, no padding.
- `decode` refuses a wrong magic, a header that does not re-encode byte for byte, a length that is not exactly
  header + 4 × the element count, or more than 512 MiB. Finite-ness is a separate check (`verify.screen`).
- LoRA names: `l<layer>.<module>.b` with shape `[out, r]`, `l<layer>.<module>.a` with shape `[r, in]`. A bundle
  prefixes each delta's names with `s<slot>/`.
- Reference vector: tensors `l0.q_proj.b` = shape `[2,2]` values 1, 2, 3, 4 and `l0.v_proj.b` = shape `[1,2]` values
  0.5, −0.5, salt 0, encode to 112 bytes with SHA-256
  `c95bd158a13c8023b74206a812aec121904953204a203b6f62422e88ff590087`.

### 4.4 Seeds

`stream(key, label, i) = SHA-256(key ‖ 0x00 ‖ label ‖ 0x00 ‖ u64le(i))`.
- **`A` values.** Element `j` of tensor `name` with `fan_in` columns: take block `stream(seed, b"a:" + name, j // 8)`,
  read word `j % 8` as little-endian u32 `u`, value = `((u / 2³²) × 2 − 1) / √fan_in`, rounded to float32.
  Vector: seed = 31 zero bytes then `01`, name `l0.q_proj.a`, fan_in 16 gives −0.19163867831230164,
  −0.1295698881149292, −0.0679301843047142, 0.07364814728498459.
- **Shard order.** `order(seed, epoch, n)` = indexes 0..n−1 sorted by
  `(SHA-256(seed ‖ 0x00 ‖ b"perm" ‖ 0x00 ‖ u64le(epoch) ‖ u64le(i)), i)`. Vector: same seed, epoch 0, n = 10 gives
  `[6, 5, 3, 0, 1, 8, 9, 7, 4, 2]`.
- **Slot window.** `per_slot = steps_h × batch`; `usable = (n // per_slot) × per_slot`;
  `start = (round × slots + slot) × per_slot`; `epoch = start // usable`; the slot's examples are
  `order(seed, epoch, n)[start % usable : start % usable + per_slot]`. A slot's data depends only on (round, slot),
  so a reassigned slot trains on the same examples.
- **Spot-check draw.** `d = HMAC-SHA-256(spot_key, b"spot" ‖ 0x00 ‖ job_id as ASCII ‖ u32le(round))`; check this
  round iff `int(d[0:8], little) % spot_den < spot_num`; the slot is `sorted(delivered)[int(d[8:16], little) %
  len(delivered)]`. `spot_key` is 32 random bytes in `dacp_jobs`, never sent anywhere.

### 4.5 `HTK1` token file

`b"HTK1"`, u32 header length, canonical JSON header `{"salt":N,"sets":[[name,count],...]}` (set names from the closed
list `train probe canary regress heldout`, in that order when present), then for every example, set by set, in
ascending id: `u32 id`, `u16 label`, `u16 n`, then `n` × `u32` token ids (the prompt). The supervised target is the
single next token `label_ids[label]`. Sequence cap 4096. Canary examples carry a deliberately wrong label.

### 4.6 The `train` job spec, input tree and output tree

Job spec v2 with a new workload (T13): `{"v":2,"workload":"train","model_ref":"sha256:<base_model>","inputs":[tree],
"params":{"entry":E,"backend":B},"requires":{},"limits":{"wall_s":N},"determinism":"nondeterministic"}` with `E` in
`train eval preflight tokenize` and `B` in `mlx torch fake`.

A `train` job never goes through `inference.router.route`: the round driver picks the worker itself (ascending
`worker_id` among preflighted participants, T22) and pins the job to it (T17). `router.PREFERENCE` has no `train`
entry and `route` refuses a `train` spec with `no_adapter`, whatever a capability snapshot claims.

The worker, not the coordinator, turns this into a command (T15): `[sys.executable, "-m", "hera.dacp.trainer",
"--entry", E, "--backend", B]` plus `--model-dir` and `--control-dir` from its own config. A worker whose config does
not enable `train` refuses with `unsupported`.

| Tree | Path | Content |
|---|---|---|
| Input (`train`) | `job.json`, `round.json` | the two records |
| | `state.hdt`, `a.hdt` | current `B`, frozen `A` |
| | `shard.tok` | this slot's examples |
| Output (`train`) | `out/delta.hdt` | written with salt 0; its size must equal `expected_size(layout, 0)` exactly |
| | `out/receipt.json` | `dacp/receipt` |
| Input (`eval`) | `job.json`, `eval.json`, `a.hdt`, `sets.tok`, `cand/0.hdt` … | candidate states |
| Output (`eval`) | `out/eval-report.json` | |
| Input (`preflight`) | `job.json`, `a.hdt` | |
| Output (`preflight`) | `out/preflight.json` | |

The worker lists `out/delta.hdt`, `out/receipt.json`, `out/preflight.json`, `out/eval-report.json` and
`out/tokens.tok` in the `ResultReply` when they exist (today only the record, stdout and stderr are listed, `worker/server.py:517-520`, so a
delta could not be pulled). The base model is never in a tree: it is named by hash and read from the worker's model
directory.

**Order of the listed outputs (architect answer, 2026-12-02).** For a `train` job the `ResultReply` lists exactly:
the output record, stdout, stderr, in that order and always all three, even when two of them have the same hash
(two empty streams); then the files above that exist, in the order written above, each listed even if its hash
equals an earlier entry. The coordinator relies on the positions: `Job.expect_sizes` describes `outputs[3:]`, and
a `train` reply with fewer than three outputs is a mismatch before any download (`dispatch._verify`). A `command`
job is listed as today (duplicates among record, stdout and stderr dropped); nothing reads positions past the
record for it.

### 4.7 Round state machine

A round holds up to `slots` slots; each slot attempt is one DHCA job with its own lease. `rounds.step(state, event)`
is pure, in the style of `leases.coordinator_step`: the caller passes monotonic time, and the function returns the new
state, actions and log kinds. A slot wraps a lease; it never replaces `coordinator_step`.

Slot states:

| State | Event | Next | Action / log |
|---|---|---|---|
| OPEN | worker assigned (probe answered, preflight ok, not excluded) | LEASED | `dispatch` (`Dispatcher.start` on the job the driver has already built; the ASSIGN event names its job id); `slot_leased` |
| OPEN | round deadline | DROPPED | `slot_dropped` |
| LEASED | lease ACCEPTED and delta pulled with the exact size | DELIVERED | `screen`; `slot_delivered` |
| LEASED | lease FAILED, or BLOCKED, or EXPIRED with attempts left in the slot (≤ 2 slot attempts) | OPEN | exclude that worker from this slot (it may still take another free slot of the round); `slot_reopened` |
| LEASED | same, no attempts left | DROPPED | `slot_dropped` |
| LEASED | round deadline | DROPPED | `release` (budget event to the lease), one per dropped LEASED slot; the caller finds which by comparing the slots before and after; `slot_dropped` |
| DELIVERED | screening verdict ok | SCREENED | `slot_screened` |
| DELIVERED | screening verdict reject(reason) | REJECTED | `count_worker_fault` (`reliability.FAULT`); `slot_rejected` |
| SCREENED | probe verdict ok (or `enforce = false`) | ACCEPTED | `slot_accepted` |
| SCREENED | probe verdict reject and `enforce = true` | REJECTED | `count_worker_fault`; `slot_rejected` |
| SCREENED / ACCEPTED | spot check mismatch and `enforce = true` | the worker's attempt is REJECTED (its `dacp_slots` row, reason `spot`); the slot itself becomes ACCEPTED as a new attempt (`attempt + 1`, `worker_id = "local"`, no lease) holding the evaluator's own delta, and the faulted worker joins `excluded` | `count_worker_fault`; `slot_replaced` |
| SCREENED / ACCEPTED | spot check mismatch and `enforce = false` | unchanged (the reason is kept on the slot) | `slot_replaced_would` |
| ACCEPTED, REJECTED, DROPPED | any | unchanged | terminal for the round |

Round states:

| State | Event | Next | Action / log |
|---|---|---|---|
| PLANNED | start | TRAINING | set deadline = now + `round_deadline_ms`; `round_started` |
| TRAINING | no slot is OPEN or LEASED (every slot is terminal, DELIVERED or SCREENED), or deadline | SCREENING | `run_eval_1` |
| SCREENING | `EVAL1_DONE`, fewer than `min_accept` slots ACCEPTED | ABANDONED | `round_abandoned`; head unchanged |
| SCREENING | `EVAL1_DONE`, otherwise | AGGREGATED | `aggregate`; `run_eval_2` (no log kind) |
| AGGREGATED | gate pass (or `enforce = false`) | COMMITTED | `commit_checkpoint`; `replicate`; `round_committed` |
| AGGREGATED | gate fail and `enforce = true` | ROLLED_BACK | `round_rolled_back`; head unchanged; the next round starts with zero momentum |
| any non-terminal | coordinator restart (`RESTART`) | same | one `reload_lease` per LEASED slot; a TRAINING round gets a fresh deadline `now + round_deadline_ms`; other work is recomputed from stored artifacts |
| COMMITTED, ROLLED_BACK, ABANDONED | any | unchanged | terminal |

Notes on the two tables (architect answers, 2026-12-01):
- **TRAINING ends when training ends, not when screening ends.** A slot may still be DELIVERED (no SCREEN verdict
  yet) when the round enters SCREENING: the stdlib screen of layer 1 is the first step of the SCREENING phase
  (`finish_round`, T23 step a), then the probe. `run_eval_1` names that whole phase. The driver must give every
  DELIVERED slot a SCREEN verdict and every SCREENED slot a PROBE verdict before it feeds `EVAL1_DONE`; an
  `EVAL1_DONE` while a slot is still DELIVERED or SCREENED is a caller bug and raises `RoundError`.
- **Restart.** `deadline_ms` and `last_now_ms` are monotonic times of one process and are not stored. `RESTART` is
  therefore exempt from the time-went-backward check and sets `last_now_ms` to the new clock; for a TRAINING round it
  sets `deadline_ms = now + round_deadline_ms`, so a restart can lengthen a round by at most one round deadline and a
  restarted round can never be left without a deadline. Wall-clock times (`started_at`) stay audit-only and never
  decide anything.
- **Calibration mode (`enforce = false`).** A rejecting PROBE logs `slot_rejected_would` then `slot_accepted`; a
  rejecting GATE logs `round_rolled_back_would` then `round_committed`; a rejecting SPOT logs `slot_replaced_would`
  and changes no state. None of them emits `count_worker_fault`. A rejecting SCREEN always rejects.
- **Silent transitions.** `LEASE_ENDED accepted` (the lease log already has it; `DELIVERED` follows) and
  SCREENING -> AGGREGATED log nothing.
- **Exclusion is per slot.** `Slot.excluded` lists the workers whose lease on that slot failed, expired or was
  blocked; the driver also never gives one worker two slots of a round at the same time (T22).

The next round always starts from the canonical head. An ABANDONED or ROLLED_BACK round consumes its round number, so
shard windows never repeat. Three consecutive non-committed rounds stop the job as `stalled` for the owner.

Lease settings for round jobs: `ttl_ms` 90,000 and `poll_interval_ms` 30,000 as today; `max_lease_total_ms =
round_deadline_ms` (today's 30 minutes, `dhca/leases.py:39`, is a default, passed per `Dispatcher`); `max_attempts = 1`
(the slot machine, not the lease, decides about retries, so a retry can go to a different worker).

## 5. Verification and threat model

### 5.1 Threat table

| Threat | Impact | Mitigation | Re-check on coordinator |
|---|---|---|---|
| Poisoned delta (sign flip, scaling, noise) | Degraded model | Hard caps; per-delta probe on a set no worker sees; round gate; clipping bounds influence | Every delta, every round |
| Label-flip or backdoor training | Model fits wrong labels | Wrong-label canary set held by the coordinator: a candidate whose canary loss *drops* by more than `canary_tol_e6` is rejected | Every delta and every aggregate |
| Poison hidden in the `A`×`B` product | Evades norm checks | `A` is frozen and shipped by the coordinator; a delta holds `B` only | By construction |
| Lazy delta (zeros, noise, fewer steps) | Wasted round, slow progress | Spot-check recompute with a draw the worker cannot predict. Noise that hurts is caught by the probe; a zero delta is not (it passes the probe) | Sampled: 1 round in 4 |
| Replayed or stale delta | Old update applied twice | Receipt must name this round's spec and state hashes; lease epoch and nonce; `job_results` primary key; the coordinator pulls, a worker cannot push | Every delta |
| Colluding workers | Fake agreement | No voting between workers for anything. Each delta is judged against the coordinator's own measurement | Yes |
| Free-riding (copying another worker's delta) | Undeserved credit | Workers never see each other's deltas (`transfer.py:372`); no credits exist in M1 | n/a |
| Data extraction through deltas | Training data leaks | Public data only, refused in code (DR6); labels derive from inputs | At job creation |
| Malicious job manifest (worker's side) | Worker runs hostile work with GPU access | The worker builds argv from a fixed table; the manifest is strictly decoded data with caps on every integer; sandbox with no network; `wall_s ≤ max_wall_s`; the worker serves only its own member's coordinator | Worker-side checks |
| Oversized or malformed outputs | Disk or memory exhaustion on the coordinator | Exact expected delta size known before download; 4 KiB receipt cap; needs open bug DHCA-2 fixed | Before any byte |
| Compromised coordinator | Its own job is lost | Out of scope to prevent. Other members are unaffected: a mirror runs nothing, and an importing coordinator re-verifies everything and trusts no number it did not measure | On import |
| Hostile mirrored chain | B continues from a poisoned model | Hash links, strict decode, byte-identical recompute of every aggregation, B's own evaluation, walk back to the last checkpoint that passes | Full, on import |
| Sybil identities | Many fake workers outvote honest ones | Workers are rows the owner added by hand with a pinned certificate (`workers` table); there is no open join and no voting | n/a |
| Sandbox escape, seccomp gap | Worker machine exposed | Workers are the member's own machines; a mirror executes nothing | n/a |
| Worker lies in the preflight or receipt | Bad scheduling, wrong statistics | Both are claims: they order work and are logged, never accepted as evidence | n/a |
| Evaluation job compromised by model weights | False measurements | The evaluator runs in the same sandbox, on public weights whose tree hash the owner imported; out of scope beyond that | n/a |

### 5.2 Screening (`verify.py`, deterministic, integers in, verdict out)

`screen(delta_bytes, receipt, round_spec, manifest, expected)` returns `ok` or the first failing reason, in this order:
1. `size`: `len(delta_bytes) == expected.size`.
2. `format`: strict `HDT1` decode; names and shapes equal the genesis state's.
3. `finite`: every value passes `math.isfinite`.
4. `value_cap`: `max |x| ≤ value_cap_e6 / 10⁶`.
5. `norm_cap`: `‖Δ‖₂ ≤ norm_cap_e6 / 10⁶`, with `‖Δ‖₂ = sqrt(math.fsum(x·x))`.
6. `receipt`: receipt decodes; `job`, `round`, `slot`, `round_spec`, `state` equal the slot's; `delta` equals the
   SHA-256 of the bytes; `steps_done ≤ steps_h`; `steps_done ≥ min_steps`; if not `yielded`, `steps_done == steps_h`.

`probe_verdict(score_i, score_head, manifest)`: reject with `probe` if `probe_loss_i > probe_loss_head + probe_tol`;
reject with `canary` if `canary_loss_i < canary_loss_head − canary_tol`; else ok.

`spot_verdict(delta_worker, delta_evaluator, manifest)`: relative L2 = `‖a − b‖₂ / max(‖b‖₂, 10⁻¹²)`; reject with
`spot` if above `spot_rel_l2_e6 / 10⁶`. It fails closed: deltas that cannot be compared (different layouts, a
non-finite value, a difference that overflows float32, a ratio of 2⁶² millionths or more) are a `spot` mismatch
reported as `rel_l2_e6 = 2⁶²`; the function never raises.

`gate.round_gate(score_new, score_head, genesis_regress_e6, b_norm_e6, manifest)`: fail with `probe` if
`probe_loss_new > probe_loss_head + round_tol_e6`; with `canary` if `canary_loss_new < canary_loss_head −
canary_tol_e6`; with `regress` if `regress_loss_new > regress_loss_genesis + regress_tol_e6`; with `drift` if
`‖B_new‖₂ × 10⁶ > drift_cap_e6`; first failure wins, in that order.

Which tolerance is used where (architect answer, 2026-12-02): `probe_tol_e6` only in `probe_verdict` (one delta
against the head); `round_tol_e6` only in `round_gate` (the aggregate against the head); `canary_tol_e6` in both,
because the canary asks the same question of a single delta and of the aggregate ("did this fit the wrong
labels?") and one calibrated number answers it. The caps of `screen` and the spot tolerance are compared exactly
(as fractions against `x_e6 / 10⁶`), never after rounding; the reported `norm_e6` and `rel_l2_e6` are rounded and
are for the log only. A `screen` that fails on `norm_cap` or `receipt` still reports `norm_e6`.

`gate.final_gate(pass_new, pass_base, heldout_ids, thresholds)`: builds two `promotion.Evidence` values (verdict
`PASS` or `FAIL` per item id, lineage and finished true, the same `heldout_hash`) and returns
`promotion.decide(candidate, incumbent=base, thresholds)` unchanged.

### 5.3 Aggregation (`aggregate.py`, exact algorithms)

All inputs are float32 arrays read into Python floats; slots are processed in ascending slot number.
- **Clip.** `m = statistics.median(norms)`; `fᵢ = 1.0` if `clip_milli == 0` or `normᵢ == 0`, else
  `min(1.0, (clip_milli / 1000) × m / normᵢ)`; `Δᵢ ← fl32(fᵢ × x)` element-wise.
- **Mean.** `Δ̄[j] = fl32((x₁ + x₂ + … + x_k) / k)`, a left-to-right sum in slot order.
- **Median** (optional): sorted middle value; for an even count the mean of the two middle values, `fl32`.
- **Outer step, Nesterov.** With `η = outer_lr_milli / 1000`, `μ = outer_mu_milli / 1000`:
  `v'[j] = fl32(μ × v[j] + Δ̄[j])`, then `θ'[j] = fl32(θ[j] + η × (Δ̄[j] + μ × v'[j]))`. With `outer_opt = sgd`:
  `v' = v`, `θ'[j] = fl32(θ[j] + η × Δ̄[j])`.
- **Restart.** If the previous round on this lineage ended ROLLED_BACK, `v` is all zeros for this round instead of
  the head's momentum, and the new checkpoint has `momentum_reset = true` (DR5).
- `fl32(x)` = `struct.unpack("<f", struct.pack("<f", x))[0]`.
- Reference vector: θ = [0, 1], v = [0, 0], Δ̄ = [1, −0.5]. After one step θ = [1.3300000429153442,
  0.33500000834465027], v = [1.0, −0.5]. After a second step with the same Δ̄: θ = [3.2269999980926514,
  −0.6134999990463257], v = [1.899999976158142, −0.949999988079071].
- A yielded slot that passes `min_steps` enters the mean with weight 1 (no step-count weighting in M1).
- Why the mean: at n = 2 to 4 the median equals the trimmed mean, Krum and Bulyan are invalid, and the mean held up
  best against in-range attacks (research report, 2026-12-01). The defence is layers 3, 4 and 6, not the statistic.

### 5.4 Cost

See DR5: about 21% of useful compute in forward-pass equivalents at n = 3, H = 50, batch 8; coordinator arithmetic is
well under a second per round (measured here). Wall-clock share is an acceptance measurement (section 8, M8).

## 6. State and checkpoints

### 6.1 Storage

- Every record, state, momentum, bundle and token file is an object in `LocalArtifactStore`, indexed with
  `artifacts.index.record`: kinds `config` (job, round, eval request, head, handover), `checkpoint` (state, momentum,
  bundle, checkpoint record), `dataset` (token files, held-out list), `evaluation` (eval report), `weights` (base
  model tree), `worker-output` (deltas, receipts, preflight records; origin `worker:<id>`).
- **Roots.** The v15 tables reference artifacts with foreign keys, and T10 adds each column to `REFERENCING_TABLES`
  (`artifacts/index.py:38-50`), so gc keeps them. The canonical head of each job is also pinned
  (`index.pin(conn, hash, "dacp:<job_id>:head", actor="rule:dacp-head")`), and the pin moves at each commit.
  Job inputs that are not table columns (`eval_sets`, `a_file`) are experiment `input` links (`eval-sets`,
  `lora-a`), written in the job-creating transaction by both `create_job` and the takeover import; gc keeps them
  through `experiment_artifacts.hash`. `run_job` adds the two links for a job created before this rule, and refuses
  with a `ValueError` naming the hash, before any round work, when an input is already gone; it never re-creates
  one (architect answer 2026-12-02, section 15).
- **Open bugs that must be fixed first.** ARTIFACTS-1 (gc deletes members of a tree that became a root after
  planning) and ARTIFACTS-2 (gc deletes a `.part` that is receiving slices) can corrupt a run if `hera artifact gc
  --apply` runs during training. ARTIFACTS-3 (trees over 64 MiB of manifest) does not apply to DACP's small trees but
  blocks trusting gc near a base-model tree. Until all three are fixed, `hera dacp run` holds an advisory lock that
  `hera artifact gc --apply` must respect (T25).
- **Retention.** The coordinator keeps every checkpoint record and state (megabytes per round). Deltas stay
  referenced through `dacp_slots`; bundles through `dacp_checkpoints`.
- **Worker disk.** A worker's store is never collected (appendix A, F2). M1 documents a manual cleanup command for
  the worker's `store_root` between jobs.
- **No aliasing (T37; architect answer 2026-12-02, section 10).** The index keeps the first origin of a hash and a
  label only ever gains parents, so a file the coordinator writes must never land on a byte-identical object that
  already exists (OPEN-BUGS DACP-F4). A tensor file derived from worker data (evaluation candidates, the pre-gate
  new state, and the state, momentum and bundle of `checkpoints.commit`) takes the first salt whose hash is neither
  scanner-blocked nor already indexed (`labels.put_tensors(..., fresh=True)`). The one exception is a `local:dacp`
  object whose label already lists every requested parent: a re-put after a restart, which changes no label, and
  the way `commit` reuses the pre-gate state, whose parents include the manifest and the head checkpoint. A state or
  momentum whose tensors equal the predecessor's (the SGD momentum) names the predecessor's file and writes no
  label; the gate then evaluated the same tensors at another salt. Each job has its own genesis objects:
  `create_job` writes `genesis_state` at the first salt that no indexed object has, `checkpoints.genesis` checks
  that stored file and adds only the manifest as a parent, and the zero momentum takes such a salt too.
  `recompute` and `_genesis_ok` read the salt from each file, so any salt verifies here and on an importer (6.4
  step 4 is unchanged). No label is ever repaired: a job created before T37 whose genesis label gained worker
  ancestry stays refused at preflight, and only a job created after T37 gets its own genesis. Known limit: salts
  stop at 4095 and each job uses two salts of its layout's zero file, so at the cap `create_job` fails closed.

### 6.1a Scan cost and the base weights (architect answer, 2026-12-02)

Measured by `hera bench` (branch `ux`, `1e8d0cd`, in a Linux container, not on the owner's machines): the privacy
scanners pass about 0.2 MB/s (16 MiB in about 80 s); SHA-256 about 2 GB/s. Every artifact is scanned whole before
its first transfer (`dhca/transfer.py`), and an unscanned artifact is refused by the transfer layer.

- **The base weights never pass the gateway in M1.** A 1 GB fp16 model would take over 80 minutes to scan at that
  rate, and a single false finding on raw weight bytes would block it for good (DR6; `docs/DHCA-v2.md` open item
  17). The owner installs the model on each machine with `hera dacp model import` (T28), which hashes it locally;
  the job names it by tree hash only; a worker without that tree refuses the job (`unsupported`, T15); a mirror
  never receives it (DR1). The coordinator never puts the base model tree or a member of it in `Job.uploads`
  (T22, tested). Rejected: letting a worker download the model itself (a worker has no outbound network, and any
  fetch outside the gateway breaks README rule 3); a scan exemption or a lighter scan for raw binary (a change to
  `privacy/` policy, which needs its own decision record and the owner's approval; not proposed for M1).
- **Per-round scanning is paid only for what is sent.** Sent each round: the state (one file for all slots), the
  shard and records to workers; state, momentum, bundle and records to mirrors. For a 0.5B model at rank 8 (2.75 MB
  per tensor file) that is roughly 14 s per file at the measured rate: state 14 s, plus momentum 14 s and a
  three-delta bundle 41 s when the job has a mirror. Files that never leave the coordinator are stored
  **unscanned** (`labels.put_tensors(..., scan=False)`: evaluation candidates; the evaluator's own delta and
  downloaded worker outputs were never scanned at rest). Default-deny is unchanged: an unscanned artifact cannot
  be sent, and anything that later needs sending is scanned first.
- **It is measured, not assumed.** `metrics` reports `scan_wall_ms` per round next to `verify_wall_ms` (T25), and
  T35's report shows scan time as a share of training time on the owner's machines.
- **Rust.** On these numbers the scanner is the first candidate for RS-T02 (four orders of magnitude slower than
  hashing, and on the path of every transfer). It is in the privacy path, so a port or an optimisation needs its
  own decision record, the owner's approval, and a differential test that the new code returns byte-identical
  findings on the scanner corpus. DACP M1 does not depend on it.

### 6.2 Schema v15 (`store/db.py`, new migration step; v14 untouched)

| Table | Key columns | Notes |
|---|---|---|
| `dacp_jobs` | `job_id` PK, `manifest_hash` (FK artifacts), `experiment_id` (FK experiments), `task_id`, `spot_key` (64 hex), `participants_json`, `mirrors_json`, `status` (`created running stalled finished stopped`), `created_at` | `spot_key` never leaves the database; only `status`, `participants_json`, `mirrors_json` may be updated |
| `dacp_rounds` | (`job_id`, `lineage`, `round`) PK, `state` (round state), `base_checkpoint`, `started_at`, `ended_at`, `eval1_report`, `eval2_report`, `reason` | one row per round; terminal rows frozen by trigger |
| `dacp_slots` | (`job_id`, `lineage`, `round`, `slot`, `attempt`) PK, `worker_id`, `lease_job_id`, `round_spec`, `state`, `delta_hash`, `receipt_hash`, `delta_bytes`, `norm_e6`, `cos_e6`, `probe_loss_e6`, `canary_loss_e6`, `verdict`, `reason`, `would_reject` | `lease_job_id` joins `job_leases` |
| `dacp_checkpoints` | `checkpoint_hash` PK (FK artifacts), `job_id`, `lineage`, `round`, `predecessor`, `state_hash`, `momentum_hash`, `bundle_hash`, `verified` (0/1), `origin` (`own` or `imported`), `created_at` | append-only except `verified` 0 → 1 |
| `dacp_spot_checks` | (`job_id`, `lineage`, `round`) PK, `slot`, `evaluator_delta`, `rel_l2_e6`, `verdict` | |

Column notes (architect answers, 2026-12-01):
- `dacp_slots.worker_id`, `lease_job_id` and `round_spec` are nullable: an OPEN slot that was never leased has
  none, and a `local` replacement attempt has no lease. `worker_id` is a worker id or `local`.
- `dacp_rounds`, `dacp_slots` and `dacp_spot_checks` have a foreign key `job_id -> dacp_jobs`;
  `dacp_checkpoints.job_id` has none (an imported chain is stored before the local job row exists).
  `dacp_rounds.base_checkpoint` is NOT NULL (round 1 starts from the genesis checkpoint).
- One `dacp_slots` row per (slot, attempt). The row with the greatest `attempt` is the slot's current state. An
  earlier row left in state OPEN records an attempt that ended in a lease fault (`reason` says which) before the
  slot was leased again; attempt 0 is the never-leased slot.
- `Slot.excluded` is not a column. `load_round` rebuilds it: the workers of the slot's earlier attempt rows, plus
  the current row's worker when that row is OPEN, or DROPPED with reason `failed`, `expired` or `blocked`.
- `deadline_ms` and `last_now_ms` are not stored; `load_round` returns `None` and `0`, and the `RESTART` event
  (section 4.7) sets both again.

### 6.3 Experiment-ledger records

One `diloco` experiment per job (`experiments.store.create(kind="diloco", target="adapter:<name>",
config_hash=<manifest>, base_model_hash=<base model tree>, dataset_hash=<train_set>, heldout_hash=<heldout list>,
code_commit=...)`; the kind and the `train-shard` role already exist, `store/db.py:244`, `302`).

| When | Ledger call |
|---|---|
| Job start | `append(exp, "started", {"job": manifest_hash})` |
| Slot accepted or rejected | `records.add_contribution(exp, worker_id=..., role="train-shard", input_hash=<round spec>, output_hash=<delta if its index origin is this worker, else this worker's receipt; none when the receipt cannot be bound>, lease_id=<lease job id; none when the accepted lease and result tree cannot be bound>, started=..., finished=...)` (data, never evidence) |
| Round end | `append(exp, "metric", {"step": round, "name": "probe_loss_e6", "value": ...})`, likewise `accepted`, `rejected`, `wire_bytes`, and `heldout_correct` when measured |
| Commit | `link(exp, "output", "checkpoint", <checkpoint record hash>)`; `append(exp, "checkpoint", {"round": r, "hash": ...})` |
| Rollback or abandon | `append(exp, "note", {"round": r, "event": "rolled_back", "reason": ...})` |
| Job end | `link(exp, "output", "adapter", <final state hash>)`; `append(exp, "note", {"final_gate": <decide result>})`; `append(exp, "finished")` |

**Rollback rules.**
- *Automatic, per round:* a failed round gate leaves the head where it was, and the next round starts with zero
  momentum (section 4.7).
- *Manual:* `hera dacp rollback JOB --to-round K --by human:<name>` moves the head pin to the checkpoint of round K
  on the current lineage and records a `note`. Later checkpoints stay in the store (nothing is deleted); the next
  round starts a new lineage (`lineage + 1`) from K, so two checkpoints with the same round never share a lineage.
  A finished job cannot be rolled back. Continuing from an earlier round of a finished job is an M2 fork and needs
  its own design. Rolling back a stopped job resumes it (architect answers 2026-12-02, section 11).
- `experiments.promotion.decide` is the final gate's rule. `rollback_due` is not used in M1 (there is no live use of
  the adapter yet).

### 6.4 How a second coordinator agrees on the head

It does not agree with anyone; it decides for itself (DR1). `checkpoints.verify_chain(store, head_hash, evaluator)`:
1. every object named anywhere in the chain exists and passes `store.verify`;
2. every record decodes strictly; `round` = predecessor's + 1; all name the same job manifest; the manifest itself
   passes job-creation checks on this coordinator (public labels, a base model tree this coordinator holds);
3. genesis: `genesis_state` is all zeros with the manifest's shapes, and `a_file` equals the regenerated `A`;
4. for every round: decode the bundle, re-run `aggregate` from the predecessor's state and momentum (zero momentum
   when the record says `momentum_reset`), and require the resulting bytes to hash to `state` and `momentum`;
5. evaluate the head with this coordinator's own evaluator; it must pass `gate.round_gate` against the genesis state.
   If it fails, try the predecessor, and so on.
The first round whose recompute (step 4) fails ends the usable chain: that round and every later one are never
offered to step 5, whatever they contain (a later round was built on bytes this coordinator could not reproduce).
Step 5 then asks the evaluator newest first inside that trusted prefix, genesis included. `verify_chain` returns
the adopted hash (or none) and the number of rounds in the trusted prefix; that number goes into
`dacp/handover.verified_rounds`. `recompute` and `verify_chain` read the store only through `get` (which re-hashes),
so an in-memory store works (T30).

The newest checkpoint that passes is marked `verified = 1`, and the canonical-head rule of DR1 applies over verified
rows only. Step 4 proves the arithmetic, not that A's accept decisions were right; step 5 is the independent check of
the result.

## 7. Opportunistic scheduling

### 7.1 What `capability.py` gains (T31)

`CapabilityRecord` has `on_battery`, `cpu_load_1m`, `ram_available_gb` and per-GPU `vram_free_gb`
alongside the thermal fields below.

| New field | Source | Unknown when |
|---|---|---|
| `thermal_state` (`nominal fair serious critical`) | macOS: `pmset -g therm` (no root); Linux: null | the command fails or prints no recognised line (**unverified** on Apple Silicon) |
| `gpu_temp_c` | `nvidia-smi` | WSL2 may return N/A (research report, 2026-12-01) |

Free GPU memory and training throughput **as seen inside the sandbox** come from the preflight record
(`mem_free_mb`, `steps_per_ks`, `tok_per_s`), not from the probe: the probe runs outside the sandbox and cannot say
whether the GPU is reachable inside it. `ProbeReply` is unchanged (the worker's probe still reports `cpu` only,
`worker/server.py:327`); DACP eligibility uses the preflight.

### 7.2 Yield policy (`eligibility.py`, pure)

`decide(sample, previous, now_ms, config) -> RUN | THROTTLE | PAUSE`, with hysteresis:
- `PAUSE` if `on_battery` is true, or `thermal_state` is `serious` or `critical`, or `cpu_load_1m` is above
  `load_pause` (default: logical cores × 0.9) from other processes, or free memory is below `mem_floor_mb`.
- `THROTTLE` if `thermal_state` is `fair`.
- `RUN` otherwise; but after a `PAUSE`, `RUN` needs `resume_after_ms` (default 180,000) of continuous eligibility
  (BOINC users report flapping without a delay; research report, 2026-12-01).
- An unknown field never pauses (this is courtesy to the device owner, not a privacy or verdict decision), and it is
  recorded as unknown.

The worker's sibling monitor process samples every 10 s outside the sandbox and publishes a `monitor` heartbeat.
- **Before a round:** the worker answers a train offer `busy` unless the heartbeat is within 30 seconds and both
  control flags are absent. The slot goes back to OPEN and another worker may take it.
- **During a round:** on `PAUSE` the monitor creates the file `yield` in the worker's control directory, which the sandbox sees
  read-only. The trainer checks for it after every step; when present it writes the delta and a receipt with
  `yielded = true` and exits. A partial delta with `steps_done ≥ min_steps` is a valid contribution; a smaller one is
  dropped. On `THROTTLE` the monitor creates `throttle`, and the trainer sleeps for one step's measured duration after
  each step.
- **Resume:** there is no resume inside a round. The worker takes part again in the next round it is offered, from
  the then-current head. "Checkpoint every N local steps" is therefore unnecessary in M1: the global checkpoint is
  the resume point, and at most one worker-round is lost.

### 7.3 Device settings (`eligibility.settings`, pure)

Each device chooses *how*, never *what* (research report, 2026-12-01). Fixed by the manifest: everything in section
4.2. Chosen per device from the preflight record: micro-batch `mb` (largest of 8, 4, 2, 1 that divides `batch` and
whose predicted peak fits in 80% of `mem_free_mb`), gradient accumulation `batch / mb`, gradient checkpointing on when
`mb` would otherwise be below 2. Predicted peak = the preflight's measured `peak_mem_mb` at `mb = 1` plus a linear
term per extra micro-batch example measured in the same preflight. The effective batch never changes.

### 7.4 How H and the shard size adapt

In M1 they do not: `steps_h` and `batch` are fixed per job, and the fast machine idles (OpenDiLoCo's main loss was
exactly this idle time; research report, 2026-12-01). M1 **measures** the idle share (M7). What is designed but off:
the coordinator may create the next job with a different `steps_h`; a job never changes its own. Per-worker H would
need step-weighted averaging and is left for milestone 2.

## 8. Measurements and acceptance criteria

Protocol: (1) T35 calibration job, `enforce = false`, 10 rounds, Mac (MLX) and PC (CUDA) honest; set tolerances.
(2) Baseline: one machine, same total steps, no DiLoCo. (3) Main run: `enforce = true`, 2 workers, 20 rounds.
(4) Fault runs. (5) Takeover run with member B. All real-hardware steps are opt-in (`HERA_TEST_REAL_GPU=1`).

| # | Measure | Pass | Fail |
|---|---|---|---|
| M1 | CI simulation (T29): corrupted worker | rejected in every round it delivers; the toy loss falls below 1/1000 of its starting value within 30 rounds; with verification bypassed the same run does not converge; identical event log and final state hash on two runs and on both CI platforms | anything else |
| M2 | Held-out accuracy, final checkpoint versus base model | gain ≥ 5 points and `final_gate` returns `promote` (sign test p ≤ 0.10) | `hold` or `reject` |
| M3 | Final accuracy versus the single-machine baseline | within 5 points | more than 5 below |
| M4 | Churn: kill a worker mid-round, three times | lease expires within ttl + one poll interval (120 s); the slot is reopened or dropped; the round ends COMMITTED or ABANDONED; the worker is used again next round | a stuck round |
| M5 | Corruption on hardware: sign flip, ×10 scaling, label flip, zero delta, replayed old delta; 5 trials each (zero-delta trials with the spot-check rate set to 1 in 1) | 25 of 25 rejected; 0 honest slots rejected in the 20-round main run | any miss or any false rejection |
| M6 | Rollback | a forced bad aggregate is rolled back; `hera dacp rollback --to-round K` restores a state whose hash equals the recorded one | hash differs |
| M7 | Wire bytes per accepted worker step, and idle share | reported; bytes within 2× of (state + delta + shard + tree records) / H ≈ 65 KB per step for a 0.5B model at rank 8 and H = 50 | above 2× |
| M8 | Verification wall-clock as a share of worker training wall-clock | ≤ 35% (target 25%) | above 35% |
| M9 | Takeover | B's recompute matches every round byte for byte; B commits ≥ 5 more rounds; accuracy after them ≥ accuracy at takeover − 1 point | any recompute mismatch on an honest chain |
| M10 | Privacy | the transmission log shows only public-labelled artifacts for the job's `task_id`; a non-public input is refused at job creation | any other class sent |

M1, M6 (state hash) and M10 (refusal) are proven in CI. The rest need the owner's hardware.

## 9. Risks and open questions, ranked

1. **Honest Mac-versus-CUDA divergence is unknown** (DR7). It decides whether spot checks can cross backends.
2. **GPU inside the sandbox is untested on both machines** (DR3). If it fails on WSL2, M1 has no CUDA worker until a
   narrower rule is found on the device. The Mac half (T14b) waits for the SANDBOX-1 fix, which can only be made and
   checked on a real Mac; everything provable in CI (the fake backend through the whole coordinator, T15 to T30) is
   built on T14a and does not wait for it.
3. **FFA-LoRA + stateless workers + H = 50 may train poorly** (DR4). M3 detects it; the fallbacks are a larger H and
   keeping inner optimiser state on the worker.
4. **Open bugs under DACP's feet.** Must be fixed before the tickets that name them: DHCA-1 (an `unknown_job` reply
   is ignored, so a restarted worker costs a full ttl and a LOST outcome), DHCA-2 (uncapped output sizes), DHCA-3 (one
   crash leaves a worker `at_max_concurrent` forever, which would stall every later round), SANDBOX-1 (interacts with
   DR3), SANDBOX-2 (limit overflow), ARTIFACTS-1 to 3 (gc), ARTIFACTS-5 (unchecked path length in a received tree).
5. **Scanner false findings on hashes** (appendix A, F1): mitigated by salts for DACP artifacts; a base-model tree
   with a dirty member hash cannot be uploaded and needs a manual install. A second, deterministic form (a field
   name the secret scanner reads as a credential key) is closed by the field-name rule of section 4.2.
6. **Evaluation cost on a 16 GB Mac** that also hosts the owner's 9B inference server: training or evaluating above
   1.5B is impossible while it is loaded (research report, 2026-12-01). The run needs that server stopped by the owner
   (never by HERA).
7. **Canary and tolerance design is new.** Calibration may show the canary does not separate at n = 2. Seen in the
   toy objective (architect, 2026-12-02): an honest delta that corrects a momentum overshoot *lowers* the canary
   loss (by up to 7,897 millionths where the canary loss is about 1,287,000), so a canary tolerance set too tight
   rejects every honest delta and the job stalls. The toy's tolerance is 50,000 for that reason. Whether real
   wrong-label canaries show the same effect near convergence is what the calibration run (T35) must record.
8. **A mirror must be reachable from A's LAN**, which for member B means the same LAN or an overlay on B's Windows
   host (D2). Off-LAN mirrors are unverified.
9. **Worker disk growth** (appendix A, F2).
10. **`pmset -g therm` on Apple Silicon** may not report a state; the policy then never pauses for heat.

Open questions for the owner beyond the DRs: the adapter target name (`adapter:<name>`); which member hosts the first
mirror; whether a rolled-back round should also record a `FAULT` against every contributing worker (designed: no).

## Appendix A: found while designing

Not fixed. Format as `OPEN-BUGS.md`. Neither has a test in the tree; F1 was reproduced only at the scanner level.

| ID | Sev | Where | Bug | Reachable from |
|---|---|---|---|---|
| DACP-F1 | medium | `dhca/transfer.py:283-305` `scan_artifact` with `privacy/gate.py:22`; contrast `privacy/control_scan.py:39-49` | A stored artifact that *names* SHA-256 hashes in hex (a `hera-tree/1` manifest, a job spec's `inputs`) is scanned as raw bytes. About 1 random hash in 500 holds a digit run the card or tracking rule reads as personal data (measured: 40 of 20,000 single hashes; 47 of 3,000 eight-member manifests). The finding goes into the artifact's label and the gate then permits nothing remote, so that tree or spec can never be sent to a worker, and no grant overrides it. W4.G solved the same problem for control headers only. Content-derived, so retrying does not help | any `Dispatcher.run_job` whose input tree manifest or job spec holds such a hash (`hera verify --worker`) |
| DACP-F2 | low | `worker/runtime.py:300-303` (`put_tree`, `put`), `worker/server.py` (no collection anywhere) | Every job stores its whole workspace tree, stdout and stderr in the worker's `store_root`, and nothing ever removes them: the worker program has no index and no gc. A long-lived worker fills its disk | every job a worker runs |
| DACP-F3 | low | `dhca/leases.py:39`, `201-204`; `worker/server.py:127` | `max_lease_total_ms` (30 min) equals the worker's default `max_wall_s` (1800 s), and the total-time expiry also applies in COLLECTING. A job that legitimately runs close to its allowed wall time is expired on the tick after `started + 30 min` and its result is lost, although the worker accepted that wall time. Unproven by test | a `command` job with `wall_s` near 1800 |
