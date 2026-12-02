# Strategy session prompt (Dec 2026): checked against the repo

Connor drafted this on 2026-12-02 as `12_FABLE_STRATEGY_PROMPT.md`, for a Claude Code or Fable strategy session that
produces `docs/STRATEGY_2026-12.md`. Its "where things stand" section came from the 17 Nov state. The table below
checks each claim against `main` at `8643035` (2 Dec). The prompt after it is the corrected version to use.

## Fact check

| Claim in the draft | Status | Correction | Source |
|---|---|---|---|
| Milestone 0.1 mostly built (the listed components) | VERIFIED | It is also much larger now: DHCA worker protocol, artifact store, experiment ledger, decision log, tool packs, DACP M1 code through T29, `hera watch`/`report --html`/`bench` | README status; `src/hera/` |
| About 1,330 tests, CI green | INCORRECT | About 5,530 tests. The Mac run on 2 Dec gave 5409 passed and 3 failed. Of those, 2 in `test_continue.py` were fixed in the test file by Alex's loop (A1) and need review; 1 was fixed as macOS-only. CI on `main` was red until then | HANDOVER-ALEX.md "Mac suite"; branch `loop/20261202` |
| No real model has ever been called | INCORRECT | One real **local** run on 2026-11-24: `mlx_lm.server` with Qwen3.5-9B on a 16 GB M1 Pro passed `hera providers check --full` 5/5 and the toy pilot task. **No hosted provider** has been called, and no real repository has been read | README status; START-HERE.md |
| S5 MLX worker not done | PARTLY CORRECT | A real MLX run passed. The memory measurement and the second Mac benchmark are still to do | README status |
| S10 pilot not done | VERIFIED | It still needs a provider key and 8 gold tasks | README "Next step" |
| Native-check forgery needs a VM or container verifier | VERIFIED | Native pytest checks can still be forged in-process (`in_process_only` flags it). Contract checks are closed | README table, `oracle/verify.py` |
| Unsandboxed model server | VERIFIED | | README table; MODELHOST.md:403 |
| Models do not draft checks or summaries | VERIFIED | | README "Still open from S7b/S7c" |
| TS/JS path still Python-biased | PLAUSIBLE | A Node `node --test` adapter exists; jest and vitest are planned for 0.2. Not measured | ORACLE.md |
| Caps of $3 per task, $4 per day, $45 per month | VERIFIED | These are the example-config values, "first values, not measurements" | config/hera.example.toml:4-6 |
| Handover notes dated 17 Nov | OUTDATED | Read `docs/dev-notes/FULL-HANDOVER.md`, `CODEX-HANDOVER.md`, `HANDOVER-ALEX.md` and `HANDOVER-CONNOR.md` (2 Dec) | |
| Language: stay in Python, confirm or reject | ALREADY DECIDED | DR-RUST was approved on 2026-12-02: no Rust now, Rust only as an optional accelerator that clears a measured bar, and `hera bench` collects the numbers. The draft's gateway-in-Rust/Go and verifier-in-Go ideas are new and must be argued against that bar | HERA-UX-RUST-DECISIONS.md, DR-RUST |
| About 10 tests skip when run as root | OUTDATED | About 122 skip on the Mac. The number depends on the sandbox and the platform | Mac suite |
| Team of about 5 | UNVERIFIED | On GitHub today: the owner plus Alex and Connor (write access) | repo collaborators |
| Repo public or private: an open question | MISSING CONTEXT | `Gryxz/hera` is **public now**, while the README says "Private project for a group of four". There is **no LICENSE file**, so by default all rights are reserved | repo settings; no LICENSE file |
| Server coordinator and tenant boundaries for enterprise | CONFLICTS WITH A RULE | README rule 10 says "Each member runs their own coordinator ... Do not add a shared server or shared key." Any server or tenant design relaxes rule 10, so it is an owner decision. DACP DR1 already resolved "several coordinators" *within* rule 10 | README rules; DACP-MILESTONE-1.md DR1 |
| Missing from the draft | | DACP milestone 1 (designed and approved, 22 tickets built, 17 queue items left); the decision-model research (owner decisions pending); 7 open bugs plus hardware items; Alex's loop and Connor's role | WORK-QUEUE.md; docs/research/decision-models/ |

---

## Corrected prompt (paste into Claude Code or Fable)

You are leading HERA's design. The owner, Isa, has given Claude the lead on open design decisions, except those
listed under "Escalate" below. This is a **strategy and planning session**, not a build session: do not change
product code. Your output is one decision document and a pull request containing it.

### 1. Read first (Gryxz/hera, `main`)
- `README.md`, especially "Rules — please do not break these".
- `docs/dev-notes/FULL-HANDOVER.md`, `CODEX-HANDOVER.md`, `HANDOVER-ALEX.md`, `HANDOVER-CONNOR.md`, `WORK-QUEUE.md`
  and `OPEN-BUGS.md`: the state on 2 Dec 2026.
- `docs/BUILD_PLAN.md`, `docs/ORACLE.md`, `docs/AGENT.md`, `docs/MODELHOST.md` and `docs/PROVIDERS.md`.
- The decisions already made: `docs/dev-notes/DACP-MILESTONE-1.md` (DR1–DR8) and
  `docs/dev-notes/HERA-UX-RUST-DECISIONS.md` (DR-UX1, DR-UX2, DR-RUST). **Do not reopen these without new evidence.**
- `docs/ROADMAP-DACP.md` and `docs/research/decision-models/DEC-synthesis-and-plan.md`.
- `git log --oneline -50`, the open branches (including Alex's `loop/*`) and the open PRs.
- If you can run code, run `.venv/bin/python -m pytest -q -p no:cacheprovider` and note the result. It takes about
  30 minutes on an M1 Pro.

Label every conclusion VERIFIED, STRONGLY SUPPORTED, PLAUSIBLE, UNVERIFIED or INCORRECT, and check claims against the
code.

### 2. Where things stand (checked on 2 Dec; re-check anything you rely on)
- **Built:** milestone 0.1 except the pilot; the DHCA two-machine worker protocol; the artifact store; the experiment
  ledger; the decision log; tool packs; DACP milestone-1 code through ticket T29 (the end-to-end simulation); and
  `hera watch`, `hera report --html` and `hera bench`.
- **Tests:** about 5,530.
- **Real models:** one local model run on the M1 Pro, `mlx_lm.server` with Qwen3.5-9B: providers check 5/5 and the toy
  pilot task. **No hosted provider has been called, and no real repository has been read.**
- **Not done:**
  - the S10 pilot (8 gold tasks, bare loop vs HERA loop, `hera report`);
  - the S5 memory measurement;
  - check authoring by models (two blind authors);
  - a verifier that cannot be forged for native checks (a VM or container in 0.2);
  - a sandboxed model server.
- **Open work:** Alex's agent loop is working through `WORK-QUEUE.md`: red tests, DATASET-1/PROMO-1, DACP T21–T36 and a
  second bug hunt. The hardware checks (keychain, Metal and CUDA in the sandbox) wait on real machines.
- **Fixed constraints:**
  - an M1 16 GB MacBook as the baseline, with device-agnostic code;
  - an API budget of $40–50 a month, with example caps of $3 per task, $4 per day and $45 per month;
  - default-deny privacy, with every outbound call through the egress gateway;
  - approvals always come from a person;
  - model sharding across the group's machines must stay possible.
- **The repo is public, with no LICENSE file.**

### 3. What changed (why we are meeting)
1. **Enterprise is the long-term goal.** HERA started as a private tool for four friends. This conflicts with README
   rule 10, so say exactly which parts of rule 10 an enterprise path would relax and when.
2. **Team:** the owner, Alex and Connor are on the repo today, and up to about 5 people may join.
   [ISA: full-time or part-time? Experience levels?]
3. **Language:** DR-RUST stands: Python, with Rust only as a measured, optional accelerator. Evaluate the new proposals
   (the gateway as a separate auditable process in Rust or Go, the 0.2 verifier and sandbox runner in Go, a TypeScript
   dashboard, a later coordinator) **against DR-RUST's bar**. Recommend changing it only with a concrete reason, such
   as process isolation for the gateway, which is a security argument rather than a speed one.
4. **Coordination gap.** HERA makes each change trustworthy but doesn't keep many changes in sync. Proposed fixes:
   - (a) a merge queue that re-runs the frozen checks against the combined code after each merge;
   - (b) models drafting requirements summaries and checks (two blind check authors), approved by a person;
   - (c) splitting features into tasks with interface and contract checks between them;
   - (d) diffs grouped by intent, for fast approval.
5. **Rough timeline view:** pilot 2–4 weeks; 0.2 about 2–3 months; usable for small teams in about 6 months;
   enterprise-ready in about 12–18 months full-time, 2–3x longer part-time. Challenge these numbers.

### 4. Questions to answer
1. **Is the S10 pilot still the next gate?** Set pass and fail thresholds before it runs: the false-pass rate, dollars
   per verified task and the `UNKNOWN` rate. Which result means stop, pivot or continue? Where does DACP sit relative to
   the pilot?
2. **What does enterprise change now?** List the decisions that are cheap now and expensive later: tenant boundaries in
   the store and ledger, the verifier as a reusable service, a coordinator that can run on a server (rule 10), auth and
   identity hooks, and audit export from the transmission log. Separate "decide now" from "build now". Don't let
   enterprise work delay the pilot.
3. **0.2 scope:** re-plan it with enterprise in mind. Where do the merge queue and model-drafted checks go? How do the
   approved DACP and decision-model work fit?
4. **Coordination design:** a short design for merge-queue re-verification and for model-drafted checks, showing how
   both keep the privacy and human-approval rules.
5. **Team and process:**
   - ownership for 5 people (core/oracle, security/infra, frontend, evals, product/customers);
   - branch and PR rules, starting from today's split: agent loop on `loop/*` branches, design work on `connor/*`
     branches, owner merges;
   - CI requirements;
   - one-day onboarding.
6. **Repo and licence:** the repo is public with no licence today. Should it stay public? Which licence? Which
   contributor agreement keeps ownership clean if HERA becomes a company?
7. **Revised roadmap:** milestones with exit criteria, and estimates for full-time and part-time teams.
8. **Top risks and kill criteria:** what would tell us to stop or change direction?

### 5. Output
- Write `docs/STRATEGY_2026-12.md` on a new branch, `strategy-2026-12`, and open a PR. Structure:
  - decisions made, with reasoning;
  - decisions that need Isa, listed separately, each with your recommendation;
  - the revised roadmap;
  - pilot thresholds;
  - risks and kill criteria.
- **Escalate only:** public or private repo, licence and contributor agreement, team commitments, budget changes,
  anything that relaxes a README rule (rule 10 in particular), and anything that reopens an approved decision record.
  Decide the rest yourself.
- End with a summary of under 15 lines Isa can read on a phone.
- If you are in a usage-limited session, write a checkpoint commit at about 60% of it.
