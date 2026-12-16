# Codex live-device loop: debugging HERA on the real machines

This is a loop prompt for Codex CLI, like [CODEX-LOOP.md](CODEX-LOOP.md), but for checks that only mean
something on the owner's real hardware:

- **Mac:** Apple Silicon M1 Pro, 16 GB, macOS, MLX. This is the coordinator.
- **PC:** Windows 11 with a consumer NVIDIA GPU, WSL2 (Ubuntu), CUDA, `bwrap`. This is the worker.

Codex runs this file once per iteration and remembers nothing between iterations. Everything it needs to
remember is in the ledger, [LIVE-DEVICE-LEDGER.md](LIVE-DEVICE-LEDGER.md). The standing rules are in
`/AGENTS.md`. Bug fixes follow [CODEX-FIX-RECIPES.md](CODEX-FIX-RECIPES.md).

**Status of this document:** none of the two-machine or GPU steps below has ever been run on real hardware.
Steps marked **UNCONFIRMED** are the best reading of the code and docs. If a command prints something
different from "You should see", that is a finding: write it in the ledger, do not improvise.

---

## Part A. For the owner (plain steps)

You run one command on one machine at a time. Codex does one check, writes down what happened, and stops.

**1. Open a terminal in the repository.**
- On the Mac: Terminal.app, then `cd` to the `hera` folder.
- On the PC: the **Ubuntu** window (WSL2), then `cd` to the `hera` folder. Not PowerShell.

**2. Make sure the branch and the environment are there** (only the first time on each machine):

```bash
git fetch origin && git switch codex-fixes
python3.12 -m venv .venv && .venv/bin/pip install -e '.[dev]'
```

You should see: a line ending `Successfully installed hera-...`.

**3. Run one iteration:**

```bash
codex exec --sandbox danger-full-access "Follow docs/dev-notes/CODEX-LIVE-DEVICE-LOOP.md exactly. Do ONE check, then stop."
```

Check the exact flag name with `codex exec --help`; it changes between versions. The live checks need the real
sandbox, the real GPU and the other computer, so Codex's own sandbox has to be off for these runs. Only do this
in this repository.

**4. Read the last lines of the ledger:**

```bash
tail -20 docs/dev-notes/LIVE-DEVICE-LEDGER.md
```

- `WAITING-OWNER: ...` means Codex needs you to do something it must not do itself (for example put the PC to
  sleep, paste the pairing line, or run a command in Windows PowerShell as administrator). The exact step is
  written there. Do it, write one line under "Owner notes" in the ledger saying what happened, and run step 3
  again.
- `ALL-PASS` means every check for this machine passed.
- `BLOCKED: ...` means Codex cannot go on. Send that line and the "Evidence" block above it to the developer.

**5. To turn on the GPU checks** (they are off unless you ask), start the iteration like this:

```bash
HERA_LIVE_GPU=1 codex exec --sandbox danger-full-access "Follow docs/dev-notes/CODEX-LIVE-DEVICE-LOOP.md exactly. Do ONE check, then stop."
```

**6. To turn on the keychain check on the Mac** (it lists your real login keychain's item names to a test, and
prints none of them):

```bash
HERA_TEST_REAL_KEYCHAIN=1 codex exec --sandbox danger-full-access "Follow docs/dev-notes/CODEX-LIVE-DEVICE-LOOP.md exactly. Do ONE check, then stop."
```

Things Codex will never do, so you do not have to worry about them: stop your model server on port 8080,
open port 11434 to the network, touch your real `~/.hera`, print a key, or delete anything outside this
repository without asking you first.

---

## Part B. For Codex

### B1. Hard rules (a change that breaks one is wrong even if every check passes)

1. **Never weaken a safety, privacy, tamper, sandbox or budget check to make a live check pass.** If a live
   check only passes with a looser sandbox profile, a wider bind mount, a skipped scanner or a disabled test,
   the check has FAILED. Record it and stop.
2. **Never stop, restart, reconfigure or send load to the owner's model server on port 8080.** No `kill`,
   `pkill`, `launchctl`, `brew services` or `hera host stop|reset` in this loop. No live check binds or
   connects to port 8080. If something needs that port, mark the check `WAITING-OWNER`.
3. **Never expose port 11434.** Do not start anything listening on it, do not change what listens on it, do not
   add a firewall or port-forward rule that covers it. If preflight shows it listening on `*`, `0.0.0.0` or
   `::`, do not fix it yourself: mark `WAITING-OWNER` and say so.
4. **Never touch the real `~/.hera`.** Every live check uses the scratch home `"$HOME/hera-live"` through
   `HERA_HOME` (section B3). The only exception is the opt-in keychain test, which reads the real login
   keychain and only when `HERA_TEST_REAL_KEYCHAIN=1` is already set in your environment. Never set that
   variable yourself.
5. **Secrets come only from the environment or `op run`.** Never write a key, token, pairing line or keychain
   content into a file, the ledger, a commit message or the terminal. The pairing line from `hera worker pair`
   is a one-time password: the owner carries it from the PC to the Mac, never the ledger or git.
6. **Ask the owner before anything destructive or system-changing outside the repository.** That includes:
   deleting or overwriting any file outside the repo and outside `"$HOME/hera-live"` and `/tmp/hera-live-*`;
   `sudo`; `sysctl -w`; firewall rules; `.wslconfig`; installing or removing packages; `wsl --shutdown`;
   putting a machine to sleep. Write the exact step under `WAITING-OWNER` and stop.
7. **Real-GPU checks are opt-in.** Run L6 and L7 only when `HERA_LIVE_GPU=1` is already set in your
   environment. Otherwise mark them `NOT-RUN (needs HERA_LIVE_GPU=1)` and go on.
8. No paid model calls. Nothing in this loop needs an API key. If a command asks for one, stop.
9. Everything in `/AGENTS.md` applies: standard library only, network isolation tests untouched, no push to
   `main`, commit as `Codex <codex@users.noreply.github.com>`.

### B2. The iteration contract

Do these steps in order. Do exactly ONE check per iteration.

**Step 0: orient.**
1. `git status`. If the tree is dirty from an interrupted run, read the diff. Finish it if it is a sound
   partial fix; otherwise `git stash` and say so in the ledger.
2. `git pull --rebase origin codex-fixes` (skip if there is no remote). The other machine writes the same
   ledger.
3. Work out which machine you are on:
   ```bash
   uname -s; uname -m; grep -ci microsoft /proc/version 2>/dev/null
   ```
   `Darwin` + `arm64` = **MAC**. `Linux` with a count of 1 or more = **PC** (WSL2). Anything else: write
   `BLOCKED: unknown machine` as the ledger's last line and stop.
4. Read `docs/dev-notes/LIVE-DEVICE-LEDGER.md`. If it is missing, create it from the template in Part C.
5. Run the preflight for your machine (section B4). It only reads. Write its result in the ledger's
   "Preflight" block, replacing the old one for this machine.

**Step 1: pick exactly ONE check.** Go down the list in section B5 in order. Pick the first check that

- names your machine (or BOTH), and
- is not `PASS` for your machine in the ledger, and
- is not `WAITING-OWNER` (unless "Owner notes" has a newer line answering it), and
- is not `NOT-RUN` for a reason that still holds (opt-in variable not set).

If a check's "Needs" line names an earlier check that is not `PASS`, pick that earlier check. If nothing is
left, write the right last line (Step 6) and stop.

**Step 2: reproduce.** Run the check's commands exactly as written. Keep the last 30 lines of output. Compare
with the pass condition, literally.

**Step 3: classify the result. Exactly one of:**

| Result | Meaning | What to do |
|---|---|---|
| `PASS` | The pass condition holds. | Step 6. |
| `FAIL-ENV` | The machine is not set up (missing package, firewall, not paired, wrong address, Codex's own sandbox in the way). HERA did what it should. | Write the one exact owner step under `WAITING-OWNER`. Step 6. No code change. |
| `FAIL-BUG` | HERA did the wrong thing: a crash, a wrong verdict, a leak, a hang, a refusal that the docs say should not happen. | Step 4. |
| `FAIL-EXPECTED-OPEN-BUG` | The failure is one of the open bugs (its ID is named in the check). | Step 4, using that bug's recipe. |

When you cannot tell `FAIL-ENV` from `FAIL-BUG`, it is `FAIL-ENV` with the question written down. Do not change
code on a guess.

**Step 4: minimal fix (only for a bug).**
1. If the bug has an ID in `docs/dev-notes/OPEN-BUGS.md`, follow its recipe in `CODEX-FIX-RECIPES.md` exactly.
2. If it is new: first write a test under `tests/` that fails for this reason and needs no real device (use
   `tmp_path` and the `conn` fixture; a device-only condition is simulated, as `tests/test_open_*.py` do). Then
   make the smallest change that makes it pass. Add a row to OPEN-BUGS.md under `## Fixed` with the commit
   subject.
3. If the fix would need a design choice, a new dependency, a schema change or a looser check: do not fix.
   Write the test as `@pytest.mark.xfail(strict=True, reason="OPEN BUG LIVE-<n>: ...")`, add the row to
   OPEN-BUGS.md, and record it in the ledger under "Questions".

**Step 5: test.**
1. The new or un-xfailed test, and its file.
2. Every test file that imports the changed module: `grep -l "hera.<module>" tests/*.py`.
3. `tests/test_network_isolation.py`.
4. The live check again. It must now be `PASS`, or the fix is not the fix: revert with
   `git checkout -- src tests` and record `FAIL-BUG (fix attempt reverted)`.

**Step 6: record, commit, stop.**
1. Update the check's row and add an entry at the top of "Log" in the ledger (template in Part C). Evidence is
   at most 30 lines, with no secrets, no keychain item names, no pairing line, no home-directory user name
   (write `~` for the home folder).
2. One commit: `git add -A && git commit -m "LIVE <check id> (<MAC|PC>): <result in plain words>"`. A ledger-only
   commit is normal.
3. `git push origin HEAD` (the branch only, never `main`). Skip if there is no remote.
4. Make the ledger's last line one of:
   - `ALL-PASS <MAC|PC>` when every check for this machine is `PASS` or `NOT-RUN` by the owner's choice;
   - `WAITING-OWNER: <the one step>` when every remaining check waits for the owner;
   - `BLOCKED: <why>` when you cannot continue;
   - otherwise `NEXT: <check id>`.
5. Stop. Do not start a second check.

### B3. The scratch home (use in every check)

Run this at the start of every shell you open for a check. It never touches `~/.hera`.

```bash
export HERA_HOME="$HOME/hera-live"
export REPO_DIR="$(git rev-parse --show-toplevel)"
export PATH="$REPO_DIR/.venv/bin:$PATH"
[ -d "$HERA_HOME" ] || hera init
echo "HERA_HOME=$HERA_HOME"; command -v hera
```

You should see: `HERA_HOME=` ending in `/hera-live`, and a `hera` path inside the repo's `.venv`. If `hera` is
not found, the venv is missing: `FAIL-ENV`, owner step "run step 2 of Part A".

The unit-test commands below do not need `HERA_HOME`: `tests/conftest.py` points every test at a temporary
folder by itself.

### B4. Preflight (read-only, every iteration)

**MAC:**
```bash
git rev-parse --abbrev-ref HEAD
.venv/bin/python --version
lsof -nP -iTCP:8080 -sTCP:LISTEN  || echo "8080: nothing listening"
lsof -nP -iTCP:11434 -sTCP:LISTEN || echo "11434: nothing listening"
```

**PC (WSL2):**
```bash
git rev-parse --abbrev-ref HEAD
.venv/bin/python --version
ss -ltn | grep -E ':(8080|11434|8443)\b' || echo "8080/11434/8443: nothing listening"
```

Record:
- the branch (must be `codex-fixes`; if not, `BLOCKED: wrong branch`);
- whether 8080 is listening (just a fact: if the owner's model server is up, it must still be up, with the same
  process id, when your iteration ends; run the same line again before Step 6 and compare);
- how 11434 is bound. `127.0.0.1:11434` or `[::1]:11434` is fine. `*:11434`, `0.0.0.0:11434` or `[::]:11434`
  is **not** fine: do not change it; mark the iteration `WAITING-OWNER: port 11434 is listening on all
  addresses; bind it to 127.0.0.1` and stop.

### B5. The live checks, in order

Each check has: the machine, what it needs first, the exact commands, the pass condition, and what a failure
usually means.

---

#### L1. Real-keychain test for SANDBOX-1   (MAC, opt-in)

Needs: `HERA_TEST_REAL_KEYCHAIN=1` already set by the owner (Part A step 6). If it is not set: `NOT-RUN (needs
HERA_TEST_REAL_KEYCHAIN=1)`.

```bash
.venv/bin/python -m pytest -q -p no:cacheprovider -rsx tests/test_open_sandbox.py -k keychain
```

Pass condition: the summary line is exactly `1 passed` (plus deselected).

What other results mean:
- `1 xfailed`: the bug is still there (sandboxed code can list the keychain). `FAIL-EXPECTED-OPEN-BUG`
  SANDBOX-1. Fix it with the SANDBOX-1 recipe, including its Mac-only steps 4 and 5.
- `1 failed` with `XPASS(strict)`: the fix is in but the `xfail` marker was left on the test. Remove the marker
  (that is the fix).
- `1 skipped`: not a pass. The reason is printed by `-rsx`: the variable is not set, or `security` found no
  readable keychain, or this is not macOS. `FAIL-ENV`.
- "Operation not permitted" or "sandbox_apply": Codex's own sandbox is on. `FAIL-ENV`, owner step "run with
  `--sandbox danger-full-access`".

Never run `security dump-keychain` yourself and never copy its output anywhere.

---

#### L2. macOS sandbox tests   (MAC)

```bash
.venv/bin/python -m pytest -q -p no:cacheprovider -rs tests/test_sandbox.py tests/test_open_sandbox.py tests/test_sessiona_6.py tests/test_sessiona_integrate.py tests/test_final_review_sandbox_oracle.py tests/test_toolpacks_need_sandbox.py tests/test_tool_draft_sandboxed.py
.venv/bin/python -c "from hera.sandbox import detect_mechanism; print(detect_mechanism())"
```

Pass condition, all of:
- the second command prints `sandbox-exec`;
- the first command's summary has `0 failed` (no `failed` word) and no `error`;
- the `-rs` skip list has **no** line containing `needs macOS sandbox-exec` or `no sandbox`. (Skips for
  `needs a case-insensitive filesystem`, `set HERA_TEST_REAL_KEYCHAIN=1` and Linux-only tests are fine.)

`xfailed` lines are open bugs and are fine here, except: if SANDBOX-1, SANDBOX-3 or SANDBOX-4 already has a
row under `## Fixed` in OPEN-BUGS.md, its test must be `passed`, not `xfailed`.

A failure usually means: a real profile problem (`FAIL-BUG`), or, right after the SANDBOX-1 fix, a system
service the new deny-by-default list is missing. In that case use step 4 of the SANDBOX-1 recipe and its allowed
list only. Never add a name that is not on that list.

---

#### L3. bwrap under WSL2 with user namespaces   (PC)

```bash
command -v bwrap && bwrap --version
cat /proc/sys/kernel/unprivileged_userns_clone 2>/dev/null; cat /proc/sys/kernel/apparmor_restrict_unprivileged_userns 2>/dev/null
bwrap --unshare-all --die-with-parent --ro-bind / / --proc /proc --dev /dev --tmpfs /tmp /bin/sh -c 'id -u; echo inside-ok'; echo "exit=$?"
.venv/bin/python -c "from hera.sandbox import detect_mechanism; print(detect_mechanism())"
.venv/bin/python -m pytest -q -p no:cacheprovider -rs tests/test_sandbox.py tests/test_open_sandbox.py tests/test_final_review_sandbox_oracle.py tests/test_worker_runtime.py tests/test_toolpacks_need_sandbox.py
```

Pass condition, all of:
- `bwrap` is found;
- the third command prints `inside-ok` and `exit=0`;
- `detect_mechanism()` prints `bwrap`;
- the pytest summary has no `failed`, and the `-rs` list has no line saying a test was skipped because no
  sandbox or no `bwrap` is available. (Skips for `needs macOS sandbox-exec` are fine on the PC.)
- Run the tests as your normal user, not root (`id -u` must not print `0`). As root, the SANDBOX-3 test
  misreports.

A failure usually means:
- `bwrap: not found`: `FAIL-ENV`, owner step `sudo apt install -y bubblewrap`.
- `bwrap: setting up uid map: Permission denied` or `No permissions to create new namespace`: Ubuntu 24.04+
  blocks unprivileged user namespaces. `FAIL-ENV`. Owner step, quoted from `docs/TROUBLESHOOTING.md` ("bwrap is
  blocked on Ubuntu 24.04"): `sudo sysctl -w kernel.apparmor_restrict_unprivileged_userns=0`. It is the owner's
  decision and lasts until the next restart. Do not run it yourself.
- `detect_mechanism()` prints `none` although the manual `bwrap` line works: `FAIL-BUG` in
  `src/hera/sandbox.py` detection.

---

#### L4. Two-machine mTLS: pairing, probe, and one job across the LAN   (BOTH)

Needs: L2 `PASS` on the Mac and L3 `PASS` on the PC. The two machines must reach each other: the same home
network, or Tailscale as in `docs/TWO-MACHINES.md` sections 1 to 8 (owner steps). **UNCONFIRMED end to end.**

`PC_ADDR` below is the PC's address as the Mac reaches it: its LAN address (for example `192.168.1.20`) or its
Tailscale name. Never `localhost` or `127.0.0.1`; HERA refuses those. The owner writes it under "Owner notes"
as `PC_ADDR=<address>` once.

This check has four parts. Do the part for your machine; if the next part belongs to the other machine or the
owner, mark `WAITING-OWNER` with that part's name and stop.

**L4a (PC): start the worker and turn pairing on.**

For a DACP training check, start `python -m hera.dacp.yieldmon --control-dir DIR` as the same user after the
train-enabled worker creates its configured `control_dir`. Use the same directory for both processes.
Verify the monitor is running before sending a train offer. The base DHCA pairing exercise below uses a jobs
worker without DACP training enabled.

```bash
# scratch home first (section B3), then:
PC_ADDR="<the PC_ADDR value from Owner notes in the ledger>"
cat > "$HERA_HOME/worker.json" <<EOF
{"worker_id": "pc-1", "host": "0.0.0.0", "port": 8443,
 "cert_file": "$HERA_HOME/certs/worker.crt", "key_file": "$HERA_HOME/certs/worker.key",
 "coordinator_cert": "$HERA_HOME/paired-coordinator.crt", "coordinator_pin": "",
 "pairing_file": "$HERA_HOME/worker-pairing.json",
 "store_root": "$HERA_HOME/worker-store", "workspace_root": "$HERA_HOME/worker-work"}
EOF
( umask 077; hera worker pair --address "$PC_ADDR" > "$HERA_HOME/pair-line.txt" 2> "$HERA_HOME/pair-help.txt" ); echo "exit=$?"
nohup python3 -m hera.worker.server --config "$HERA_HOME/worker.json" > "$HERA_HOME/worker.log" 2>&1 &
echo $! > "$HERA_HOME/worker.pid"; sleep 3; tail -5 "$HERA_HOME/worker.log"
ss -ltn | grep ':8443'
```

You should see: `exit=0`; the log shows `listening 0.0.0.0:8443` and `hera-worker: pairing mode on for ... s`;
`ss` shows port 8443 listening.

The pairing line is in `"$HERA_HOME/pair-line.txt"` (it starts `hera-pair:1 address=...`); the command's help
text, which repeats the line, is in `pair-help.txt`. **Do not print either file, do not put the line in the
ledger, do not commit it.** Both files are outside the repository. Mark `WAITING-OWNER: L4b - on the PC run
'cat ~/hera-live/pair-line.txt', copy the line starting hera-pair:1, and within 10 minutes run on the Mac:
hera pair pc-1 '<that line>' with HERA_HOME=$HOME/hera-live set`. Then stop.

Port 8443 is the only port this loop opens. If Windows blocks it, the owner step (PowerShell as administrator,
from Microsoft's WSL networking page; the id in braces is WSL's fixed id) is the narrow per-port rule, **not**
the "allow everything inbound" setting, because that one would also expose any other WSL port such as 11434:

```powershell
New-NetFirewallHyperVRule -Name "HERA-worker-8443" -DisplayName "HERA worker 8443" -Direction Inbound -VMCreatorId '{40E0AC32-46A5-438A-A0B2-2B479E8F2E90}' -Protocol TCP -LocalPorts 8443
```

**L4b (owner, on the Mac): pair.** The owner runs, in a Mac terminal in the repo:

```bash
export HERA_HOME="$HOME/hera-live"; export PATH="$PWD/.venv/bin:$PATH"; [ -d "$HERA_HOME" ] || hera init
hera pair pc-1 'PASTE-THE-LINE-HERE'
```

You should see: `paired with worker pc-1 (certificate ...)`. On the PC, `tail -3 ~/hera-live/worker.log` shows
`hera-worker: paired with a coordinator`. The owner writes `L4b done` (or the error text, without the line)
under "Owner notes".

If it fails, the messages and their meaning are listed in `docs/TWO-MACHINES.md` section 9 ("If it fails").
`does NOT match the fingerprint` and `the code was wrong` are HERA doing its job: `FAIL-ENV`, start L4a again
for a fresh code (stop the old worker first: `kill "$(cat "$HERA_HOME/worker.pid")"`, only that process id).

**L4c (MAC): probe, and prove the connection is pinned both ways.**

```bash
hera worker list
hera worker probe pc-1 --json; echo "exit=$?"
curl -sk --max-time 10 -o /dev/null -w 'no-client-cert http=%{http_code}\n' "https://$PC_ADDR:8443/v1/dhca"; echo "curl-exit=$?"
```

Pass condition, all of:
- `hera worker list` shows `pc-1`;
- the probe prints JSON and `exit=0`, with `"worker_id": "pc-1"`, `"sandbox_mechanism": "bwrap"` and
  `"sandbox_ok": true`;
- the `curl` line (a client with **no** certificate) does **not** get an answer: it prints `http=000` and a
  non-zero `curl-exit`. If it prints `http=200` or any JSON, the worker served a stranger: `FAIL-BUG`, high
  severity, stop and write `BLOCKED`.

A probe failure usually means: the worker is not running or the address is wrong (`FAIL-ENV`);
`"sandbox_ok": false` means L3 is not really passing on the PC.

**L4d (MAC): one real job across the LAN.** The pilot example has no check a worker can run (workers only run
*visible contract* checks), so this builds a scratch copy of it with one such check added. Everything is
invented example content, class `public`.

Set-up, once (it skips itself when it has already been done):

```bash
W="$HERA_HOME/l4"
if [ ! -f "$W/ids.txt" ]; then
mkdir -p "$W/spec"
python3 "$REPO_DIR/examples/pilot/make_toy_repo.py" "$W/toy-repo"
printf '[[repo]]\nid = "toy-textkit"\npath = "%s"\nclass = "public"\n' "$W/toy-repo" > "$HERA_HOME/policy/policy.toml"
cp -R "$REPO_DIR/examples/pilot/." "$W/spec/"
cat > "$W/spec/slugify_live.contract.toml" <<'EOF'
[[check]]
node = "live_r1_basic"
argv = ["{python}", "-c", 'import sys, textkit; print(textkit.slugify(sys.argv[1]))', "Hello, World!"]
timeout_s = 60
[check.expect]
exit_code = 0
stdout_equals = "hello-world\n"
EOF
cat >> "$W/spec/SPEC.toml" <<'EOF'

[[check]]
id = "vis-live-r1"
requirements = ["R-1"]
visibility = "visible"
file = "slugify_live.contract.toml"
node = "live_r1_basic"
runner = "contract"
EOF
SUMMARY=$(hera summary import "$W/spec/SUMMARY.toml" | sed -n 's/^summary hash: //p')
hera summary approve "$SUMMARY" --by human:live --may-leave-machine yes
CS=$(hera checks freeze --task toy-slugify --repo "$W/toy-repo" --spec "$W/spec/SPEC.toml" --summary "$SUMMARY" | sed -n 's/^check-set hash: //p')
BARE="$HERA_HOME/work/toy-slugify/repo.git"
git clone -q "$W/toy-repo" "$W/cand"
cp "$W/spec/candidates/correct/textkit.py" "$W/cand/"
git -C "$W/cand" -c user.name=E -c user.email=e@example.invalid -c commit.gpgsign=false commit --no-verify -qam "candidate correct"
git --git-dir="$BARE" fetch -q "$W/cand" "main:refs/heads/cand-correct"
C=$(git --git-dir="$BARE" rev-parse cand-correct)
[ -n "$CS" ] && [ -n "$C" ] && printf 'CS=%s\nC=%s\n' "$CS" "$C" > "$W/ids.txt"
fi
cat "$W/ids.txt"
```

You should see two lines, `CS=` and `C=`, each followed by a long hex string. If `ids.txt` is missing, the
set-up stopped part way: read the error above it. Do not delete `~/hera-live/l4` and start over on your own
(the scratch database already knows the task); record the error as `FAIL-ENV` or `FAIL-BUG` and stop.

The job:

```bash
W="$HERA_HOME/l4"; . "$W/ids.txt"
S=$SECONDS; hera verify --task toy-slugify --checkset "$CS" --commit "$C" --worker pc-1; echo "exit=$? seconds=$((SECONDS-S))"
hera jobs list
```

The set-up block and the local half of the job (the same `hera verify` without `--worker pc-1`) were run on
Linux while writing this document and printed `verdict: PASS`. The worker half has never been run.

Pass condition, all of:
- the output has the heading `worker pc-1: visible checks (advice only; they never count toward the verdict)`
  followed by the line `vis-live-r1: PASS (pc-1)`;
- the output has `verdict: PASS` and `exit=0`;
- `hera jobs list` shows a line with `pc-1` and `ACCEPTED`.

What other results mean:
- `vis-live-r1: not run (...) not run on a worker: blocked (...)` with a privacy reason (a scanner finding, a
  label): HERA refused to send. Record the exact reason. Do **not** loosen anything; it is `FAIL-BUG` only if
  the reason is wrong for invented public content, and then it goes under "Questions".
- `at_max_concurrent` in the reason: an old lease is stuck. `FAIL-EXPECTED-OPEN-BUG` DHCA-3.
- `the worker part stopped: ...`: a crash in dispatch. `FAIL-BUG`; the exception name is the lead.
- The command sits for minutes and then says `expired`: likely DHCA-1 (an `unknown_job` reply being ignored).
  `FAIL-EXPECTED-OPEN-BUG` DHCA-1.
- `verdict: PASS` but no worker line at all, or `no visible contract checks to run on a worker`: the spec edit
  did not apply. Re-read the block; `FAIL-ENV`.

Write the `seconds=` value in the ledger; L5 needs it as `T1`.

---

#### L5. 1 MiB blob transfer throughput   (MAC, with the PC worker running)

Needs: L4 `PASS`. Blobs travel in 1 MiB slices; this sends 32 MiB of new, invented text to the worker inside
the job's input tree and times it. **UNCONFIRMED:** the timing includes HERA's privacy scan of the file before
it is sent, which is part of the real cost.

```bash
W="$HERA_HOME/l4"; . "$W/ids.txt"; BARE="$HERA_HOME/work/toy-slugify/repo.git"
yes "hera live throughput line $(date +%s)" | head -c 33554432 > "$W/cand/pad.txt"
git -C "$W/cand" add pad.txt
git -C "$W/cand" -c user.name=E -c user.email=e@example.invalid -c commit.gpgsign=false commit --no-verify -qm "candidate with 32 MiB pad"
git --git-dir="$BARE" fetch -q "$W/cand" "+main:refs/heads/cand-pad"
C2=$(git --git-dir="$BARE" rev-parse cand-pad)
S=$SECONDS; hera verify --task toy-slugify --checkset "$CS" --commit "$C2" --worker pc-1; echo "exit=$? seconds=$((SECONDS-S))"
hera jobs list
```

Work out: `T2` = this run's `seconds`, `T1` = L4d's `seconds`, throughput = `32 / (T2 - T1)` MiB per second.
The `date` in the file makes the content new each time, so nothing is skipped as "already there".

Pass condition, all of:
- `vis-live-r1: PASS (pc-1)` and a `pc-1 ... ACCEPTED` line in `hera jobs list` for this run (the transfer
  finished and every slice hashed correctly);
- `T2 - T1` is above 0 and the throughput is at least **2 MiB/s**. This floor is provisional: a wired or good
  Wi-Fi LAN should be far above it. Write the measured number in the ledger either way.

What other results mean:
- A hash or "does not match" error: `FAIL-BUG` in `src/hera/dhca/transfer.py`, high severity.
- Below 2 MiB/s over a LAN: record as `FAIL-BUG (slow)` with the number and where the time went
  (`hera verify` with and without `--worker`, both timed); do not tune anything in this loop.
- Over Tailscale across the internet the floor does not apply: record the number, mark `PASS (WAN)`.
- A scanner block on `pad.txt`: record the finding name. It is invented text; a block is a scanner false
  positive to write under "Questions", not something to switch off.

---

#### L6. Metal inside `sandbox-exec`, without and with the two rules   (MAC, GPU opt-in)

Needs: `HERA_LIVE_GPU=1` set by the owner; a Python that has MLX. This check uses hand-written profiles in
`/tmp/hera-live-metal`. **It does not change HERA's sandbox and must not.** Its only purpose is to learn, on
this M1 Pro, what a later opt-in GPU profile needs. The two rules are community-tested on an M4 only.

```bash
PY="$(command -v python3)"; "$PY" -c "import mlx.core" 2>/dev/null || PY="$REPO_DIR/.venv/bin/python"
"$PY" -c "import mlx.core; print('mlx ok')" || echo "NO-MLX"
D=/tmp/hera-live-metal; mkdir -p "$D"
cat > "$D/matmul.py" <<'EOF'
import mlx.core as mx
mx.set_default_device(mx.gpu)
a = mx.random.normal((256, 256))
b = a @ a
mx.eval(b)
print("METAL-OK", mx.default_device(), b.shape)
EOF
cat > "$D/base.sb" <<'EOF'
(version 1)
(allow default)
(deny network*)
(deny mach-lookup)
(allow mach-lookup (global-name "com.apple.logd") (global-name "com.apple.system.logger") (global-name "com.apple.system.opendirectoryd.libinfo"))
(deny iokit-open)
EOF
cat "$D/base.sb" > "$D/gpu.sb"
cat >> "$D/gpu.sb" <<'EOF'
(allow iokit-open (iokit-user-client-class "AGXDeviceUserClient"))
(allow mach-lookup (global-name "com.apple.MTLCompilerService"))
EOF
echo "== control (no sandbox)";        "$PY" "$D/matmul.py"; echo "exit=$?"
echo "== A: without the two rules";    /usr/bin/sandbox-exec -f "$D/base.sb" "$PY" "$D/matmul.py"; echo "exit=$?"
echo "== B: with the two rules";       /usr/bin/sandbox-exec -f "$D/gpu.sb"  "$PY" "$D/matmul.py"; echo "exit=$?"
/usr/bin/log show --last 2m --style compact --predicate 'eventMessage CONTAINS "deny" AND (eventMessage CONTAINS "mach-lookup" OR eventMessage CONTAINS "iokit-open")' | tail -20
```

If the second line prints `NO-MLX`: `FAIL-ENV`, owner step "install MLX in the repo venv:
`.venv/bin/pip install mlx`" (a package install; the owner decides).

Pass condition, all of:
- control prints `METAL-OK` and `exit=0` (Metal works on this Mac at all);
- **A** does **not** print `METAL-OK` (a non-zero exit, an abort or an error is the expected result: without
  the rules, sandboxed code gets no GPU);
- **B** prints `METAL-OK` and `exit=0`.

What other results mean (each is a finding to record, not something to fix in HERA):
- **A prints `METAL-OK`:** the base profile does not keep the GPU away. Record it under "Questions" as
  "Metal reachable without the GPU rules on M1 Pro"; it matters for the SANDBOX-1 fix.
- **B fails:** the two rules are not enough on an M1 Pro. The `log show` lines name what was denied (a
  `mach-lookup` service name or an `iokit-open` user-client class). Write those names in the ledger under
  "Metal rules needed on M1 Pro". Do not add them to `src/hera/sandbox.py`; that is the later GPU ticket's job.
- Either way, the tiny matmul must not disturb the model server on 8080: run the preflight line for 8080 again
  and confirm the same process id.

---

#### L7. CUDA inside `bwrap` on WSL2   (PC, GPU opt-in)

Needs: `HERA_LIVE_GPU=1` set by the owner; L3 `PASS`; the NVIDIA Windows driver with WSL support (the owner's
setup). This check runs `bwrap` by hand. **It does not change HERA's sandbox and must not.**

On WSL2 the GPU is the device `/dev/dxg`, and the driver's user-space files are under `/usr/lib/wsl`. The
order of the arguments matters: `--dev-bind-try /dev/dxg /dev/dxg` must come **after** `--dev /dev`, and
`--ro-bind /usr/lib/wsl /usr/lib/wsl` after `--ro-bind /usr /usr`.

```bash
ls -l /dev/dxg; ls /usr/lib/wsl/lib | head -5
echo "== control (no sandbox)"; /usr/lib/wsl/lib/nvidia-smi --query-gpu=name,memory.total --format=csv,noheader; echo "exit=$?"
COMMON="--unshare-all --die-with-parent --new-session --ro-bind /usr /usr --ro-bind /bin /bin --ro-bind /lib /lib --ro-bind /lib64 /lib64 --ro-bind /etc/ld.so.cache /etc/ld.so.cache --ro-bind-try /etc/ld.so.conf.d /etc/ld.so.conf.d --proc /proc --tmpfs /tmp"
echo "== A: without the GPU binds"
bwrap $COMMON --dev /dev -- /usr/lib/wsl/lib/nvidia-smi --query-gpu=name,memory.total --format=csv,noheader; echo "exit=$?"
echo "== B: with the GPU binds"
bwrap $COMMON --dev /dev --dev-bind-try /dev/dxg /dev/dxg --ro-bind /usr/lib/wsl /usr/lib/wsl -- /usr/lib/wsl/lib/nvidia-smi --query-gpu=name,memory.total --format=csv,noheader; echo "exit=$?"
```

Pass condition, all of:
- control prints the GPU's name and memory, `exit=0`;
- **A** does not print a GPU name (non-zero exit: no device inside the sandbox);
- **B** prints the same GPU name as the control, `exit=0`.

What other results mean (findings to record, not to fix in HERA here):
- control fails: the driver is not set up for WSL2. `FAIL-ENV`, owner step "update the NVIDIA Windows driver;
  in PowerShell run `wsl --update`". Do not install anything yourself.
- **A prints a GPU name:** `--ro-bind /usr /usr` already carries `/usr/lib/wsl` and something else exposes the
  device. Record exactly which arguments were enough (try once more with `--dev /dev` only, as above, and say
  so).
- **B fails:** write the error text under "CUDA binds needed on WSL2". Common extra need (**UNCONFIRMED**):
  `--ro-bind /sys /sys` for the adapter list. Try that one variation, once, by hand, and record the result.
- If `python3 -c "import torch"` works on the PC, also record (outside and inside profile B, with the venv or
  site-packages path added as `--ro-bind`) what `torch.cuda.is_available()` prints. Optional; do not install
  torch.

---

#### L8. A WSL2 job across host sleep   (BOTH; the owner puts the PC to sleep)

Needs: L4 `PASS`, worker running on the PC. Two parts. Codex never puts a machine to sleep; the owner does.

**L8a: sleep while idle.**
1. (Codex, MAC) `hera worker probe pc-1 --json; echo "exit=$?"` must be `exit=0` first.
2. Mark `WAITING-OWNER: L8a - put the PC to sleep (Start > Power > Sleep), wait 3 minutes, wake it, log in,
   open the Ubuntu window, then write 'L8a slept and woke at <time>' under Owner notes`. Stop.
3. Next iteration (PC): `kill -0 "$(cat "$HERA_HOME/worker.pid")" && echo worker-alive; tail -5 "$HERA_HOME/worker.log"; ss -ltn | grep ':8443'`.
4. Next iteration (MAC):
   ```bash
   for i in 1 2 3; do hera worker probe pc-1 --json >/dev/null && echo "probe ok on try $i" && break; sleep 20; done
   . "$HERA_HOME/l4/ids.txt"; hera verify --task toy-slugify --checkset "$CS" --commit "$C" --worker pc-1 | grep -E "vis-live-r1|verdict"
   ```

Pass condition for L8a: `worker-alive` and port 8443 listening on the PC after the wake; `probe ok` within the
three tries; `vis-live-r1: PASS (pc-1)` and `verdict: PASS`.

**L8b: sleep in the middle of a job.** This needs a job that runs long enough. A contract check may run at
most 120 seconds, so the scratch spec gets a second task whose visible check sleeps 100 seconds.

(Codex, MAC) set up once:
```bash
W="$HERA_HOME/l8"
if [ ! -f "$W/ids.txt" ]; then
mkdir -p "$W/spec"; cp -R "$HERA_HOME/l4/spec/." "$W/spec/"
sed -i.bak 's/^task = "toy-slugify"/task = "toy-sleep"/' "$W/spec/SUMMARY.toml"
cat > "$W/spec/sleep_live.contract.toml" <<'EOF'
[[check]]
node = "live_sleep_100"
argv = ["{python}", "-c", "import time; time.sleep(100); print('slept')"]
timeout_s = 120
[check.expect]
exit_code = 0
stdout_equals = "slept\n"
EOF
cat >> "$W/spec/SPEC.toml" <<'EOF'

[[check]]
id = "vis-live-sleep"
requirements = ["R-4"]
visibility = "visible"
file = "sleep_live.contract.toml"
node = "live_sleep_100"
runner = "contract"
kind = "regression"
EOF
SUM8=$(hera summary import "$W/spec/SUMMARY.toml" | sed -n 's/^summary hash: //p')
hera summary approve "$SUM8" --by human:live --may-leave-machine yes
CS8=$(hera checks freeze --task toy-sleep --repo "$HERA_HOME/l4/toy-repo" --spec "$W/spec/SPEC.toml" --summary "$SUM8" | sed -n 's/^check-set hash: //p')
git --git-dir="$HERA_HOME/work/toy-sleep/repo.git" fetch -q "$HERA_HOME/l4/cand" "main:refs/heads/cand-live"
. "$HERA_HOME/l4/ids.txt"
[ -n "$CS8" ] && printf 'CS8=%s\nC8=%s\n' "$CS8" "$C" > "$W/ids.txt"
fi
cat "$W/ids.txt"
```

`hera checks freeze` runs each check a few times on the base commit, so this set-up takes about 5 minutes
because of the 100-second check. `C8` is the same "correct" candidate commit as in L4d (without L5's 32 MiB
file). This block was run on Linux with a 3-second sleep in place of 100 and worked; the real one has not been
run. If freeze refuses, record the exact message, mark L8b `FAIL-ENV (spec)` with the message under
"Questions", and stop; L8a still counts.

Then mark `WAITING-OWNER: L8b - on the Mac run the two lines below in a terminal in the repo; when the second
terminal shows RUNNING for pc-1, put the PC to sleep for 5 minutes, wake it, and write under Owner notes what
the first terminal printed at the end (last 10 lines) and how long it took`:

```bash
export HERA_HOME="$HOME/hera-live"; export PATH="$PWD/.venv/bin:$PATH"; . "$HERA_HOME/l8/ids.txt"
S=$SECONDS; hera verify --task toy-sleep --checkset "$CS8" --commit "$C8" --worker pc-1; echo "exit=$? seconds=$((SECONDS-S))"
```
With no sleep in the way this takes about 4 minutes: 100 seconds on the worker, then the Mac's own
verification runs the same check again.

Second terminal, to watch: `export HERA_HOME="$HOME/hera-live"; while sleep 5; do .venv/bin/hera jobs list | head -3; done`

Next iteration (MAC), after the owner's note:
```bash
hera jobs list | head -5
hera worker probe pc-1 --json >/dev/null; echo "probe-exit=$?"
. "$HERA_HOME/l4/ids.txt"; hera verify --task toy-slugify --checkset "$CS" --commit "$C" --worker pc-1 | grep -E "vis-live-r1|verdict"
```

Pass condition for L8b, all of:
- the owner's `hera verify` ended **by itself**, with no Python traceback, within 35 minutes
  (`seconds` under 2100), and printed a `verdict:` line (the verdict is computed on the Mac and does not depend
  on the worker);
- `hera jobs list` shows the sleep job in a finished state (`ACCEPTED`, `EXPIRED` or `FAILED`), not `OFFERED`,
  `RUNNING` or `COLLECTING`;
- after the wake, `probe-exit=0`;
- a fresh job is accepted: `vis-live-r1: PASS (pc-1)`. The worker is not stuck.

It is fine for the slept job itself to be lost (`vis-live-sleep: not run ... expired`): a worker that slept
through its lease must not have its late result accepted. What is not fine:

| What you see | Meaning |
|---|---|
| The fresh job says `at_max_concurrent` | `FAIL-EXPECTED-OPEN-BUG` DHCA-3 (an orphaned lease blocks the worker). |
| `hera verify` took the full lease time (about 30 minutes) although the worker answered again right after the wake | `FAIL-EXPECTED-OPEN-BUG` DHCA-1 (the worker's `unknown_job` or `fenced` answer was ignored). |
| `hera verify` never ended, or a traceback | `FAIL-BUG` in `src/hera/dhca/dispatch.py`; keep the last 30 lines. |
| The slept job's result was **accepted** after the lease had expired | `FAIL-BUG`, high severity (fencing). Write `BLOCKED` and stop. |
| The worker process is gone after the wake | Record `worker.log`'s last 20 lines. `FAIL-BUG` if it crashed; `FAIL-ENV` if WSL itself was shut down (WSL stops idle distributions; the owner may need to keep the Ubuntu window open). |

---

### B6. Cleaning up

Only when every check for both machines is `PASS` or `NOT-RUN`, and only after writing `ALL-PASS`:

- PC: `kill "$(cat "$HOME/hera-live/worker.pid")"` (that one process id only).
- Do **not** delete `~/hera-live` or `/tmp/hera-live-metal` yourself. Write `WAITING-OWNER: you may delete
  ~/hera-live on both machines and /tmp/hera-live-metal on the Mac` and let the owner do it.
- The Windows firewall rule `HERA-worker-8443` stays until the owner removes it
  (`Remove-NetFirewallHyperVRule -Name "HERA-worker-8443"` in PowerShell as administrator).

---

## Part C. Ledger template

Create `docs/dev-notes/LIVE-DEVICE-LEDGER.md` with exactly this content if it does not exist. Keep the section
names. The last line of the file is always one of `NEXT: ...`, `ALL-PASS ...`, `WAITING-OWNER: ...`,
`BLOCKED: ...`.

````markdown
# Live-device ledger

Written by Codex, one entry per iteration of docs/dev-notes/CODEX-LIVE-DEVICE-LOOP.md.
No secrets, no pairing line, no keychain item names, no user name in paths (write ~).

## Status

| Check | What | MAC | PC | Last run (date, commit) | Note |
|---|---|---|---|---|---|
| L1 | real-keychain SANDBOX-1 test | NOT-RUN | n/a | | |
| L2 | macOS sandbox tests | NOT-RUN | n/a | | |
| L3 | bwrap under WSL2, user namespaces | n/a | NOT-RUN | | |
| L4a | worker started, pairing on | n/a | NOT-RUN | | |
| L4b | paired (owner) | NOT-RUN | n/a | | |
| L4c | probe, pinned both ways | NOT-RUN | n/a | | |
| L4d | one job across the LAN | NOT-RUN | n/a | | T1 = ? s |
| L5 | 1 MiB blob transfer throughput | NOT-RUN | n/a | | ? MiB/s |
| L6 | Metal in sandbox-exec, without/with the two rules | NOT-RUN | n/a | | needs HERA_LIVE_GPU=1 |
| L7 | CUDA in bwrap on WSL2 | n/a | NOT-RUN | | needs HERA_LIVE_GPU=1 |
| L8a | job after host sleep (idle) | NOT-RUN | NOT-RUN | | |
| L8b | job across host sleep (mid-job) | NOT-RUN | n/a | | |

Allowed values: PASS, FAIL-ENV, FAIL-BUG, FAIL-EXPECTED-OPEN-BUG <ID>, WAITING-OWNER, NOT-RUN (<why>), n/a.

## Preflight (replace each iteration)

### MAC
- date:
- branch:
- python:
- port 8080: (listening? process id)
- port 11434: (how it is bound)

### PC
- date:
- branch:
- python:
- ports 8080 / 11434 / 8443:

## Owner notes (the owner writes here; newest first)

- PC_ADDR=

## Findings for later tickets (facts measured on the real machines)

### Metal rules needed on M1 Pro
- (from L6)

### CUDA binds needed on WSL2
- (from L7)

### Measured numbers
- L4d job time T1:
- L5 throughput:
- L8b time to end after a mid-job sleep:

## Questions (things Codex must not decide)

- 

## Log (newest first)

### <date> <MAC|PC> <check id>: <PASS|FAIL-ENV|FAIL-BUG|...>
- commit before: <short hash>
- command: <the one command that decided the result>
- expected: <the pass condition, in a few words>
- got: <one line>
- classification and why: <one or two lines>
- change made: <none | files changed and the test that proves it>
- tests run: <files and the summary line>
- evidence (at most 30 lines, no secrets):
  ```
  ...
  ```
- next: <what the next iteration should pick, or the owner step>

NEXT: L1
````
