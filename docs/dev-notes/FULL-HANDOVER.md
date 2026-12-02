# HERA full handover (Dec 1 2026)

This is the single entry point for whoever picks HERA up next, whether a person, Claude chat (Fable) or Codex CLI.
It covers what HERA is, the state it is in, how the work is split from here, and where everything lives.

Three documents go with it:

| File | For | What it is |
|---|---|---|
| this file | everyone | context, state and plan |
| [FABLE-DACP-PROMPT.md](FABLE-DACP-PROMPT.md) | Claude chat, Fable model | the full architect prompt for DACP milestone 1. Fable does the heavy planning. |
| [CODEX-LOOP.md](CODEX-LOOP.md) and [/AGENTS.md](../../AGENTS.md) | Codex CLI | the loop prompt and standing rules for fixing bugs, and later for building Fable's tickets |

Older context, if you need it: `docs/HANDOVER-NEXT.md` (Nov 24), `HANDOVER.md` (Nov 17), `docs/BUILD_PLAN.md`,
[HANDOFF.md](HANDOFF.md) (short version of this file), [OPEN-BUGS.md](OPEN-BUGS.md), [CLEANUP-LATER.md](CLEANUP-LATER.md),
`docs/ROADMAP-DACP.md`.

Newer (2 Dec): [HANDOVER-ALEX.md](HANDOVER-ALEX.md) (agent loop, [WORK-QUEUE.md](WORK-QUEUE.md)), [HANDOVER-CONNOR.md](HANDOVER-CONNOR.md) (design and review), [STRATEGY-PROMPT-2026-12.md](STRATEGY-PROMPT-2026-12.md) (enterprise strategy session, fact-checked), `docs/research/decision-models/`.

---

## 1. What HERA is

A coordinator that gets coding tasks done by AI models and only calls a task done when it passes checks the model
could not tamper with. It works on a fixed monthly budget, and by default no code may leave the machine. It is a
private project for a group of four; each member runs their own copy. It is in Python 3.11+, and the core uses only
the standard library.

The main parts, with their source paths under `src/hera/`:

| Part | Where | Role |
|---|---|---|
| Egress gateway, labeller, grants, scanners | `privacy/` | the only code allowed to touch the network or API keys; default-deny; transmission log |
| Translog | `privacy/translog.py` | hash-chained log of everything sent |
| Sandbox | `sandbox.py`, `workspace.py` | macOS `sandbox-exec`, Linux `bwrap`; runs candidate code and checks |
| Oracle | `oracle/` | frozen check store, pytest and node adapters, contract checks, audit, receipts, verdicts, disputes |
| Agent | `agent/` | implementer loop, orchestrator, recovery ladder, resume and continue |
| Providers | `providers/` | OpenAI-compatible, Anthropic and Grok adapters plus dialects; all go through the gateway |
| Ledger | `ledger.py` | spend reservations and caps (per day, per month, strong-tier share) |
| Model host | `modelhost.py`, `modelpolicy.py`, `runtimes.py` | supervises a local model server such as `mlx_lm.server` |
| Artifacts | `artifacts/` | content-addressed store, tree manifests, pinning, gc |
| Experiments | `experiments/` | hash-chained experiment ledger with promotion and rollback rules |
| Decide | `decide/`, `decisions.py` | advisory decision interface and log; never in the verdict or privacy path |
| DHCA | `dhca/`, `worker/` | two-machine worker protocol: pinned mTLS, probes, offers and leases with fencing epochs, 1 MiB blob transfer, dispatch, reliability |
| Capability | `capability.py`, `hostcheck.py`, `probe.py` | hardware, GPU and runtime probing |
| Tool packs | `toolpacks/` | approved-by-hash external tools |
| CLI | `cli.py` | `hera ...`, about 2800 lines |
| Store | `store/db.py` | SQLite, `SCHEMA_VERSION = 14`, migrations only, never edit an old version |

The design docs in `docs/` hold the specs: `DHCA.md`, `DHCA-v2.md` (decisions D1 to D5 and the threat table),
`ARTIFACTS.md`, `EXPERIMENTS.md`, `ORACLE.md`, `SANDBOX.md`, `SCANNERS.md`, `PROVIDERS.md`, `AGENT.md`, `CAPABILITY.md`,
`DECISIONS.md` and `MODELHOST.md`.

## 2. Project rules (from README; non-negotiable)

1. The core is standard library only. Third-party packages go at the edges, behind an interface in `interfaces.py`.
2. No machine-specific paths. Everything lives under `HERA_HOME` via `paths.py`.
3. Only the egress gateway touches the network or keys. The exceptions are `modelhost.py`, which may talk only to
   127.0.0.1, and the worker program `worker/server.py`, which is an mTLS listener and a loopback forwarder.
   `tests/test_network_isolation.py` enforces this.
4. Default-deny. When anything is uncertain, block. Never "send and warn".
5. No model is in the privacy or verdict path.
6. The implementer never sees hidden checks. Checks are frozen before implementation.
7. Hitting a budget cap ends a task as "budget-censored". It is not a failure.
8. Nothing private goes in the repo: no keys, `hera.toml`, policy, deny-list terms or real repo content.
9. Every change comes with tests, and the tests run on macOS and Linux in CI.
10. Each member runs their own coordinator. No shared server or shared key.

Session rules added during this work:
- Never weaken a safety, privacy, tamper or sandbox check to make a test pass.
- Tests never touch the real `~/.hera`. `tests/conftest.py` points `HERA_HOME` at a temporary directory.
- Never stop the owner's local model server on port 8080. Never expose port 11434 publicly.
- Secrets come in through `op run` or environment variables. Never hard-code or print them.
- Commit as `Claude <noreply@anthropic.com>`, or as the tool's own bot identity. The owner's email must not appear
  in commits.
- Ask the owner before deleting files outside the repo or changing hook configuration.
- Paid model runs only with the owner's permission. Use local or free models first.

## 3. State on Dec 1 2026

- **GitHub:** `Gryxz/hera`. Branches `main` and `macos-mlx-fixes` were both at `2aae2cf` before this handover commit.
  The owner's local branch `integration` tracks `origin/macos-mlx-fixes`. `gh` is authenticated on the owner's Mac,
  and `git push` works there.
- **Tests:**
  - The last full suite run had 5032 passed, 120 skipped, 0 failed, and took about 28 minutes on an M1 Pro.
  - The open-bug tests passed as expected: 49 passed, 1 skipped, 73 xfailed.
  - CI runs macOS and Ubuntu on Python 3.11 and 3.13, with an experimental Windows job.
- **Real-world use:** one real local model run so far, `mlx_lm.server` with Qwen3.5-9B on a 16 GB M1 Pro.
  `hera providers check --full` passed 5/5 and the toy pilot task passed. No hosted provider has been called yet.
- **Commits from this work (since `499b4bc`):**
  - Hardening fixes:
    - worker server, inference parsing and report;
    - runtimes, setup wizard, trajectory and dataset;
    - capability, hostcheck, lessons and dataset canonical form;
    - compat, probe, experiment store and read paths, records and certs;
    - experiment `usable()` subject hash, worker runtime limits and lease release on failure, and `chat_subset` encoding.
  - The DACP roadmap.
  - The bug ledger: OPEN-BUGS.md, HANDOFF.md and CLEANUP-LATER.md.
- **Open bugs:** 64 entries in [OPEN-BUGS.md](OPEN-BUGS.md).
  - Workflow hunt: 59 bugs (4 high, 35 medium, 20 low).
  - Earlier hunts: LOOP-1, ORCH-1, ORCH-2, DATASET-1 and PROMO-1.
  - Every entry has a strict-xfail test, and `grep -rn "OPEN BUG" tests/` lists them.
  - A skeptic agent already tried to refute each one, except ORACLE-1.
- **High severity (fix first):**
  - **SANDBOX-1:** candidate code can list the login keychain through securityd, because the sandbox profile leaves
    mach-lookup open.
  - **SCANNERS-5:** a card number followed by an expiry or CVV is missed, because the greedy regex swallows them.
  - **ARTIFACTS-3:** gc deletes the members of a pinned tree whose manifest is over 64 MiB.
  - **DECIDE-1:** the `--check-hash-based-pycs <value>` flag fools the model-launch parser, so the runtime, lock and
    offline environment checks are skipped.
- **Needs the owner's decision.** These are my recommendations; they are not implemented.
  - **DATASET-1** (which privacy class dataset export uses). Recommendation: the *stricter* of the class at run time
    and the class now (default-deny), and write `repo_policy` at run time from now on.
  - **PROMO-1** (whether open disputes count as failures in the rollback rate). Recommendation: leave open disputes
    out of the rate, and block both promotion and rollback while any dispute on the subject is open. A dispute is
    "unknown", not "fail".
- **Coverage:** every area was hunted once, with one finder and one skeptic each. A second loop-until-dry round is
  worthwhile over scanners, providers, toolpacks, artifacts and cli.
- **Owner-only step still to do:** a real end-to-end `hera run` on a second toy task with the local model, where a
  human approves the summary.

## 4. The plan from here (division of labour)

```
            ┌──────────────── Claude chat (Fable) ────────────────┐
 repo zip → │ design only: DACP milestone 1 architecture, threat   │ → DACP-MILESTONE-1.md
            │ model, decision records, ordered Codex tickets      │   DACP-TASKS.md
            └──────────────────────────────────────────────────────┘    (branch dacp-design)
                                                                         │
            ┌──────────────── Codex CLI (local, in a loop) ───────────────────┐
 Phase A →  │ fix OPEN-BUGS.md, highest severity first (branch codex-fixes)   │
 Phase B →  │ after A's blockers merge: build DACP-TASKS.md ticket by ticket  │
            │ (branch dacp-m1), one ticket per loop iteration                │
            └──────────────────────────────────────────────────────────────────┘
```

- **Fable does the heavy thinking:** architecture, trade-offs, threat model, decision records for the owner, and a
  ticket list so precise that Codex never has to make an architectural choice. Fable writes no code.
- **Codex does narrow, test-driven work in a loop:** one bug or ticket per iteration, prove it with a test, run the
  relevant tests, commit, and update the ledger file. It does not redesign anything. When a ticket is ambiguous it
  writes the question into the ledger and moves on.
- **The owner:** approves Fable's decision records, decides DATASET-1 and PROMO-1, merges PRs, and runs the real
  hardware steps.
- **Order:** Phase A and Fable's design run in parallel. Phase B starts only after the bugs Fable lists as blockers
  for each ticket are fixed. At minimum, that is the DHCA, SANDBOX and ARTIFACTS entries.

## 5. Branches

| Branch | From | Purpose |
|---|---|---|
| `main` | n/a | merged, green work |
| `codex-fixes` | `origin/main` | Phase A bug fixes. Open a PR per batch of about 5–10 fixes. |
| `dacp-design` | `origin/main` | Fable's two docs, committed as they are. Open a PR so the owner can review. |
| `dacp-m1` | `main`, after the Phase A blockers merge | Phase B tickets |

## 6. How to run things

```
python3.12 -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/python -m pytest -q -p no:cacheprovider                       # full suite, ~28 min on M1 Pro
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_scanners.py
grep -rn "OPEN BUG" tests/                                              # every open bug test
grep -l "hera.privacy.scanners" tests/*.py                              # tests touching a module
```

- When working in a git worktree, give it its own venv, or run pytest with `-o pythonpath=src`. Otherwise the tests
  import the main checkout's code.
- `SANDBOX-1`'s test only runs with `HERA_TEST_REAL_KEYCHAIN=1`, because it reads the real login keychain.
- The macOS sandbox tests skip on Linux, as expected.

## 7. Traps learned in this work

- The import allow-list test (`tests/test_network_isolation.py` and friends) fails if a module gains a forbidden import,
  for example `subprocess` in `worker/runtime.py`. Fix the design, not the test.
- Never merge into a checkout while the full suite runs from it, or the result mixes two versions of the code.
- Strict xfail: once a fix lands, the test XPASSes and *fails*. Delete the `xfail` marker in the same commit.
- Many "crash" bugs come down to `RecursionError` or `OverflowError` escaping a handler that catches only `ValueError`,
  or `int()` on more than 4300 digits. Fix that class of bug consistently.
- Unicode traps: `str.lower()` changes length, casefold output is not NFC, and surrogateescape file names break
  `.encode('utf-8')`.
- A sandbox nested inside Codex's own sandbox may fail with "Operation not permitted". See CODEX-LOOP.md.
