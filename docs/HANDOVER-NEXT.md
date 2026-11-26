# Handover for the next person (2026-11-24)

Read this first. It says what HERA is today, where the code lives, how work was done, what is
left and exactly how to carry on. Older context: `HANDOVER.md` (17 Nov), `docs/BUILD_PLAN.md`.

---

## 1. Where things stand (one screen)

| Item | State |
|---|---|
| Branch that is the source of truth | `integration`, in the local repo (see section 2). **Not on GitHub**: push to `Gryxz/hera` is denied for the `ConnorAMV` account |
| Tests | full suite green: see the last line of section 9 for the final count. Skips depend on the machine: the build container now has bubblewrap, so far fewer skip than before |
| Schema | `SCHEMA_VERSION = 12` (`src/hera/store/db.py`) |
| Core dependencies | none (`dependencies = []`, standard library only) |
| Has HERA called a real model? | **No.** Everything is tested against fakes. The first real call is an owner step (section 6) |
| Has HERA run on the real Mac or PC? | **No.** One-command setup for Mac, Linux and Windows exists but only ran against stubs or on this Linux box (section 6) |

**Built and merged in the 2026-11-22/23/24 sessions** (all with tests; risky ones reviewed by the coordinator model "Fable"):

- Storage and learning records: artifact store (v8), experiment ledger (v9), trajectories (v7), dataset export, tool packs (v10), decision log (v11).
- Inference interface: router, output recorder, adapters for OpenAI-compatible APIs, llama.cpp scoring and command jobs, `hera probe api|local`.
- Decision interface (advisory only): `decide/` core and rules, wired in `rules` mode; calibration maths (`decide/calibrate.py`); measured routing table (only takes effect through a promoted ledger experiment).
- DHCA tier 1 (send independent jobs to another machine): wire protocol, leases with fencing epochs, scheduler (plus an optional `E[C]` ranking, **off by default**), worker runtime and listener, file transfer in 1 MiB slices, gateway worker path with mTLS and pinned certificates, the dispatch driver (`dhca/dispatch.py`), reliability estimates, CLI (`hera worker add|list|probe|remove`, `hera jobs list`, `hera sim`, `hera verify --worker NAME`).
- Safety seals: authority isolation test (SEC.1/SEC.1b), "never leaves this machine" labels for hidden checks and receipts, minted at the source and impossible to weaken (W4.5b/W4.5c).
- Operations: `scripts/update-from-bundle.sh`, `hera doctor` (grouped, plain-language, with `--report`), `docs/TROUBLESHOOTING.md`.

**New in the 2026-11-23/24 session** (all merged; Fable reviewed every one except OPS-X.5 and R9.4):

- One-command setup on Mac, Linux and Windows (OPS-X.1 to X.5): `scripts/setup-mac.sh` (now installs what is missing), `scripts/setup-linux.sh` (apt/dnf), `scripts/setup-windows.ps1` + `Setup-Windows.cmd` (WSL2 via `wsl.exe`, then the Linux script), and the `hera setup` wizard (finds Ollama/LM Studio on loopback, writes `hera.toml`, `--json` for a future GUI). Docs: `START-HERE.md`, `docs/SETUP-*.md`.
- Auto-install policy (plan `OPS-X-PLAN.md` §2): fixed allowlist of packages, official sources only, no `curl | sh`, the exact commands are shown and one yes is asked, sudo only for the package manager, nothing ever weakens the machine. Only `--check-only` changes nothing; `--no-install` skips only the system installs (Xcode tools and Python on Mac, system packages on Linux) and still installs HERA into `.venv`.
- W4.G + W4.G2: typed hash/UUID/nonce fields on worker control headers are scanned as placeholders, so random hex no longer trips the personal-data scanner. The scan copy is built by the gateway in `privacy/control_scan.py` (no caller-supplied copy; `privacy/` no longer imports `dhca/`).
- FIX.1: the tool draft probe runs in the sandbox with the argv's local files exposed read-only (deny-listed files and multi-link files never exposed).
- R9.1 to R9.4: Tailscale runbook `docs/TWO-MACHINES.md`, certificate helper (doctor checks openssl), `hera worker pair` (on the PC) and `hera pair NAME '<line>'` (on the Mac), and a worker that misses the ready poll is skipped as absent, not scored as a fault.
- SEC.3 + SEC.3b: `models.lock` (digest allow-list under `HERA_HOME`) and loader policy (safetensors/GGUF only, no pickle, no `trust_remote_code`, no model-selecting extra args or raw-command bypasses, no llama.cpp `--rpc`); `hera model add|list|remove`.
- W5.A2c: the routing table is recomputed from its linked report; exact label class; event when an invalid table falls back to rules.
- W4.8: tier 2. A worker serves one locked model as a remote provider (non-streaming), plus the tier-2 router.

---

## 2. Where everything lives (the build machine)

| Path | What |
|---|---|
| `/home/claude/gryxz/hera` | The repo. Branch `integration` = source of truth. It is a **shallow clone** rooted at `f24c460` (GitHub `main`) |
| `/home/claude/out/IMPLEMENTATION-WAVES.md` | The build plan: 16 waves, every unit's MAY TOUCH and DONE WHEN, plus dated notes at the end (review outcomes, follow-ups, flakes). **The to-do list.** Copy in the claude.ai project as `claude/HERA-implementation-waves.md` |
| `/home/claude/out/LONG_HORIZON.md` | Goals, rules R1–R12, gates G0–G6, status boards, coordinator protocol (§7), lessons (§8b). Project copy: `claude/HERA-long-horizon.md` |
| `/home/claude/out/arch/` | Architecture doc and research R1–R8 |
| `/home/claude/out/mac-repo` | A separate repo used only to make the Mac bundle (section 5) |
| `/home/claude/out/bundles/` | `hera-local-<time>.bundle` = incremental backups of `integration` (from `f24c460`); `mac/hera-full.bundle` = the file the owner clones on the Mac |
| `/home/claude/wt/<unit>` | One git worktree per unit while it is being built (removed after merge) |
| `/tmp/hv` | The main session's venv for running the full suite on `integration` |

If the build machine is gone: the owner has the last `hera-local-*.bundle` and `hera-full.bundle`
(sent in chat). `git clone -b integration hera-full.bundle hera` gives the whole tree (one squashed
commit per update). To restore real history, fetch `Gryxz/hera` `main` and then
`git fetch hera-local-<time>.bundle integration`.

---

## 3. How the work was run (keep doing it this way)

**Roles (owner rule).** "Fable" (the top model) **never writes code**. It is used sparingly: planning,
gate decisions, and reviews of high-risk diffs (privacy, verdicts, authority/promotion, network,
schema, leases). Opus builds specs, schema, privacy/network/protocol code. Sonnet builds tests, CLI,
docs, small modules. The main session dispatches, verifies and merges. Slow is fine; tokens matter.

**One unit, step by step.**
1. Pick the next unit from `IMPLEMENTATION-WAVES.md`. At most 3 in parallel, and never two that touch `store/db.py`, `cli.py` or `interfaces.py` at the same time.
2. `cd /home/claude/gryxz/hera && git worktree add /home/claude/wt/<id> -b unit/<id> integration`
3. Brief the builder with: the unit id and model, the worktree, "make your own venv there" (`python3 -m venv .venv && .venv/bin/pip install -q -e ".[dev]"`), READ FIRST files, **MAY TOUCH** list, **DONE WHEN** items copied from the plan, the implicit rules (below), and the commit trailer. Ask for a report under 150 words with the exact last line of the full suite.
4. When it reports, verify yourself (never trust the report):
   - `git diff --stat integration...unit/<id>` matches MAY TOUCH;
   - `git diff integration...unit/<id> | grep -nE "^\+.*(mark.skip|xfail)"` shows nothing new except true platform guards;
   - `tests/test_network_isolation.py` and `tests/test_portability.py` unchanged;
   - `pyproject.toml` still has `dependencies = []`.
5. If the plan marks the unit "Fable: yes", save the source diff to a file and ask Fable for PASS/BLOCK with numbered findings. BLOCK → send the findings back to the same builder (or a new one pointed at the worktree), then re-check only the fix.
6. Merge one at a time: `git merge --no-edit unit/<id> -m "Merge <id> (...)"`, then `git worktree remove --force /home/claude/wt/<id>`.
7. After a batch of merges, run the full suite **in the background** (it takes 13–17 minutes, longer than a foreground command may run):
   `/tmp/hv/bin/pip install -q -e . && /tmp/hv/bin/python -m pytest -q -p no:cacheprovider | tail -3`
   then poll its output file in a wait loop.
8. Append a dated line to the end of `IMPLEMENTATION-WAVES.md` (what merged, follow-ups found), make bundles (section 5) and send them to the owner.

**Implicit rules every unit obeys.** Full suite ≥ the current count; no new skip/xfail; only MAY TOUCH files;
standard library only; isolation and portability tests unedited; invented test data only; no real
provider call; no clock read in pure functions; schema changes only where the plan assigns a version,
always with a `BEFORE INSERT … WHEN EXISTS … RAISE` guard (SQLite `INSERT OR REPLACE` skips UPDATE/DELETE triggers).

**Commit identity and trailer** (every commit):
```
git -c user.name=Claude -c user.email=noreply@anthropic.com commit -m "<message>

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>
Claude-Session: https://claude.ai/code/session_0166WX6vW4VobZaMoCt7rwcG"
```

**Coordinator lessons (2026-11-24).**
- A reviewer finding often comes back as a "caller-supplied bypass" (W4.G2: a caller-supplied scan copy; R9.3: a forged cert in the pair view). When you brief Fable, ask explicitly: "who can call this, and with what?"
- Run the full suite after each batch of merges. It caught the `privacy/` to `dhca/` import (authority-isolation tests) that every targeted test missed.
- Test edits need the owner's yes. Batch them into one question per wave, not one per test.
- A builder's own new test files from the same wave were sometimes adjusted to a new, safer form (alias quoting, test helper names). The coordinator checked each such edit; none weakened an assertion.

**Editing existing tests.** The environment blocks builders from editing tests outside their MAY TOUCH
list. When a new, stricter behaviour makes an old test wrong, ask the **owner** (not Fable) for a yes,
then make the minimal edit that keeps every assertion. Never weaken a check to make a test pass.

**If a builder is lost** (server restart), its worktree survives: start a new builder pointed at the
worktree with "read `git status` and `git diff` first, then finish".

---

## 4. The rules you must not break

`README.md` "Rules" 1–10 are binding. In short: standard library only in core; no machine paths
(everything under `HERA_HOME`); only the egress gateway touches the network (exceptions:
`modelhost.py` loopback, `worker/server.py` listener, both pinned by `tests/test_network_isolation.py`);
default-deny privacy labels; no model in the privacy or verdict path; the implementer never sees
hidden checks; a budget cap is not a failure; nothing private in the repo; every change has tests.
A worker's result is advisory: the coordinator always re-verifies with the oracle.

---

## 5. Making bundles (GitHub push is blocked)

**Backup bundle** (for GitHub later):
```
cd /home/claude/gryxz/hera
git bundle create /home/claude/out/bundles/hera-local-$(date -u +%Y%m%d-%H%M).bundle f24c460..integration
```

**Mac bundle.** The repo is shallow, so it cannot make a self-contained clone bundle. Use the side repo
and always commit **on top of** its previous commit, so the Mac's `update-from-bundle.sh`
(`git pull --ff-only`) keeps working:
```
M=/home/claude/out/mac-repo; S=/home/claude/gryxz/hera
cd $M && git ls-files -z | xargs -0 rm -f
git -C $S archive integration | tar -x -C $M
git add -A && git -c user.name=Claude -c user.email=noreply@anthropic.com commit -q -m "HERA for Mac, from integration $(git -C $S rev-parse --short integration)"
diff <(git -C $S ls-files) <(git ls-files) && echo same-files
rm -f /home/claude/out/bundles/mac/hera-full.bundle
git bundle create /home/claude/out/bundles/mac/hera-full.bundle integration
```
Keep the file name `hera-full.bundle`: the Mac guide uses it.

**When GitHub push works:** fetch `main`, check that `integration` sits on `f24c460`, push `integration`, open one PR, and let CI (macOS + Linux) run. From then on CI is the authority, not this container.

---

## 6. What only the owner can do (gates stay open until done)

In order of value:
1. **Mac setup** (`START-HERE.md`: one command, then `hera setup`), then the hardware form (`docs/HARDWARE_CHECK.md`, Part 3 on). Report any ✗ with `hera doctor --report`.
2. **First real call (E0):** put a provider key in the env var named by `key_env`, then run `hera probe api <dest>` and `hera probe local`. This closes the "nothing has called a real model" gap and may surface wire-format fixes (unit W0.4).
3. **Pilot S10 (gate G1):** pick 8 of the 12 tasks in `docs/pilot/candidates.md`, write and approve the checks, run both arms, run `hera report`, decide "continue". **If the pilot is negative, the plan says to stop and re-argue DHCA and training.**
4. **Two-machine run (E4):** follow `docs/TWO-MACHINES.md` (Tailscale on both machines; the PC needs Windows 11 22H2+ with WSL2 in mirrored mode). On the PC run `hera worker pair` and copy the one line it prints. On the Mac run `hera pair NAME '<line>'` with that line pasted in quotes. Then `hera worker probe` and `hera verify --worker NAME` on a real task.
   - Owner answers (2026-11-23): personal use; Mac and PC are often on different networks (so a tunnel is needed); installing Tailscale is OK; the pairing method is approved.
   - On the Mac, MLX models need `hera model add <folder>` once before a worker or router can use them (repo ids are refused for now).
4b. **First real runs of the new setup paths:** `scripts/setup-linux.sh` (the friend's machine) and `scripts/setup-windows.ps1` (a real Windows PC). Each should send `hera doctor --report`.
5. Later: S5 MLX run (20 cycles under 9 GB), real LoRA training and evaluation runs (gates G5, G6), every promotion, yes/no on new optional dependencies, where datasets and weights live (W6).

---

## 7. What is left to build (priority order)

The plan file has full specs. Keep it small and do not run ahead of the owner.

**(a) Small follow-ups from this session's reviews** (none blocking):
- Gateway connect bound for tier 2: a short connect timeout separate from the 600 s generation deadline, so a worker that sleeps after a good ready poll cannot stall 600 s.
- Routing-report provenance check (origin, pin, `dataset_hash`) **before pilot data drives routing**. W5.A2c proves the table is consistent with its report, not where the report came from; the loader ignores `local:report` origin, the `rule:report` pin and `dataset_hash`.
- Confirm on real vLLM that it rejects a second positional argument.
- Load-time warning for plain `uvx` / `pipx run` raw commands.
- Stale comment in `tests/test_network_isolation.py` ("only GET /v1/models").
- Teacher-review flake (never reproduced): `test_teacher_review_recording.py::test_a_failing_recorder_changes_nothing_about_the_task` (7 vs 8 calls; suspected silent retry after a transport failure).
- W4.2c is not wired into dispatch (flag off, nothing reads it). Wire it only after real two-machine numbers exist.
- The shell alias with spaces in the path is now quoted; keep an eye on it in the first real runs.
- Mac python.org Team ID is unconfirmed, so setup only opens the download page (no signed-pkg install).
- The Windows, Fedora and Mac setup paths have never run for real.
- Minor: `check_private_file` has an lstat-then-open race (same account only; acceptable, documented).

**(b) Waves 11-16, as before:**
- SEC.2: signed job tokens.
- W4.9: tier choice.
- DEC.4: choice-scoring backend. **Do its blocking transaction fix first.**
- W4.10: spot checks.
- INF.5, W5.A3, W5.B0 (training spec), W0.5 (MLX worker), LRN.0/1.
- W5.B1-B4: LoRA runners, evaluation, adapter loading.
- W5.C0: RL spec.
- W6.1: version-control research.
- DOC.1: status sync.

Most of these need the pilot (G1) and real hardware (G2) first.

**(c) Deferred on purpose. Do not build without a reason:**
- AEG
- LRN.2-4
- DEC.3, DEC.5
- the LATE backup
- tier 3 (splitting one model across machines)
- DiLoCo pre-training
- friends' machines as workers

**(d) GUI shell.** Decision still open: SwiftUI app or local web UI. The Figma design is final. The H-check logo is the app icon; the Orbit and Stack icons are used on two setup screens. `hera setup --json` is the backend contract.

---

## 8. Known traps

- The full suite is too long for a foreground command. Always run it in the background and poll.
- Several builders running full suites at once load the machine. Timing-sensitive DHCA tests failed under that load (W4.F was investigating). If one fails, rerun it alone before believing it. Then fix the cause; never add a retry.
- Version-pinned assertions (`SCHEMA_VERSION`, `REFERENCING_TABLES`, the `decide/` file set in `tests/test_decide_core.py`) must change when you add a schema version or a new `decide/` module.
- New tables referencing artifacts need gc roots, and foreign keys to receipts and artifacts use `ON DELETE RESTRICT`.
- Only 2 CPUs: at most 2 builders at once, and no builders while the full suite runs.
- Start the full suite with `nohup` (in the background) so a dropped shell does not kill it.
- The build container now has a working `bwrap`. Sandbox-dependent tests that used to skip now run (and found FIX.1). Do not assume a skip count from older notes.
- Writing project docs from this session: `project_read` the doc first, or the write is refused.

---

## 9. Final state at hand-off

- Final commit on `integration`: `the hand-off docs commit on top of 85dee74`.
- Last full suite: `4641 passed, 2 skipped (15m46s, on 85dee74)`.
- Merged, in order:
  - 2026-11-23 (day): Wave 7 INF.4, SEC.1, W4.5; W4.5b; OPS.1, OPS.2; Wave 8 W4.7, W4.6, W4.C, Checkpoint A, W4.D, W4.5c; DEC.2, SEC.1b; Wave 9 W4.2b, W5.A2; Wave 10 (part) W4.2c, W5.A2b, W4.F.
  - 2026-11-23/24 (this session): OPS-X.2; W4.G; OPS-X.1; OPS-X.4; OPS-X.3; OPS-X.5; FIX.1; W4.G2; R9.4; R9.1 + R9.2; SEC.3; R9.3; W5.A2c; SEC.3b; W4.8.
- Not started: SEC.2, W4.9, DEC.4, W4.10, INF.5, W5.A3, W5.B0, W0.5, LRN.0/1, W5.B1-B4, W5.C0, W6.1, DOC.1 (section 7b).
- No worktrees are open (`git worktree list` shows only the main checkout).
- The owner has the latest `hera-full.bundle` (Mac) and `hera-local-<time>.bundle` (backup) from the last hand-off; make fresh ones after the final commit (section 5).
