# HERA — Decentralized Adaptive Compute Protocol (DACP)

Opportunistic micro-training using spare compute. **Status: future R&D, not started.** Priority: strategic R&D.

**Objective:** a fault-tolerant, progressively decentralized protocol that turns underused consumer and enterprise
computers into a collaborative AI training network.

## 1. Opportunistic compute layer
- A lightweight, opt-in node client.
- Automatically detect available GPU capacity, VRAM, bandwidth, power use and thermal limits.
- Predict when resources will be available and adjust workload sizes to match.
- Pause, checkpoint and resume work without disrupting the device owner.
- Support mixed hardware and intermittent connectivity.

## 2. Decentralized orchestration
Replace the single training coordinator with independently run coordinators that work together:
- peer discovery through a distributed hash table;
- signed training-job manifests;
- work assigned by each node's capabilities;
- task leases that expire, with automatic reassignment;
- coordinator discovery, replication and failover;
- node identities that are cryptographically authenticated.

A training job must be recoverable if its original coordinator becomes unavailable.

## 3. Adaptive distributed training
Research optimization techniques that need little communication and suit mixed devices on the public internet.
Investigate:
- DiLoCo-style local optimization;
- asynchronous federated learning;
- gradient compression and sparse updates;
- LoRA and other parameter-efficient fine-tuning;
- distributed mixture-of-experts;
- scheduling based on measured compute and communication costs.

Avoid requiring unreliable consumer devices to stay continuously in sync.

## 4. Verifiable computation
Design a validation layer that does not inherently trust workers:
- signed computation receipts;
- random independent recomputation;
- reproducible execution environments;
- statistical anomaly detection;
- aggregation that resists Byzantine (malicious or faulty) workers;
- node reputation and resistance to Sybil (fake identity) attacks;
- optimistic verification with dispute resolution.

Cryptographic signatures alone must not be treated as proof of correct computation.

## 5. Distributed model state
- Keep versioned model checkpoints in replicated, content-addressed storage.
- Each checkpoint references its predecessor, its training configuration, the contributions accepted into it and its validation attestations.
- Support checkpoint recovery, rejection of stale updates, rollback, and a consistent way to agree on the canonical model version.

## 6. Privacy and security
- Explicit consent and configurable resource limits.
- Sandboxed workloads.
- Encrypted communications.
- Restricted access to sensitive training data.
- Defenses against model poisoning, data extraction and malicious workloads.
- Research trusted execution environments and privacy-preserving aggregation where they fit.

Never send confidential training data to untrusted workers by default.

## 7. Contribution economy
Credit useful computation to individual participants. Rewards should reflect verified work, reliability, validation
costs and how available a node's resources are. Start with non-transferable compute credits. Look at decentralized
settlement and financial incentives only after computation and verification work.

## 8. Initial proof of concept
Run an experimental network with three independent coordinators and several GPU workers, fine-tuning a small open-weight
model together on public training data. Demonstrate:
- workers joining and leaving during training;
- automatic reassignment of work;
- a coordinator failing and recovering;
- detection of deliberately corrupted updates;
- recoverable model checkpoints;
- measurable model improvement;
- competitive communication overhead and cost per useful training step.

## Long-term vision
HERA becomes a general-purpose compute network, run by independent operators, for AI training, inference, autonomous
agents and other distributed workloads, without depending on a single cloud provider.

## Starting points already in HERA (as of Dec 2026)
- `dhca/`: the two-machine protocol (pinned TLS pairing, offers and leases, resumable blob transfer). This is the seed of sections 1 and 2.
- `capability.py`: the hardware probe for GPU, VRAM, runtimes and unknowns (section 1).
- `oracle/`, receipts and the translog hash chain: verification that does not trust the worker (section 4).
- `artifacts/`: content-addressed store (section 5).
- `experiments/`: the ledger with promotion and rollback rules (section 5).
- `privacy/` and `sandbox.py`: egress gateway, privacy classes, sandboxed workloads (section 6).
- `ledger.py`: spend reservations (a possible base for the section 7 credits).
