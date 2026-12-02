# Prompt for Claude chat (Fable): architect DACP milestone 1

> Paste everything below the line into Claude chat with the Fable model, and attach the repo zip.

---

You are the **lead architect** for DACP, the Decentralized Adaptive Compute Protocol, inside HERA. The attached zip
is the HERA repository (`hera/`). Your output is a design plus an implementation ticket list. **You write no
production code.** A separate, narrow coding agent (Codex CLI, running in a loop with no memory between iterations)
will implement your tickets one at a time. It will not make architectural decisions. If your plan leaves a choice
open, Codex will guess, and that is the failure we are trying to avoid. So do the heavy thinking here.

## 0. Read first, in this order

1. `docs/dev-notes/FULL-HANDOVER.md`: what HERA is, its rules, its state and the plan.
2. `docs/ROADMAP-DACP.md`: the long-term vision. Milestone 1 is a small, honest slice of it.
3. `README.md`, section "Rules — please do not break these". These rules bind DACP too.
4. `docs/DHCA.md` and `docs/DHCA-v2.md`, especially decisions D1 to D5, section 4 (leases and fencing), section 5
   (transfer and privacy labels) and section 7 (threat table). DACP grows out of DHCA, so do not contradict it
   silently.
5. `docs/ARTIFACTS.md`, `docs/EXPERIMENTS.md`, `docs/CAPABILITY.md`, `docs/SANDBOX.md`, `docs/ORACLE.md` and
   `docs/DECISIONS.md`.
6. The code you will build on:
   - `src/hera/dhca/` (protocol.py, leases.py, scheduler.py, dispatch.py, transfer.py, pairing.py, reliability.py,
     policies.py, sim.py);
   - `src/hera/worker/` (server.py, runtime.py, serve.py);
   - `src/hera/capability.py`, `src/hera/sandbox.py`, `src/hera/artifacts/`, `src/hera/experiments/`,
     `src/hera/ledger.py`, `src/hera/privacy/` (gateway.py, control_scan.py, translog.py), `src/hera/interfaces.py`
     and `src/hera/store/db.py`.
7. `docs/dev-notes/OPEN-BUGS.md`. Codex is fixing these in parallel. Several are in the code DACP reuses
   (DHCA-1/2/3, SANDBOX-1/2/3/4, ARTIFACTS-1 to 5).

Cite file paths and line numbers when you rely on existing behaviour. If something you need is not in the repo,
say "unverified" instead of assuming it.

## 1. Fixed constraints (do not design around these without an explicit decision record)

- **Rule 1, stdlib core.** HERA's core has `dependencies = []`. Training libraries (MLX, PyTorch, PEFT and so on) are
  allowed only at the edge: an optional extra such as `pip install -e '.[dacp-mlx]'`, run on the worker, behind a
  `Protocol` in `interfaces.py`, and imported lazily. The coordinator's aggregation and verification maths must run
  with the stdlib, or the design must explain why not and propose a decision record.
- **Rule 3, network isolation.** Only `privacy/gateway.py` may open connections. The one listener is
  `worker/server.py`. D1 says the coordinator dials workers and workers never dial the coordinator. Any DACP traffic
  must fit that model or come with a decision record that changes it.
- **Rules 4 and 5, default-deny, and no model in the verdict path.** Accepting a model update is a verdict, so it must
  be deterministic code.
- **Rule 10, no shared server.** The roadmap wants several coordinators, a DHT and failover. That is in direct tension
  with rule 10. **Resolve this explicitly.** For milestone 1, propose what "several coordinators" means for a group of
  four members who each run their own coordinator: for example, independent coordinators that cross-verify and
  replicate checkpoints, with no shared authority. Write it as a decision record for the owner.
- **D5:** a worker's result is a claim, never a verdict. Signatures prove *who* sent something, not that the
  computation was correct.
- **Privacy:** milestone 1 trains only on *public* data and public open-weight models. Confidential, personal or
  proprietary data never goes to a worker. Reuse the gateway's labels and grants. Model deltas are artifacts and carry
  labels, and they can leak training data, so say how their labels are derived.
- **Sandbox:** training jobs run under `sandbox.run` like any other worker job. GPU access from inside `sandbox-exec`
  or `bwrap` is a real open question: Metal through sandbox-exec, `/dev/nvidia*` and `/dev/dri` through bwrap.
  Investigate from the code, and propose the narrowest profile change, or say it must be measured on hardware first.
  The seccomp gap in the DHCA-v2 threat table still applies.
- **Hardware the group actually has:** Apple Silicon Macs (an M1 Pro with 16 GB, using MLX) and at least one PC with a
  consumer NVIDIA GPU running in WSL2 on Windows 11 (CUDA). ROCm is possible but secondary. They sit on a home LAN,
  with machines off the LAN possible later.
- **Schema:** new tables need a new `SCHEMA_VERSION` (currently 14) and a migration. Never edit an old version.
- **Tests:** deterministic pytest. No network beyond loopback mocks, nothing touching the real `~/.hera`, and no GPU
  needed in CI. Real-GPU tests are opt-in behind an environment variable, the same way `HERA_TEST_REAL_KEYCHAIN` works
  today.

## 2. What milestone 1 must demonstrate (scope it down from roadmap section 8 and justify every cut)

Here is a starting proposal. Challenge it if you see a better smallest slice.
- One small open-weight model, a LoRA fine-tune, on a public dataset with a fixed held-out evaluation set.
- DiLoCo-style training: each worker runs H local steps on its own shard, then sends a delta (LoRA weights or a
  pseudo-gradient), and the coordinator does an outer step.
- One coordinator and 2–3 workers on a LAN, built on DHCA pairing, probes, leases and transfer. Then a second,
  independent coordinator that can take over the job from replicated, content-addressed checkpoints.
- Demonstrations:
  - workers joining and leaving mid-run, with work reassigned when a lease expires;
  - a deliberately corrupted worker whose update is detected and rejected;
  - recovery and rollback from checkpoints;
  - measured improvement on the held-out set;
  - the bytes on the wire per useful step.
- Out of scope unless you argue otherwise: public internet, DHT, NAT traversal, credits and economy, TEEs, mixture
  of experts, and untrusted strangers' machines.

## 3. Deliverables

Produce **two files**, as complete Markdown, ready to commit as they are.

### File A: `docs/dev-notes/DACP-MILESTONE-1.md` (the design)

1. **Summary:** one screen covering what is built, what is proven, and what is explicitly not.
2. **Decision records**, in the D1–D5 style of `DHCA-v2.md`. For each: the options in a table with facts, a
   recommendation, what is unverified, and a blank "Owner decision:" line. At least these:
   - DR1: multiple coordinators versus rule 10;
   - DR2: where training libraries live and how they are isolated (rule 1);
   - DR3: GPU access inside the sandbox;
   - DR4: the delta format and outer optimiser (LoRA delta versus pseudo-gradient; Nesterov outer step and its
     settings);
   - DR5: the verification strategy and its cost budget;
   - DR6: the privacy label of model deltas and checkpoints;
   - DR7: cross-backend numerics (an MLX worker and a CUDA worker on the same job; what "reproducible" can mean).
3. **Architecture:**
   - the components and their module paths. New code goes in `src/hera/dacp/`; existing modules get only small hooks,
     and each hook is listed;
   - a data-flow diagram as an ASCII or mermaid block;
   - which existing HERA function each piece reuses, by name.
4. **Protocol:**
   - every new message as a table of fields, using the existing `dhca/protocol.py` `_Message` and `_Kind` style:
     fixed schema, no free strings, size caps, and how the message is labelled through `label_control`;
   - the job manifest, shard assignment, training-round lease, delta upload as an artifact, receipt, heartbeat,
     checkpoint announcement, and coordinator handover;
   - for each message: the signer, what is content-addressed, its expiry, and how replay is fenced (epochs and
     nonces);
   - a state machine for a training round that extends `dhca/leases.py`, with every transition listed.
5. **Verification and threat model:**
   - a threat table in the DHCA-v2 section 7 format, covering poisoned and lazy deltas, replayed and stale deltas,
     colluding workers, free-riding, data extraction through deltas, a malicious job manifest (the worker's side),
     a compromised coordinator, and Sybil identities;
   - concrete, testable mechanisms: deterministic spot-check recomputation (which steps, how chosen, what tolerance
     across backends), statistical sanity checks (norms, cosine to the median, loss deltas on a coordinator-held
     probe batch), and robust aggregation (coordinate-wise median, trimmed mean or Krum), each with the exact
     algorithm and its parameters;
   - what verification costs as a fraction of useful compute.
6. **State and checkpoints:**
   - the checkpoint manifest fields (predecessor, config hash, accepted contribution hashes, attestations);
   - storage as `artifacts/` trees, pinning and gc interaction (note ARTIFACTS-1/2/3);
   - the experiment-ledger records for each round, and rollback rules that reuse `experiments/promotion`;
   - how a second coordinator agrees on the canonical head.
7. **Opportunistic scheduling:** what `capability.py` must add (load, thermals, on-battery, VRAM free, a measured
   training throughput), when a worker yields, how pausing and resuming work (checkpoint every N local steps), and how
   H and the shard size adapt.
8. **Measurements and acceptance criteria:** the numbers that decide milestone 1 passed or failed, and the experiment
   protocol to get them.
9. **Risks and open questions**, ranked.

### File B: `docs/dev-notes/DACP-TASKS.md` (the Codex ticket list)

These are ordered tickets, `T01`, `T02` and so on. Each ticket must be completable by a coding agent in **one session
without design decisions**, and must stay under about 400 changed lines. Use this format for each ticket:

```
## T07 — <title>
Depends on: T03, T05; OPEN BUGS that must be fixed first: DHCA-2
Files: src/hera/dacp/<x>.py (new), src/hera/dhca/protocol.py (add messages only)
Do:
  1. <precise step, with names of classes/functions/fields and their types>
  2. ...
Tests (write first, in tests/test_dacp_<x>.py):
  - test_<name>: <input> -> <exact expected outcome>
  - ...
Done when: <commands to run, all green; specific behaviours observable>
Must not: <the specific rules most at risk in this ticket>
```

Ticket rules:
- Order the tickets: pure data types and codecs first, then the state machines, the stores and schema, the worker
  side, the coordinator side, verification, the end-to-end simulation (extend `dhca/sim.py`, with no GPU), and the
  opt-in real-hardware runner last.
- The first tickets must not need any third-party package. Put the ML-library tickets behind DR2's interface and make
  them optional.
- Include a ticket that adds DACP to the network-isolation and import allow-list tests, so the boundaries are
  enforced.
- Include an end-to-end *simulated* ticket in which a fake trainer produces deterministic deltas, a corrupted worker is
  injected, and the run must reject it and still converge on a toy objective. This is the CI-provable version of the
  milestone.
- Mark each ticket whose design depends on an owner decision with `BLOCKED-ON: DRn`. Codex will skip it until the
  owner fills in that DR.

## 4. How to work

- Think hard, and look at things from the attacker's side as well as the builder's. Where research matters (DiLoCo,
  OpenDiLoCo, INTELLECT-1/2, TOPLOC, Byzantine-robust aggregation, LoRA merging, federated learning poisoning), state
  what the published result says and how sure you are. Mark claims you cannot verify.
- Prefer boring, testable mechanisms over clever ones. Reuse HERA code by name wherever possible.
- If you find a bug in existing HERA code while reading, list it in a short "Found while designing" appendix in
  File A, in the OPEN-BUGS.md table format. Do not fix it.
- End your reply with the two files in full. Put each in its own fenced block, with the file path as a heading above
  it.
