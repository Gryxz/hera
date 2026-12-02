# Codex fix recipes: one per open bug

For Codex CLI in the Phase A loop ([CODEX-LOOP.md](CODEX-LOOP.md)). Each recipe is written so that you can fix
the bug without making a design choice. Read only the recipe for the bug you picked, plus section 0.

- The order of this file is the order to fix in. It replaces the order in CODEX-LOOP.md step 1.
- Written Dec 1 2026 against snapshot `60e82f1` (branch `codex-fixes`). Line numbers are from that snapshot;
  if a line has moved, find the function by name.
- 67 open-bug test functions, 64 bugs, 64 recipes.

## 0. Read this first (applies to every recipe)

**Commands.** Run from the repo root with the repo's own venv:

```
.venv/bin/python -m pytest -q -p no:cacheprovider <files>
```

**One bug per commit.** In the same commit: the code change, the `@pytest.mark.xfail(...)` line removed from the
bug's test, any new test the recipe asks for, and the bug's row moved to `## Fixed` in
[OPEN-BUGS.md](OPEN-BUGS.md).

**How each recipe was checked.** Every recipe has a `Checked:` line:

| Word | Meaning |
|---|---|
| `scratch` | The change was applied in a throwaway copy on Linux, Python 3.13. The bug's test flipped from xfail to pass and the listed test files stayed green. Copy the recipe as written. |
| `by reading` | The fix follows from the code, but the test cannot run on Linux (macOS only) or cannot tell the difference there. Run it on the Mac before you commit. |
| `unverified` | Part of the recipe is a best guess. Do the diagnostic step first. |

**Rules that outrank any recipe** (from `/AGENTS.md`): never weaken a safety, privacy, tamper, sandbox or budget
check; standard library only; never edit `tests/test_network_isolation.py` or an import allow-list test; tests
never touch the real `~/.hera`; one item per commit. If a recipe seems to need one of these broken, stop and
write the question under "Questions" in `CODEX-PROGRESS.md`.

**Traps found while writing these recipes:**

1. **Two owner-decision tests are not found by the usual grep.** `DATASET-1` and `PROMO-1` have xfail reasons
   without the words "OPEN BUG", so `grep -rn "OPEN BUG" tests/` lists 62 bugs, not 64. Find those two with
   `grep -rn "needs a design decision" tests/`.
2. **Do not run the tests as root.** As root, `SANDBOX-3`'s test passes before any fix (root ignores
   permissions), so strict xfail reports a failure that is not a bug.
3. **Use the venv, not `-o pythonpath=src` alone.** About 15 tests start a child Python that imports `hera`
   (worker launcher, import-isolation checks). Without `pip install -e .` in the venv they fail with
   `ModuleNotFoundError: No module named 'hera'`. That is an environment failure, not a bug.
4. **`ORACLE-1`'s test is broken in its setup** and never reaches the bug. Its recipe repairs the test first.
5. **`ORCH-1`'s test contradicts its own fix.** Its recipe gives the replacement test.
6. **`RecursionError` and `OverflowError` are not `ValueError`.** Many recipes only add them to an `except`.
   Use exactly the exception tuples given.
7. Two baseline failures unrelated to any bug show up on a machine with no sandbox or with setup differences:
   `tests/test_doctor.py::test_a_healthy_machine_is_all_ok` and
   `::test_healthy_output_says_ready_and_json_has_counts_and_verdict`. If they fail before your change too,
   record that in the progress file and go on.

**Owner decisions.** Only two recipes are blocked on the owner: `DATASET-1` and `PROMO-1` (at the end of this
file). A few others say "default chosen": implement the default, and add one line under "Questions" in
`CODEX-PROGRESS.md` so the owner can change it later. Those are `ARTIFACTS-3`, `DHCA-2`, `DHCA-3`, `GATEWAY-4`,
`LABELS-1`, `LABELS-2` and `ORACLE-5`.

---

# Part 1: high severity

## SANDBOX-1 — sandboxed code can list the login keychain through securityd   (high)

Test: tests/test_open_sandbox.py::test_sandboxed_code_cannot_enumerate_login_keychain (strict xfail; remove the
xfail marker in the same commit). macOS only, and it only runs with `HERA_TEST_REAL_KEYCHAIN=1`.

Checked: **unverified**. The shape of the fix is certain. The exact list of allowed service names is a starting
list that has to be confirmed on the Mac (steps 4 and 5).

Root cause: `src/hera/sandbox.py:181` `_sbpl_profile` starts with `(allow default)` and only denies four IPC
things (shm, mach-register, user-preference-write, the pasteboard lookup). `mach-lookup` to every other service
stays open, so the child can ask `securityd` to read the keychain for it. The file-read deny on
`~/Library/Keychains` does not help, because `securityd` does the reading.

Fix:
1. In `src/hera/sandbox.py`, add two module constants above `_sbpl_profile`:
   ```python
   # mach services a sandboxed child may look up. Everything else is denied (SANDBOX-1).
   # Never add a name from _MACH_NEVER.
   _MACH_ALLOW: tuple[str, ...] = (
       "com.apple.logd",
       "com.apple.system.logger",
       "com.apple.system.opendirectoryd.libinfo",
   )
   _MACH_NEVER: tuple[str, ...] = (
       "com.apple.SecurityServer", "com.apple.securityd", "com.apple.secd", "com.apple.security.agent",
       "com.apple.security.authhost", "com.apple.trustd", "com.apple.trustd.agent", "com.apple.ocspd",
       "com.apple.pasteboard.1", "com.apple.tccd", "com.apple.tccd.system", "com.apple.cfprefsd.daemon",
       "com.apple.cfprefsd.agent",
   )
   ```
2. Add this helper next to them:
   ```python
   def _mach_rules(extra: Sequence[str] = ()) -> list[str]:
       """Deny every mach-lookup, then allow the short list. Order matters: the last matching rule wins."""
       names = [*_MACH_ALLOW, *extra]
       bad = [n for n in names if n in _MACH_NEVER or any(ord(c) < 33 or c in '"\\' for c in n)]
       if bad:
           raise ValueError(f"mach service not allowed in a sandbox profile: {bad[0]}")
       return ["(deny mach-lookup)",
               "(allow mach-lookup " + " ".join(f'(global-name "{n}")' for n in names) + ")"]
   ```
3. In `_sbpl_profile`, add a keyword-only parameter `mach_extra: Sequence[str] = ()`. In the `lines` list,
   replace the single line `'(deny mach-lookup (global-name "com.apple.pasteboard.1"))',` with
   `*_mach_rules(mach_extra),`. Keep `(allow default)`, `(deny network*)`, `(deny ipc-posix-shm*)`,
   `(deny mach-register)` and `(deny user-preference-write)` exactly where they are. Update the comment above
   them to say mach-lookup is now denied by default. Do **not** pass `mach_extra` from `run()`; nothing uses it
   yet.
4. On the Mac, run the Run commands below. If a sandbox test that passed before now fails, find the denied
   service:
   ```
   /usr/bin/log show --last 3m --style compact --predicate 'eventMessage CONTAINS "deny" AND eventMessage CONTAINS "mach-lookup"'
   ```
   You may add a denied name to `_MACH_ALLOW` only if it is on this list:
   `com.apple.system.notification_center`, `com.apple.bsd.dirhelper`, `com.apple.diagnosticd`,
   `com.apple.CoreServices.coreservicesd`, `com.apple.coreservices.launchservicesd`, `com.apple.lsd.mapdb`,
   `com.apple.FSEvents`, `com.apple.SystemConfiguration.configd`, `com.apple.distributed_notifications@Uv3`.
   Add only the names the log shows, one at a time, and write each one with the test that needed it in
   `CODEX-PROGRESS.md`. Any other name: do not add it; write it under "Questions" and stop.
5. Add a test that runs on every platform, in `tests/test_sandbox.py`:
   ```python
   def test_profile_denies_mach_lookup_by_default():
       prof = sandbox._sbpl_profile(cwd="/c", tmp="/t", read_only=[], writable=[], deny_read=[])
       lines = prof.splitlines()
       deny, allow = lines.index("(deny mach-lookup)"), next(
           i for i, l in enumerate(lines) if l.startswith("(allow mach-lookup"))
       assert lines.index("(allow default)") < deny < allow
       assert not any(n in prof for n in sandbox._MACH_NEVER)
       with pytest.raises(ValueError):
           sandbox._sbpl_profile(cwd="/c", tmp="/t", read_only=[], writable=[], deny_read=[],
                                 mach_extra=["com.apple.SecurityServer"])
   ```
6. Update `docs/SANDBOX.md`: in the sandbox-exec column say "mach-lookup: denied except a short list
   (`_MACH_ALLOW`)".

**Note for later (DACP needs Metal; do not do it now).** A later, opt-in GPU profile will need two extra rules.
They are community-tested on an M4 only, never on the owner's M1 Pro:
```
(allow iokit-open (iokit-user-client-class "AGXDeviceUserClient"))
(allow mach-lookup (global-name "com.apple.MTLCompilerService"))
```
This fix must not close that door and must not open it:
- `mach_extra` is the hook. A later GPU profile passes `("com.apple.MTLCompilerService",)` through it, behind an
  explicit opt-in. `com.apple.MTLCompilerService` must **not** be in `_MACH_ALLOW` and must **not** be in
  `_MACH_NEVER`.
- Do not add any `iokit-open` rule in this fix, neither allow nor deny. `(allow default)` leaves iokit as it is
  today; the GPU ticket decides it.
- The sandbox must still give candidate code no GPU after this fix: with mach-lookup denied, the Metal compiler
  service is unreachable.

Also check: `tests/test_sandbox.py::test_sbpl_profile_shape`, `tests/test_sessiona_integrate.py` (around line
208) and `tests/test_sessiona_6.py` build profiles and assert on their lines; they must still pass unchanged.
`_bwrap_command` (Linux) is not affected: `--unshare-all` already cuts IPC.

Run (on the Mac, outside Codex's own sandbox; see CODEX-LOOP.md):
```
.venv/bin/python -m pytest -q -p no:cacheprovider -rs tests/test_sandbox.py tests/test_open_sandbox.py tests/test_sessiona_6.py tests/test_sessiona_integrate.py tests/test_final_review_sandbox_oracle.py
HERA_TEST_REAL_KEYCHAIN=1 .venv/bin/python -m pytest -q -p no:cacheprovider -rsx tests/test_open_sandbox.py -k keychain
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_verify_e2e.py tests/test_node_verify_e2e.py tests/test_agent_tools.py tests/test_worker_runtime.py
```
The second command must print `1 passed`. `1 skipped` is not a pass (no readable keychain, or the variable is
not set). Never paste the output of `security dump-keychain` anywhere.

Must not: never loosen the profile to get a test green. No `(allow mach-lookup)` without a name list, no name
from `_MACH_NEVER`, no removal of an existing deny. If you are on Linux, do not remove the xfail marker: write
"SANDBOX-1 code done, needs the Mac run" in the progress file and leave the marker.

Owner decision needed: none. (If step 4 needs a name that is not on the list, that is a question for the owner.)

---

## SCANNERS-5 — a card number followed by expiry or CVV is missed   (high)

Test: tests/test_open_scanners.py::test_card_followed_by_expiry_or_cvv (strict xfail, 2 cases; remove the
xfail marker in the same commit)

Checked: scratch. Scanner corpus and PII tests stayed green.

Root cause: `src/hera/privacy/scanners/pii.py:68` `_CARD = (?<!\d)(?:\d[ -]?){12,18}\d(?!\d)` is greedy. In
`4111 1111 1111 1111 12/25` it swallows the `12` and returns one 18-digit match. That fails Luhn at `:82`
`_has_card`, and `finditer` never tries the 16-digit prefix.

Fix: in `pii.py`, keep `_CARD_PREFIX` and `luhn_ok`. Delete `_CARD`. Replace `_has_card` with:
```python
_DIGIT_RUN = re.compile(r"\d+(?:[ -]\d+)*")


def _card_like(digits: str) -> bool:
    return bool(13 <= len(digits) <= 19 and len(set(digits)) > 1 and _CARD_PREFIX.match(digits)
                and luhn_ok(digits))


def _has_card(text: str) -> bool:
    """Every window of whole digit groups, 13 to 19 digits long, inside one run of digits and single
    space/dash separators. So trailing groups (expiry, CVV) or leading ones cannot hide a card."""
    for m in _DIGIT_RUN.finditer(text):
        groups = re.split(r"[ -]", m.group(0))
        for i in range(len(groups)):
            digits = ""
            for g in groups[i:]:
                digits += g
                if len(digits) > 19:
                    break
                if _card_like(digits):
                    return True
    return False
```
This is linear: each start group stops after 19 digits. Check with `grep -n "_CARD\b" src/` that nothing else
uses `_CARD` before deleting it.

Also check: `_FEDEX` and `_USPS` at `pii.py:92-93` use fixed lengths with look-arounds and do not have this bug.
Leave them.

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_scanners.py tests/test_scanners_pii.py tests/test_scanners_corpus.py tests/test_scanners_blocking.py tests/test_scanners_structured.py
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_gateway.py
```

Must not: do not raise the false-block limit in `tests/test_scanners_corpus.py` and do not narrow what counts
as a card. More blocking is the safe direction (README rule 4).

Owner decision needed: none.

---

## ARTIFACTS-3 — gc deletes the members of a pinned tree with a manifest over 64 MiB   (high)

Test: tests/test_open_artifacts.py::test_gc_deletes_members_of_pinned_tree_with_large_manifest (strict xfail;
remove the xfail marker in the same commit)

Checked: scratch.

Root cause: `src/hera/artifacts/manifest.py:139` `put_tree` stores a manifest of any size. But
`src/hera/artifacts/gc.py:65` `_members` returns `[]` for an object over `MAX_MANIFEST_BYTES`, so the members
of such a tree are never roots and gc deletes them. `manifest.py:161` `verify_tree` skips it the same way.

Fix (refuse at put time, and fail closed in gc for anything already stored):
1. `manifest.py` `put_tree`: replace the last line `return store.put(encode_manifest(entries))` with
   ```python
   data = encode_manifest(entries)
   if len(data) > MAX_MANIFEST_BYTES:
       raise TreeError(f"tree manifest is {len(data)} bytes, over the {MAX_MANIFEST_BYTES} byte limit")
   return store.put(data)
   ```
2. `manifest.py` `parse_manifest`: as its first statement add
   `if len(data) > MAX_MANIFEST_BYTES: raise TreeError("manifest is larger than the limit")`.
3. `gc.py`: add `class GcError(RuntimeError)` with the docstring "gc cannot build a complete root set". In
   `_members`, change the oversize case so that gc never guesses. Replace
   ```python
   if not stat.S_ISREG(st.st_mode) or st.st_size > manifest.MAX_MANIFEST_BYTES:
       return []
   ```
   with
   ```python
   if not stat.S_ISREG(st.st_mode):
       return []
   if st.st_size > manifest.MAX_MANIFEST_BYTES:
       with open(path, "rb") as fh:
           head = fh.read(12)
       if head == b'{"entries":[':            # how every canonical manifest starts
           raise GcError(f"tree manifest {h} is over the size limit; refusing to collect")
       return []
   ```
   This sits inside the existing `try:`; that is fine, because `GcError` is a `RuntimeError` and the handler
   below only catches `(OSError, ValueError)`. Do not make `GcError` a subclass of either.
4. `src/hera/cli.py` around line 1576 (`hera artifact gc`): wrap `agc.plan(conn, store)` and `agc.apply(...)` in
   `try: ... except agc.GcError as e: print(f"error: {e}", file=sys.stderr); return 2`.
5. Add a test in `tests/test_artifacts.py`: write an object over a monkeypatched small `MAX_MANIFEST_BYTES` whose
   bytes start with `{"entries":[`, age it, and assert `gc.plan` raises `gc.GcError`.

Also check: `manifest.verify_tree` (`:161`) returns `None` ("not a tree") for an oversize object. After step 1
no new oversize tree can be stored, so leave it. `put_tree` stores the member files before the manifest; a
refused tree leaves unrooted members that the next gc removes after the grace period. That is fine.

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_artifacts.py tests/test_artifacts.py tests/test_artifact_index.py tests/test_artifact_cli.py tests/test_artifact_outputs.py
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_worker_runtime.py tests/test_dhca_transfer.py
```

Must not: gc must never delete when it cannot read a possible root. Do not "fix" this by raising the cap inside
gc only.

Owner decision needed: none blocking. Default chosen: a tree whose manifest would exceed 64 MiB (about 500,000
files) is refused at `put` time. Note it under "Questions" so the owner can ask for large-tree support later.

---

## DECIDE-1 — `python --check-hash-based-pycs VALUE` hides the runtime from the model-launch checks   (high)

Test: tests/test_open_decide.py::test_python_value_option_hides_vllm_runtime (strict xfail; remove the xfail
marker in the same commit)

Checked: scratch. This recipe also fixes a second form of the same bug found while writing it:
`python3 -uX dev -mvllm.entrypoints.cli.main serve Qwen/Qwen2` is accepted today, because a value-taking option
inside a cluster of short options (`-uX dev`) is not recognised either.

Root cause: `src/hera/modelpolicy.py:666` `_python_target` knows only `-W` and `-X` as options with a value, and
only when they start the token. `--check-hash-based-pycs default` leaves `default` to be read as the script, so
`_program` finds no runtime, `raw_runtime()` returns `''`, and `check_command(verify=False)` accepts the command
with no repo-id check, no lock check and no offline environment (`modelhost.py:956`).

Fix: in `_python_target`, replace everything from the line `if a[:2] in ("-W", "-X"):` down to and including the
final `i += 1` of the loop body with:
```python
        if a.startswith("--"):
            # the one long interpreter option that takes a separate value
            i += 2 if a == "--check-hash-based-pycs" else 1
            continue
        letters = a[1:]
        step = 1
        for at, c in enumerate(letters):              # a cluster such as -uX dev or -Bm module
            rest = letters[at + 1:]
            if c in "mc":                             # -m <module> / -c <code> (or -mmodule)
                target = (rest if rest else (str(argv[i + 1]) if i + 1 < len(argv) else "")).lower()
                return i + (1 if rest else 2), target, c
            if c in "WX":                             # its value: the rest of the cluster, or the next token
                step = 1 if rest else 2
                break
        i += step
```
Keep the earlier branches (`--`, `-`, and "not starting with `-`") and the final `return i, "", ""` as they are.
Add two assertions to the bug's test file as new tests:
```python
@pytest.mark.parametrize("opts", [["-uX", "dev"], ["-uW", "ignore"], ["-X", "dev"], ["-Wmc"],
                                  ["--check-hash-based-pycs=default"]])
def test_interpreter_options_never_hide_the_runtime(opts):
    argv = ["python3", *opts, "-mvllm.entrypoints.cli.main", "serve", "Qwen/Qwen2"]
    assert M.raw_runtime(argv) == "vllm"
    with pytest.raises(M.ModelRefused):
        M.check_command(argv, verify=False)
```

Also check: `escape_hatch` (`:766`, calls `_python_target` at `:779`) and `_program` (`:693`) use the same
function, so they are fixed by it. Nothing else parses interpreter options.

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_decide.py
.venv/bin/python -m pytest -q -p no:cacheprovider $(grep -l "modelpolicy" tests/*.py)
```

Must not: never make the parser skip a token it does not understand in a way that accepts the command. When in
doubt the runtime must be found or the command refused.

Owner decision needed: none.

---

# Part 2: bugs that DACP builds on

## DHCA-1 — the worker's `unknown_job` reply is dropped as stale   (medium)

Test: tests/test_open_dhca.py::test_unknown_job_poll_reply_requeues_unsure_offer,
::test_unknown_job_poll_reply_expires_running_lease, ::test_unknown_job_result_reply_expires_collecting_lease
(strict xfail, 3 tests; remove all three markers in the same commit)

Checked: scratch.

Root cause: the worker always answers `unknown_job` with `epoch=0` (`src/hera/worker/server.py:501` and `:508`).
`src/hera/dhca/dispatch.py:791` `_poll` and `:829` `_fetch` pass `reply.epoch` on, and
`src/hera/dhca/leases.py:226` drops any reply whose epoch is not the lease's epoch. So the `unknown_job`
branches never run and the lease waits out its deadline.

Fix (in `dispatch.py` only; do not touch `leases.py` or the worker):
1. Add above `class Dispatcher`:
   ```python
   def _reply_epoch(reply, lease) -> int:
       """The worker answers `unknown_job` with epoch 0 (it knows no epoch for the job). That reply answers
       the request just sent for `lease.epoch` on the pinned connection, so it is about the current epoch."""
       if reply.status == "unknown_job" and reply.epoch == 0:
           return lease.epoch
       return reply.epoch
   ```
2. In `_poll`, in the final `self._feed(...)`, change `epoch=reply.epoch` to `epoch=_reply_epoch(reply, L)`.
3. In `_fetch`, directly after the `except (_Lost, _Refused)` block, add the same job check `_poll` has, then use
   the helper:
   ```python
   if reply.job_id != L.job_id:
       run.next_fetch_ms = self.clock_ms() + run.poll_gap_ms
       return
   self._feed(run, Event(Ev.RESULT_REPLY, self.clock_ms(), status=reply.status, epoch=_reply_epoch(reply, L)))
   ```

Also check: `_offer` (`dispatch.py` around `:770-782`) feeds `epoch=reply.epoch` for `OFFER_REPLY`. The worker
does not answer an offer with `unknown_job`, so leave it. `tests/test_dhca_failures.py` feeds `epoch=L.epoch`
by hand, which is why it never caught this; do not change that harness.

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_dhca.py tests/test_dhca_dispatch.py tests/test_dhca_failures.py tests/test_dhca_scheduler.py tests/test_dhca_conformance.py
```

Must not: do not relax the stale-reply rule in `leases.py:226`. Only an `unknown_job` reply with epoch 0 and the
right `job_id` is mapped; every other epoch mismatch stays ignored.

Owner decision needed: none.

---

## DHCA-2 — a worker can make the coordinator download any amount of data   (medium)

Test: tests/test_open_dhca.py::test_oversize_record_is_refused_before_download (strict xfail; remove the xfail
marker in the same commit)

Checked: scratch.

Root cause: `src/hera/dhca/dispatch.py:860-912` `_verify` trusts the sizes in the worker's `ResultReply` and
downloads every output before `parse_record` applies the 64 KiB `RECORD_CAP_BYTES` (`:326`). The tree size from
`_remote_size` (`:881`) is not capped either.

Fix (in `dispatch.py`):
1. Next to `RECORD_CAP_BYTES = 64 * 1024` (`:115`) add:
   ```python
   MAX_RESULT_OBJECT_BYTES = 512 * 2 ** 20      # one output object; equals sandbox.Limits.max_file_mb's default
   MAX_RESULT_TOTAL_BYTES = 2 * 2 ** 30         # everything one result may make this computer download
   MAX_TREE_MANIFEST_BYTES = 64 << 20           # same number as artifacts.manifest.MAX_MANIFEST_BYTES
   ```
2. In `_verify`, directly after the loop that fills `sizes` and before `allowed = self._allowed(...)`, add:
   ```python
   if reply.outputs[0].size > RECORD_CAP_BYTES:          # the output record: capped before any download
       return "mismatch"
   if any(o.size > MAX_RESULT_OBJECT_BYTES for o in reply.outputs) \
           or sum(sizes.values()) > MAX_RESULT_TOTAL_BYTES:
       return "mismatch"
   ```
3. In the same function, where the tree size comes from `_remote_size`, change `if size is None:` to
   `if size is None or size > MAX_TREE_MANIFEST_BYTES:` (it already returns `"mismatch"`). After
   `sizes[tree] = size` add `if sum(sizes.values()) > MAX_RESULT_TOTAL_BYTES: return "mismatch"`.
4. Add a test next to the bug's test: a reply whose record is small but whose second output claims
   `MAX_RESULT_OBJECT_BYTES + 1` returns `"mismatch"` and `download` is never called.

Also check: `T.download` in `src/hera/dhca/transfer.py` takes the size as given; the caps belong in `_verify`
before the call, as above. Negative sizes: `sizes.setdefault` accepts them; add `or o.size < 0` to the `any(...)`
in step 2.

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_dhca.py tests/test_dhca_dispatch.py tests/test_dhca_transfer.py tests/test_dhca_conformance.py tests/test_dhca_failures.py
```

Must not: a result over a cap is a `"mismatch"` (rejected), never truncated and accepted.

Owner decision needed: none blocking. Default chosen: 512 MiB per object, 2 GiB per result. Note both numbers
under "Questions"; DACP milestone 1 may need larger ones for model deltas.

---

## DHCA-3 — one coordinator crash makes a worker unusable forever   (medium)

Test: tests/test_open_dhca.py::test_orphaned_lease_does_not_block_worker_forever (strict xfail; remove the xfail
marker in the same commit)

Checked: scratch.

Root cause: `src/hera/dhca/scheduler.py:554` `in_flight_counts` counts every `job_leases` row in a held state,
with no time limit. Rows cannot be deleted (trigger) and a crashed run's job id is never driven again, so
`_view` (`scheduler.py:384`) rejects the worker as `at_max_concurrent` for good.

Fix:
1. `scheduler.py`: change the import to `from .leases import Lease, LeaseConfig, LeaseError, State`. Replace
   `in_flight_counts` with:
   ```python
   # No live dispatcher holds a lease longer than max_lease_total plus the ack and collect windows.
   ORPHAN_AFTER_S = (LeaseConfig().max_lease_total_ms + 2 * LeaseConfig().ttl_ms) / 1000


   def in_flight_counts(conn: sqlite3.Connection, *, now: float | None = None,
                        orphan_after_s: float = ORPHAN_AFTER_S) -> dict[str, int]:
       """The coordinator's own in-flight assignments per worker (held leases), from SQLite.

       With `now` (wall-clock seconds): a held row granted more than `orphan_after_s` ago is not counted.
       Such a row was left behind by a coordinator that stopped mid-job. The row itself is never changed."""
       marks = ",".join("?" * len(_HELD))
       args: list = [s.value for s in _HELD]
       extra = ""
       if now is not None:
           extra = " AND granted_at >= ?"
           args.append(now - orphan_after_s)
       return {r[0]: r[1] for r in conn.execute(
           f"SELECT worker_id, count(*) FROM job_leases WHERE state IN ({marks}){extra} "
           "GROUP BY worker_id ORDER BY worker_id", args)}
   ```
2. `dispatch.py:674` (`_snapshot`): change `S.in_flight_counts(self.conn)` to
   `S.in_flight_counts(self.conn, now=self.wall())`.
3. `src/hera/cli.py:2345` (`_worker_rows`): change to `scheduler.in_flight_counts(conn, now=time.time())`
   (import `time` in that function if it is not imported).
4. Add a test in `tests/test_dhca_scheduler.py`: a row granted at `at=1.0` is counted with `now=100.0` and not
   counted with `now=1.0 + S.ORPHAN_AFTER_S + 1`.

Also check: `tests/test_dhca_scheduler.py::test_in_flight_from_sqlite_reaches_max_concurrent` calls
`in_flight_counts(c)` with no `now`; it must keep passing (no `now` means no time filter).

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_dhca.py tests/test_dhca_scheduler.py tests/test_dhca_dispatch.py tests/test_dhca_failures.py
```

Must not: do not delete or rewrite `job_leases` rows and do not drop a trigger. Only the count changes.

Owner decision needed: none blocking. Default chosen: a held lease older than 33 minutes (30 min
`max_lease_total` + 2 x 90 s) is treated as orphaned. After a crash the worker is free again after at most that
long. Note it under "Questions".

---

## SANDBOX-2 — a huge file-size limit raises the wrong error out of the worker   (medium)

Test: tests/test_open_sandbox.py::test_huge_file_limit_does_not_escape_as_subprocess_error (strict xfail;
remove the xfail marker in the same commit)

Checked: scratch.

Root cause: `src/hera/worker/runtime.py:134-151` `_check_limits` accepts `max_file_mb` up to `2**62`.
`src/hera/sandbox.py:295-310` multiplies by `1024*1024` inside `preexec_fn`; `setrlimit` raises `OverflowError`,
which `setl` does not catch, so `subprocess` raises `SubprocessError`. `LocalWorkerRuntime._execute`
(`runtime.py:290`) only catches `(ValueError, OSError)`. `memory_mb` has the same overflow on Linux.

Fix:
1. `sandbox.py`, above `_make_preexec`:
   ```python
   _RLIM_MAX = 2 ** 63 - 1


   def _check_rlimits(limits: Limits) -> None:
       """In the parent, before fork: a limit setrlimit cannot take is a caller mistake (ValueError)."""
       if int(limits.cpu_s) + 1 > _RLIM_MAX or int(limits.cpu_s) < 0:
           raise ValueError("limit cpu_s is out of range")
       for name, value in (("max_file_mb", limits.max_file_mb), ("memory_mb", limits.memory_mb)):
           if value is None:
               continue
           if isinstance(value, bool) or not isinstance(value, int) or value < 0 \
                   or value * 1024 * 1024 > _RLIM_MAX:
               raise ValueError(f"limit {name} is out of range")
   ```
2. In `run()`, call `_check_rlimits(limits)` on the line before `preexec = _make_preexec(limits)`.

Do not change `worker/runtime.py` `_check_limits`: the bug's test calls it with `2 ** 62` outside its `try`
and expects it to accept the value. The refusal now comes from `sandbox.run` as a `ValueError`, which
`LocalWorkerRuntime._execute` (`runtime.py:290`) already turns into a `failed / sandbox_error` result.

Also check: `setl` in `_make_preexec` keeps catching `(ValueError, OSError)` only; do not add a broad `except`
inside `preexec_fn`. The stale comment at `runtime.py:149` ("setrlimit fails in the child beyond this") can be
reworded to "sandbox.run refuses limits setrlimit cannot take".

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_sandbox.py tests/test_sandbox.py tests/test_worker_runtime.py tests/test_hunt9_runtime.py tests/test_worker_server.py
```

Must not: do not clamp an out-of-range limit to "unlimited". Refuse it.

Owner decision needed: none.

---

## SANDBOX-3 — a run's private temp dir is left on disk if the child locks a subfolder   (low)

Test: tests/test_open_sandbox.py::test_private_tmp_removed_even_if_child_locks_it (strict xfail; remove the
xfail marker in the same commit)

Checked: by reading. On Linux as root the test passes before any fix, so it could not prove the change. Run it
as a normal user.

Root cause: `src/hera/sandbox.py:600` `run()` ends with `shutil.rmtree(tmp, ignore_errors=True)`. If the child
did `chmod 000` on a subdirectory, `rmtree` gives up silently and the files stay in the user's temp dir.
`worker/runtime.py:156` `_open_up` handles this for worker workspaces; `sandbox.run` does not.

Fix: in `sandbox.py` add `import stat` (keep imports sorted) and, above the `# ---- running` section:
```python
def _remove_private(root: str) -> None:
    """Delete a run's private temp dir even if the child removed its own permissions on a subdirectory.
    Never through a symlink: os.walk does not follow them and only real directories are chmodded."""
    for dirpath, dirnames, _files in os.walk(root):        # top-down: opened before it is entered
        for d in (dirpath, *(os.path.join(dirpath, n) for n in dirnames)):
            try:
                if stat.S_ISDIR(os.lstat(d).st_mode):
                    os.chmod(d, 0o700)
            except OSError:
                pass
    shutil.rmtree(root, ignore_errors=True)
```
In the `finally:` of `run()`, replace `shutil.rmtree(tmp, ignore_errors=True)` with `_remove_private(tmp)`.
Leave the `mark_dir` cleanup as it is (the child cannot write there).

Also check: do not import `hera.worker` from `sandbox.py` to reuse `_open_up`; a test forbids coordinator modules
importing the worker. The duplicate helper is fine; add one line to `CLEANUP-LATER.md` ("one shared force-remove
helper for sandbox.py and worker/runtime.py").

Run (as a normal user, not root):
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_sandbox.py tests/test_sandbox.py tests/test_worker_runtime.py
```

Must not: never chmod through a symlink or outside `tmp`.

Owner decision needed: none.

---

## SANDBOX-4 — a checkout can create folders outside itself on a case-insensitive disk   (medium)

Test: tests/test_open_sandbox.py::test_checkout_never_creates_directories_outside (strict xfail; remove the
xfail marker in the same commit). It skips on a case-sensitive disk (Linux), so it must be run on the Mac.

Checked: by reading.

Root cause: `src/hera/workspace.py:424-429` `TaskRepo._materialize` calls
`parent.mkdir(parents=True, exist_ok=True)` and only afterwards checks `realpath(parent)`. On APFS a commit with
a symlink `A -> /any/dir` and a file `a/b/c/x` makes `mkdir` walk through the symlink (`a` is `A` there) and
create `/any/dir/b/c` before the check raises.

Fix: in `_materialize`, replace these four lines
```python
                parent = target.parent
                parent.mkdir(parents=True, exist_ok=True)
                pr = os.path.realpath(parent)
                if pr != dest_real and not pr.startswith(dest_real + os.sep):
                    raise ValueError("path escapes the checkout directory")
```
with
```python
                cur = Path(dest_real)
                for part in rel.split("/")[:-1]:        # one level at a time, never through a link
                    cur = cur / part
                    try:
                        os.mkdir(cur)
                    except FileExistsError:
                        if not stat.S_ISDIR(os.lstat(cur).st_mode):
                            raise ValueError(f"conflicting paths in commit: {rel}") from None
                target = cur / rel.split("/")[-1]
```
and delete the earlier line `target = dest / rel` in that loop. In the submodule branch replace
`target.mkdir(exist_ok=True)` with:
```python
                    try:
                        os.mkdir(target)
                    except FileExistsError:
                        if not stat.S_ISDIR(os.lstat(target).st_mode):
                            raise ValueError(f"conflicting paths in commit: {rel}") from None
                    continue
```
`os.lstat` does not follow links, so a symlink where a directory is needed is always refused, on any disk.
Make sure `stat` is imported in `workspace.py`.

Also check: the file write keeps `O_EXCL | O_NOFOLLOW` and `os.symlink` raises `FileExistsError` on a clash; the
existing `except FileExistsError` at the end turns that into `ValueError`. `oracle/adapters/pytest_adapter.py`
`_restore` (`:295`) already walks one level at a time with `lstat`; it is the model for this fix.

Run (on the Mac):
```
.venv/bin/python -m pytest -q -p no:cacheprovider -rs tests/test_open_sandbox.py tests/test_workspace.py tests/test_final_review_sandbox_oracle.py tests/test_verify_e2e.py
```
`-rs` must not list this test as skipped. On Linux, run the same command to check for regressions, leave the
xfail marker in place, and write "SANDBOX-4 code done, needs the Mac run" in the progress file.

Must not: do not remove the escape check without the per-level `lstat` in place. Never follow a symlink while
building a checkout.

Owner decision needed: none.

---

## ARTIFACTS-1 — gc deletes a member of a tree that was pinned after the plan   (medium)

Test: tests/test_open_artifacts.py::test_gc_apply_deletes_member_of_tree_pinned_after_plan (strict xfail;
remove the xfail marker in the same commit)

Checked: scratch.

Root cause: `src/hera/artifacts/gc.py:122` `_still_unrooted` (called from `apply`, `:159`) re-checks a
candidate's own pin, references, index row and mtime, but not whether it is now a member of a tree that became
a root after `plan()`.

Fix (all in `gc.py`):
1. `Plan` dataclass: add two fields after `grace`:
   ```python
   roots: frozenset = frozenset()            # the root closure plan() computed
   store: LocalArtifactStore | None = None
   ```
   In `plan()`, build the result with
   `Plan(kept_roots=len(roots), now=now, grace=grace, roots=frozenset(roots), store=store)`.
2. Add two helpers above `apply`:
   ```python
   def _closure(store: LocalArtifactStore, start) -> set[str]:
       seen = set(start)
       stack = list(seen)
       while stack:
           for m in _members(store, stack.pop()):
               if m not in seen:
                   seen.add(m)
                   stack.append(m)
       return seen


   def _new_db_roots(conn: sqlite3.Connection, plan_: Plan) -> frozenset:
       """Pinned or referenced now, but not a root when plan() ran."""
       cur = {r[0] for r in conn.execute("SELECT DISTINCT hash FROM artifact_pins")} | _referenced(conn)
       return frozenset(cur - plan_.roots)
   ```
3. In `apply`, before the `for c in plan_.candidates:` loop:
   ```python
   cache: dict = {}
   fresh: set[str] = set()
   if plan_.store is not None:                   # objects written since plan(): a received tree manifest
       wall = max(now, time.time())
       fresh = {h for h, _p, st in _objects(plan_.store) if wall - st.st_mtime < plan_.grace} - plan_.roots
   ```
4. In `apply`, directly after `reason = _still_unrooted(conn, c, now, plan_.grace)` (inside the lock):
   ```python
   if reason is None and plan_.store is not None:
       key = _new_db_roots(conn, plan_)
       if key not in cache:
           cache[key] = _closure(plan_.store, key | fresh)
       if c.ident in cache[key]:
           reason = "member of a tree rooted since gc plan"
   ```

Also check: ARTIFACTS-2 is the same "no re-check in apply" class for temp files; it has its own recipe. A tree
whose manifest arrives while `apply` is already running, and which is neither pinned nor referenced, is still
not seen (the `fresh` scan runs once). Do not try to solve that here; add it to "Questions" as "gc: unindexed
tree received during apply".

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_artifacts.py tests/test_artifacts.py tests/test_artifact_index.py tests/test_artifact_cli.py tests/test_artifact_outputs.py
```

Must not: when unsure, gc keeps the object. Never remove a re-check to make gc faster.

Owner decision needed: none.

---

## ARTIFACTS-2 — gc deletes a `.part` file that started receiving data again   (medium)

Test: tests/test_open_artifacts.py::test_gc_apply_deletes_part_file_that_resumed_after_plan (strict xfail;
remove the xfail marker in the same commit)

Checked: scratch.

Root cause: `src/hera/artifacts/gc.py:182-189`, the temp branch of `apply`, unlinks `*.tmp` and `*.part`
candidates with no second look at the mtime. `docs/ARTIFACTS.md` section 8 says a `.part` that still receives
slices stays rooted.

Fix: in that branch, replace the `try:` block with:
```python
        try:
            st = os.lstat(c.path)
            if not stat.S_ISREG(st.st_mode):
                skipped.append((c, "not a regular file"))
                continue
            if max(now, time.time()) - st.st_mtime < plan_.grace:
                skipped.append((c, "written again since gc plan"))
                continue
            os.unlink(c.path)
        except FileNotFoundError:
            pass
        except OSError as exc:
            skipped.append((c, str(exc)))
            continue
        removed.append(c)
```

Also check: ARTIFACTS-1 (same class, objects). Nothing else unlinks from a plan.

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_artifacts.py tests/test_artifacts.py tests/test_artifact_cli.py tests/test_dhca_transfer.py
```

Must not: do not shorten `GRACE_SECONDS`.

Owner decision needed: none.

---

## ARTIFACTS-4 — a manifest can hold a path that is both a file and a folder   (low)

Test: tests/test_open_artifacts.py::test_manifest_accepts_path_that_is_both_file_and_directory_after_casefold
(strict xfail; remove the xfail marker in the same commit)

Checked: scratch.

Root cause: `src/hera/artifacts/manifest.py:50-65` `_check_set`. File keys are `_fold(p)` (NFC then casefold).
Directory keys are `_fold(p)` split on `/` and then normalised to NFC **again** (`:62`). Casefold output is not
always NFC (`U+01F0` becomes `j` + `U+030C`), so the two key sets never meet.

Fix: in `_check_set`, line 62, use the same key form for directories as for files:
```python
            folded_dirs["/".join(parts[:i])] = p
```
(remove the `unicodedata.normalize("NFC", ...)` wrapper on that line only).

Also check: `CLEANUP-LATER.md` already lists "one shared case-insensitive same-path helper" (workspace,
checkstore, toolpacks). Do not merge them now.

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_artifacts.py tests/test_artifacts.py tests/test_worker_runtime.py tests/test_dhca_transfer.py
```

Must not: do not make `_fold` weaker (it must keep both NFC and casefold).

Owner decision needed: none.

---

## ARTIFACTS-5 — an over-long path in a tree raises a raw OSError out of the worker   (low)

Test: tests/test_open_artifacts.py::test_materialize_overlong_component_escapes_as_oserror (strict xfail;
remove the xfail marker in the same commit)

Checked: scratch.

Root cause: `src/hera/artifacts/manifest.py:28` `check_path` has no length limit, so `materialize` (`:187`) and
`_copy_member` (`:244`) hit `OSError(ENAMETOOLONG)`. `src/hera/worker/runtime.py:280-284` only catches
`ArtifactNotFound`, `ArtifactCorrupt` and `TreeError` around `materialize`, so the error escapes the job.

Fix: in `manifest.py` add `import errno` and, in `materialize`, change the cleanup handler
`except BaseException:` to `except BaseException as exc:`. At the end of that handler, replace the bare `raise`
with:
```python
        if isinstance(exc, OSError) and exc.errno in (errno.ENAMETOOLONG, errno.EEXIST, errno.ENOTDIR,
                                                      errno.EISDIR, errno.EILSEQ, errno.EINVAL):
            raise TreeError(f"tree cannot be written here: {os.strerror(exc.errno)}") from None
        raise
```
Do **not** add a length limit to `check_path`: a limit there changes which stored trees parse, and the bug's
test builds its manifest with `encode_manifest`, which would then raise outside the test's `pytest.raises`.

Also check: `runtime.py:280-284` then reports such a tree as `refused / hash_mismatch` through the existing
`TreeError` handler. Other `OSError`s (disk full, I/O error) still escape `_execute` there; do not swallow them
in this fix, add "worker: OSError from materialize other than a path error" under "Questions".

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_artifacts.py tests/test_artifacts.py tests/test_artifact_cli.py tests/test_worker_runtime.py
```

Must not: the cleanup of written files and folders must still run before the error is raised.

Owner decision needed: none.

---

# Part 3: the remaining medium bugs

## LOOP-1 — a billed refusal is sent again and billed twice   (severity not recorded; treat as medium)

Test: tests/test_hunt10_loop.py::test_billed_rejected_reply_is_not_resent (strict xfail, 3 cases; remove the
xfail marker in the same commit)

Checked: scratch.

Root cause: `src/hera/agent/loop.py` `_complete` (around `:343-358`) retries every `ProviderError` up to
`PROVIDER_FAILURES`, including a `ReplyRejected` with `had_reply=True` (refusal, content filter, truncated).
That reply was already billed and would come back the same.

Fix:
1. Add `ReplyRejected` to the existing import from `..providers.base` in `loop.py`.
2. Add above `_complete`:
   ```python
   def _billed_and_final(e: ProviderError) -> bool:
       """A reply that arrived, was billed, and would come back the same: resending pays twice."""
       return (isinstance(e, ReplyRejected) and e.had_reply
               and e.kind in ("refusal", "content_filter", "truncated"))
   ```
3. In `_complete`, add `or _billed_and_final(e)` to the condition that re-raises:
   `if failures >= PROVIDER_FAILURES or e.kind == "context_length" or _billed_and_final(e) \`

Also check: other `ReplyRejected` kinds (for example a malformed reply) are still retried on purpose. Do not
widen the list.

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_hunt10_loop.py tests/test_agent_loop.py tests/test_orchestrator.py
```

Must not: a budget check or ledger row must not be skipped; this change only removes a resend.

Owner decision needed: none.

---

## ORCH-1 — a resumed continuation installs an unchecked `max_usd`   (severity not recorded; treat as medium)

Test: tests/test_hunt10_orchestrator.py::test_resumed_continuation_validates_max_usd (strict xfail; replace the
test as shown below and remove the marker in the same commit)

Checked: scratch. With the fix the original test fails on its line `assert seen, "no ledger check ran"`, because
a refused continuation runs no ledger check. The test has to be replaced.

Root cause: `src/hera/agent/orchestrator.py` `continue_` (`:1202`). The branch for an interrupted continuation
(`v.stopped is None` and `v.continued` set) calls `self._loop_with_cap(max_usd ...)` without the
`math.isfinite(max_usd) and max_usd > 0` check that the normal branch has further down. `0.0` installs a cap of
zero; `nan` and `-1` raise `ValueError` later instead of `ContinueRefused`.

Fix:
1. At the very top of `continue_`, before `s = self.spec`:
   ```python
   if max_usd is not None and (isinstance(max_usd, bool) or not isinstance(max_usd, (int, float))
                               or not math.isfinite(max_usd) or max_usd <= 0):
       raise ContinueRefused("max_usd must be a finite amount above 0")
   ```
   Leave the later check in place.
2. Replace the body of the test from `seen = []` to the end with:
   ```python
       seen = []
       orig = Ledger.check

       def spy(self, **kw):
           seen.append(self.budget.per_task_usd)
           return orig(self, **kw)
       monkeypatch.setattr(Ledger, "check", spy)
       with pytest.raises(ContinueRefused):
           continue_task(conn, "toy", spec=rig.spec(), providers=rig.providers, policy=rig.policy, max_usd=bad)
       # an invalid cap is refused before anything runs, and is never installed as the per-task cap
       assert not any(x != x or x <= 0 for x in seen), seen
   ```
   Change the parametrize line to `@pytest.mark.parametrize("bad", [0.0, -1.0, float("nan")])` and add
   `ContinueRefused` to the import from `hera.agent.orchestrator`.

Also check: `src/hera/cli.py` `task continue` passes `--max-usd` through; grep `max_usd` in `cli.py` and confirm
a `ContinueRefused` is printed as an error and not a traceback (it already is for the normal branch).

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_hunt10_orchestrator.py tests/test_orchestrator.py
.venv/bin/python -m pytest -q -p no:cacheprovider $(grep -l "continue_task\|task continue\|\"continue\"" tests/*.py)
```

Must not: never install a cap that was not validated. Do not loosen the budget check.

Owner decision needed: none.

---

## ORCH-2 — a task can be resumed under a different repository id   (severity not recorded; treat as medium)

Test: tests/test_hunt10_orchestrator.py::test_run_refuses_spec_whose_repo_id_differs_from_the_stored_task
(strict xfail; remove the xfail marker in the same commit)

Checked: scratch.

Root cause: `src/hera/agent/orchestrator.py` `run` (`:1097`). It compares the stored objective with the spec but
not the stored `repo_id`. A resumed task can therefore run with another repository's (weaker) privacy label.

Fix: in `run`, directly after the objective check
(`raise TaskConfigError("this task already exists with a different objective")`), add:
```python
        if row["repo_id"] and row["repo_id"] != s.repo_id:
            raise TaskConfigError("this task already exists for a different repository")
```

Also check: `continue_task` goes through `continue_`, which does not insert a task row; `rig.spec()` in tests
carries the same repo id. Run the continue tests too.

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_hunt10_orchestrator.py tests/test_orchestrator.py tests/test_cli_run.py
```

Must not: do not "repair" a mismatch by overwriting the stored `repo_id`.

Owner decision needed: none.

---

## AGENTTOOLS-1 — `read_file` skips lines of non-UTF-8 files   (medium)

Test: tests/test_open_agenttools.py::test_read_file_never_skips_lines_of_non_utf8_text (strict xfail; remove
the xfail marker in the same commit)

Checked: scratch.

Root cause: `src/hera/agent/tools.py:620-626` `ToolBox._read_text`. The size budget adds `len(raw)` (file
bytes), but an invalid byte decodes to `U+FFFD`, which is 3 bytes in UTF-8. The body is then cut by encoded
bytes after the loop, while the hint still says `start_line + len(out)`, so the cut lines are never shown.

Fix: in the read loop, count what is actually sent. Change
```python
                    if cont or size + len(raw) > READ_MAX_BYTES - 200:
```
to
```python
                    width = len(text.encode("utf-8"))     # U+FFFD is 3 bytes: count what is sent
                    if cont or size + width > READ_MAX_BYTES - 200:
```
and, a few lines below, `size += len(raw)` to `size += width`. Leave the post-loop cut in place (it now only
ever applies to the single-huge-line case).

Also check: `_read_visible` (`:785`) uses the same function and is fixed by it.

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_agenttools.py tests/test_agent_tools.py
```

Must not: do not raise `READ_MAX_BYTES` or `READ_MAX_LINES`.

Owner decision needed: none.

---

## AGENTTOOLS-3 — a file name that is not UTF-8 crashes every attempt   (medium)
## AGENTTOOLS-4 — a file name with newlines forges a "## Requirements" section in the prompt   (medium)

These two share one fix, so they are the one exception to "one bug per commit": the helper below makes both
tests pass at once, and a strict-xfail test that passes fails the suite. Make **one commit** that removes both
markers and moves both rows to `## Fixed`, and write two lines under "Done" in the progress file.

Test: tests/test_open_agenttools.py::test_initial_messages_survive_a_non_utf8_file_name (AGENTTOOLS-3) and
::test_initial_messages_file_names_cannot_forge_sections (AGENTTOOLS-4) (strict xfail; remove the markers)

Checked: scratch.

Root cause: `src/hera/agent/prompts.py:83-84` and `:95` `initial_messages`. Repository file names go into the
user message verbatim. `os.fsdecode` names can hold surrogate characters, so `.encode("utf-8")` raises
(AGENTTOOLS-3). `git ls-tree -z` keeps newlines in names, so a name can add fake sections (AGENTTOOLS-4).

Fix: in `prompts.py`, above `initial_messages`:
```python
def _shown_name(name: str) -> str:
    """A file name on ONE line of the prompt: control, separator and undecodable characters escaped."""
    return "".join(c if c.isprintable() else c.encode("unicode_escape").decode("ascii") for c in str(name))
```
Use it at both places a name is shown:
```python
    parts += ["", f"## Repository files ({len(files)})"] + [_shown_name(f) for f in files[:_FILES_MAX]]
```
and
```python
        parts += [f"### {_shown_name(name)}", text.rstrip("\n"), ""]
```

Also check: `ToolBox._list_dir` and the `search` result lines in `src/hera/agent/tools.py` also print file
names to the model. Read them: if a name is printed without escaping, apply the same rule there (import
`_shown_name` from `prompts`) and add a test with a newline in a file name. If you are not sure, write it under
"Questions" and do not change it.

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_agenttools.py tests/test_agent_prompts.py tests/test_agent_tools.py tests/test_orchestrator.py
```

Must not: do not drop such files from the list silently; show the escaped name.

Owner decision needed: none.

---

## CLI-3 — a broken policy.toml crashes three commands with a traceback   (medium)

Test: tests/test_open_cli.py::test_providers_check_with_broken_policy_toml_is_a_clean_error (strict xfail;
remove the xfail marker in the same commit)

Checked: scratch.

Root cause: `src/hera/cli.py:299` (`_providers`), `:424` (`_probe`) and `:2607` (`_pair`) call
`load_policy(...)` inside `try/finally` with no `except`. `hera run`, `task continue` and `checks freeze` wrap
the same call in `except Exception`.

Fix: at each of the three places, replace the single line
`policy = load_policy(paths.policy_dir() / "policy.toml")` with:
```python
        try:
            policy = load_policy(paths.policy_dir() / "policy.toml")
        except Exception as e:
            print(f"error: policy.toml: {type(e).__name__}: {e}", file=sys.stderr)
            return 2
```
The surrounding `finally:` still closes the connection. Only these three sites; the others are already inside
an `except Exception`.

Also check: add one test each for `hera probe api X` and `hera pair NAME LINE` with the same broken file if they
can be reached without a network (if not, `providers check` alone is enough; say so in the commit message).

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_cli.py $(ls tests/test_cli*.py) tests/test_pairing.py tests/test_final_review_cli_setup.py
```

Must not: a policy that cannot be loaded must stop the command (exit 2). Never continue with an empty policy.

Owner decision needed: none.

---

## CLI-5 — the config snapshot keeps credentials that are inside a provider URL   (medium)

Test: tests/test_open_cli.py::test_snapshot_does_not_keep_credentials_in_provider_url (strict xfail; remove the
xfail marker in the same commit)

Checked: scratch.

Root cause: `src/hera/config.py:194` `snapshot_dict` copies `p.url` verbatim. `_scrub` only removes mapping
entries whose *name* looks secret; userinfo (`https://user:pass@host`) and query keys (`?api_key=...`) inside
the URL value stay. The snapshot is stored as an artifact, labelled public by default.

Fix: in `config.py`, above `snapshot_dict`:
```python
def _public_url(url: str) -> str:
    """``url`` without userinfo, query or fragment (they can carry credentials)."""
    from urllib.parse import urlsplit, urlunsplit      # parsing only (allowed by the isolation test)
    try:
        u = urlsplit(url)
        host = u.netloc.rpartition("@")[2]
        return urlunsplit((u.scheme, host, u.path, "", ""))
    except ValueError:
        return ""
```
In `snapshot_dict`, change `"url": p.url` to `"url": _public_url(p.url)`. Update the docstring: "provider URLs
are stored without userinfo, query or fragment".

Also check: `grep -n "\.url" src/hera/doctor.py src/hera/cli.py` for places that **print** a provider URL
(`hera providers list`, the doctor report). If one prints `spec.url` in full, use `_public_url` there too.

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_cli.py tests/test_snapshots.py $(ls tests/test_cli*.py) tests/test_doctor.py
```

Must not: do not change the URL the provider actually connects to; only the snapshot and printed copies.

Owner decision needed: none. (Refusing such URLs at load time would break setups that rely on them; not done.)

---

## CLI-6 — `local = "false"` in hera.toml is read as true   (medium)

Test: tests/test_open_cli.py::test_string_false_is_not_read_as_true (strict xfail, 2 cases; remove the xfail
marker in the same commit)

Checked: scratch.

Root cause: `src/hera/config.py:146` `_provider_spec` uses `bool(raw.get("local", False))` and the same for
`send_store_false`. Any non-empty string is true, so a remote provider can be registered as local, which the
gateway treats as never leaving the machine.

Fix: in `config.py`, above `load`:
```python
def _flag(name: str, raw: dict, key: str) -> bool:
    v = raw.get(key, False)
    if not isinstance(v, bool):
        raise ValueError(f"providers.{name}: {key} must be true or false (no quotes)")
    return v
```
In `_provider_spec` use `local=_flag(name, raw, "local")` and
`send_store_false=_flag(name, raw, "send_store_false")`.

Also check: `grep -n "bool(raw\|bool(.*\.get(" src/hera/config.py src/hera/modelhost.py` for other settings
converted with `bool()`. Fix any other one the same way and add a test line for it.

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_cli.py $(grep -l "hera.config\|from hera import.*config" tests/*.py | head -20)
```

Must not: refuse, never guess what a string meant.

Owner decision needed: none.

---

## DOCTOR-1 — a malformed proxy setting crashes `hera doctor`   (medium)

Test: tests/test_open_doctor.py::test_proxy_with_malformed_ipv6_host_does_not_crash_doctor (strict xfail;
remove the xfail marker in the same commit)

Checked: scratch.

Root cause: `src/hera/doctor.py:208` `check_proxy` calls `urllib.parse.urlsplit(proxy)` with no `try`.
`http://[::1` raises `ValueError("Invalid IPv6 URL")`.

Fix: in `check_proxy`, replace
`if proxy and urllib.parse.urlsplit(proxy).scheme.lower() not in ("http", "https"):` with:
```python
    try:
        scheme = urllib.parse.urlsplit(proxy).scheme.lower() if proxy else ""
    except ValueError:
        scheme = ""
    if proxy and scheme not in ("http", "https"):
```

Also check (same bug, found while writing this recipe, **not** in OPEN-BUGS.md):
`src/hera/privacy/gateway.py:84` `remote_proxy_for` has the same unguarded `urlsplit(proxy)`, and it is called
from `Gateway._post` (`:1113`) outside any `try`. With `HERA_HTTPS_PROXY=http://[::1`, every send to a remote
https provider raises `ValueError` out of `Gateway.send()`. Fix it in this commit: wrap that `urlsplit` in
`try/except ValueError: return {}` (the proxy value is ignored, which is what doctor then warns about), and add
a test in `tests/test_gateway.py` that `remote_proxy_for(Destination("p", "https://api.example.com/v1"))`
returns `{}` with that environment value.

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_doctor.py tests/test_doctor.py tests/test_final_review_cli_setup.py tests/test_gateway.py
```

Must not: doctor and the gateway must keep agreeing on which proxy values are used
(`tests/test_final_review_cli_setup.py` checks this).

Owner decision needed: none.

---

## DOCTOR-3 — `hera doctor --report` crashes on a non-UTF-8 environment value   (medium)

Test: tests/test_open_doctor.py::test_report_survives_non_utf8_environment (strict xfail; remove the xfail
marker in the same commit)

Checked: scratch.

Root cause: `src/hera/doctor.py:975` `write_report` writes with strict UTF-8. An environment value with
non-UTF-8 bytes is a lone surrogate in `os.environ`; the write raises `UnicodeEncodeError`, which is a
`ValueError`, so it gets past `run()`'s `except OSError`.

Fix: change the write to
`path.write_text(build_report(checks), encoding="utf-8", errors="backslashreplace")`.

Also check: `run()` prints checks to the terminal; `print` of a surrogate can fail the same way. If
`grep -n "print(" src/hera/doctor.py` shows environment values or paths printed directly, leave them and write
it under "Questions" (terminal encoding is a separate topic).

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_doctor.py tests/test_doctor.py
```

Must not: `redact()` must still run on the report text before it is written.

Owner decision needed: none.

---

## GATEWAY-1 — a cut-off error body makes `Gateway.send()` raise   (medium)

Test: tests/test_open_gateway.py::test_http_error_with_truncated_body_does_not_escape_send (strict xfail;
remove the xfail marker in the same commit)

Checked: scratch.

Root cause: `src/hera/privacy/gateway.py:1118-1119` `Gateway._post`:
`except urllib.error.HTTPError as e: return SendResult(sent=True, status=e.code, body=e.read())`. If `e.read()`
fails (short body, reset, timeout), that exception is raised inside the `except` clause, so the
`except Exception` beside it does not catch it. `send()` calls `_post` outside its own `try`.

Fix: replace those two lines with:
```python
        except urllib.error.HTTPError as e:
            try:
                err_body = e.read()
            except Exception as e2:                      # the error body was cut short or stalled
                return SendResult(sent=False, reason=f"transport error: {type(e2).__name__}",
                                  transport_error=True, may_have_arrived=True)
            return SendResult(sent=True, status=e.code, body=err_body)
```
`may_have_arrived=True` is correct: the server answered, so the request reached it.

Also check: `_post_worker` and `send_tool` in the same file. `grep -n "\.read()" src/hera/privacy/gateway.py`
and confirm every other `.read()` is inside a `try` whose `except Exception` returns a `SendResult`. Fix any
that is not, the same way, with a test.

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_gateway.py tests/test_gateway.py tests/test_gateway_tool.py tests/test_gateway_worker.py tests/test_providers.py
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_network_isolation.py
```

Must not: do not move the translog write; the `sent` row is written before the request on purpose.

Owner decision needed: none.

---

## INFERENCE-2 — a huge integer probability crashes local scoring   (medium)

Test: tests/test_open_inference.py::test_score_reply_huge_int_probability_abstains (strict xfail, 2 cases;
remove the xfail marker in the same commit)

Checked: scratch.

Root cause: `src/hera/inference/adapters/llamacpp.py:70,75` `_masses` calls `math.isfinite(v)` on a JSON int.
An int too large for a float raises `OverflowError`, which escapes `score_reply` (`:146`).

Fix: add near the top of the module:
```python
def _finite(v) -> bool:
    try:
        return math.isfinite(v)
    except OverflowError:                 # a JSON int too large for a float
        return False
```
and in `_masses` replace both `not math.isfinite(v)` with `not _finite(v)`.

Also check: PROVIDERS-1 is the same class in `providers/normalise.py`. `grep -rn "math.isfinite" src/hera` and
for every call whose argument can be a JSON number from a peer or a model, use the same guard (list each one
you changed in the commit message; add a one-line test per site).

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_inference.py tests/test_inference_llamacpp.py tests/test_inference_router.py tests/test_decide_core.py
```

Must not: an unreadable probability means abstain (`no_token_probs`), never a made-up number.

Owner decision needed: none.

---

## LABELS-1 — a repository listed twice silently takes the weaker class   (medium)
## LABELS-2 — a relative repository path depends on where `hera` was started   (medium)

Two commits, same function.

Test: tests/test_open_labels.py::test_duplicate_repo_id_does_not_downgrade_class (LABELS-1) and
::test_relative_repo_path_does_not_depend_on_cwd (LABELS-2) (strict xfail; remove the markers)

Checked: scratch. `tests/test_policy.py` stayed green, so no existing test relies on either behaviour.

Root cause: `src/hera/privacy/policy.py:64` `load_policy`. `repos[repo_id] = ...` lets the last `[[repo]]` entry
with the same id win, so `sensitive` then `public` loads as `public`. And
`Path(str(entry["path"])).expanduser().resolve()` resolves a relative path against the process's working
directory.

Fix: in the loop over `data.get("repo", [])`, replace the line that assigns `repos[repo_id]` with:
```python
        if repo_id in repos:                                   # LABELS-1
            raise ValueError(f"repository id {repo_id!r} is listed twice")
        path = Path(str(entry["path"])).expanduser()           # LABELS-2
        if not path.is_absolute():
            raise ValueError(f"the path of repository {repo_id!r} must be absolute (start with / or ~)")
        repos[repo_id] = (path.resolve(), cls)
```
Add one line to `docs/SETUP-*.md` or wherever `policy.toml` is described (grep `\[\[repo\]\]` in `docs/` and
`config/`): "each id once; paths absolute".

Also check: every caller of `load_policy` must turn a `ValueError` into a clean message. After CLI-3 they all
do. If CLI-3 is not fixed yet, fix CLI-3 first.

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_labels.py tests/test_policy.py tests/test_cli_run.py tests/test_final_review_cli_setup.py
.venv/bin/python -m pytest -q -p no:cacheprovider $(grep -l "load_policy\|policy.toml" tests/*.py)
```

Must not: never resolve a clash by picking one entry. Refuse the file.

Owner decision needed: none blocking. Default chosen: refuse (a duplicate id and a relative path are both
errors). The alternative "stricter class wins" was not chosen because a typo would go unnoticed. Note it under
"Questions".

---

## LEDGER-1 — a call in flight across midnight is missing from the new day's cap   (medium)

Test: tests/test_open_ledger.py::test_call_in_flight_across_midnight_counts_against_the_new_day (strict xfail;
remove the xfail marker in the same commit)

Checked: scratch.

Root cause: `src/hera/ledger.py:195` `Ledger._held_since` counts reservations only when their `at` (reserve
time) is inside the window. A call reserved before midnight and still running is left out of the new day's
total, but its `record()` lands in the new day. Same for the month and the strong-tier share.

Fix: replace `_held_since` with:
```python
    def _held_since(self, since: float, tier: str | None = None) -> float:
        """Recorded spend since `since`, plus EVERY call still in flight whenever it was reserved: its
        record() will land in the current window."""
        spent = self.spent_since(since, tier)
        if not self._reservations:
            return spent
        if tier:
            held = self.conn.execute("SELECT COALESCE(SUM(usd),0) FROM spend_reservations WHERE tier=?",
                                     (tier,)).fetchone()[0]
        else:
            held = self.conn.execute("SELECT COALESCE(SUM(usd),0) FROM spend_reservations").fetchone()[0]
        return spent + held
```
Leave `_held_task` and `_sum` as they are.

Also check: `_sweep_orphans` (`:170`) turns a dead process's reservation into a `model_calls` row stamped with
the reservation's old `at`. That row then counts for the old day only, which is right (the call ended then, or
never ran). Do not change it.

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_ledger.py tests/test_ledger.py tests/test_final_review_store_ledger.py tests/test_providers.py tests/test_orchestrator.py
```

Must not: the change may only make the caps stricter. Never subtract a reservation.

Owner decision needed: none.

---

## ORACLE-1 — an unchanged symlink under `tests/` makes a clean candidate TAMPER   (medium)

Test: tests/test_open_oracle.py::test_symlink_under_protected_path_at_base_makes_clean_candidate_tamper
(strict xfail). **The test is broken in its setup and has to be repaired first** (step 1).

Checked: scratch, with the repaired test. Before the fix the repaired test fails with
`Finding(rule='prepare_deleted', path='tests/link_to_test.py', ...)`, which confirms the bug (the skeptic never
reviewed this one). After the fix it passes; `tests/test_pytest_adapter.py`, `test_audit.py`,
`test_verify_e2e.py`, `test_node_adapter.py`, `test_cheap_oracle.py` and `test_final_review_sandbox_oracle.py`
stayed green.

Root cause: `src/hera/oracle/verify.py:340` builds `base_tree` with `repo.read_tree(base, adapter.is_protected)`,
and `read_tree` (`src/hera/workspace.py:469`) skips symlinks. In `prepare` step 1a
(`src/hera/oracle/adapters/pytest_adapter.py:155-163`, `node_adapter.py:325-334`) every protected path that is
not in `base_tree` is treated as added by the candidate and deleted. A symlink that was already in the base
commit is therefore deleted, reported as `prepare_deleted`, and the audit blocks.

Fix:
1. Repair the test (three edits, no change to what it checks):
   - `_git(src, "commit", "-q", "-m", "fixture link")` becomes
     `_git(src, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "fixture link")`
     (`_git_env()` has no identity, so the commit fails with exit 128 wherever git cannot guess one).
   - `repo = TaskRepo.create("toy", src)` becomes `repo = TaskRepo.create("toy-link", src)` (`make_toy` already
     created the task `toy`, so this raised `FileExistsError`).
   - `freeze(conn, task_id="toy", ...)` becomes `freeze(conn, task_id="toy-link", ...)`.
   Run it with `--runxfail` and confirm it now fails with the `prepare_deleted` finding above. If it fails any
   other way, stop and write what you saw under "Questions".
2. `src/hera/workspace.py`: add next to `read_tree`:
   ```python
   def read_links(self, commit: str, select=None) -> dict[str, str]:
       """Map path -> link target for the symlinks (mode 120000) of ``commit``'s tree."""
       commit = self._require_commit(commit)
       out = self._g(["ls-tree", "-r", "-z", "--full-tree", commit]).stdout
       result: dict[str, str] = {}
       for rec in out.split(b"\0"):
           if not rec:
               continue
           meta, _, rel = rec.partition(b"\t")
           mode, _typ, sha = meta.decode().split(" ")
           path = os.fsdecode(rel)
           if mode == "120000" and (select is None or select(path)):
               result[path] = os.fsdecode(self._g(["cat-file", "blob", sha]).stdout)
       return result
   ```
3. `pytest_adapter.py`: add above `_restore`:
   ```python
   def _same_link(path, target: str | None) -> bool:
       """``path`` is a symlink whose target text is exactly ``target``."""
       if target is None:
           return False
       try:
           return os.readlink(path) == target
       except OSError:
           return False
   ```
4. In **both** adapters' `prepare` (`pytest_adapter.py` and `node_adapter.py`; the node adapter imports helpers
   from `pytest_adapter`, add `_same_link` to that import):
   - signature: add `base_links: dict[str, str] | None = None` after `include_hidden: bool`;
   - after the `base_tree` validation loop add:
     ```python
     base_links = dict(base_links or {})
     for rel in base_links:
         parts = rel.split("/")
         if rel.startswith("/") or any(p in ("", ".", "..") for p in parts) or not self.is_protected(rel) \
                 or rel in base_tree:
             raise ValueError("base_links: contains a path that is not a protected relative path")
     ```
   - in step 1a, inside `if self.is_protected(rel) and rel not in base_tree:` add as the first lines:
     ```python
     if _same_link(full, base_links.get(rel)):
         continue                          # a symlink that is in the base commit, unchanged
     ```
   - after the step 1b loop over `base_tree` add:
     ```python
     for rel, target in sorted(base_links.items()):
         if not _same_link(checkout / rel, target):
             _restore(checkout, rel, b"")              # clears links or files in parent positions
             os.unlink(checkout / rel)
             os.symlink(target, checkout / rel)
             restored.append(rel)
             modified.append(rel)
     ```
5. `src/hera/interfaces.py:55`: add the same optional `base_links` parameter to the `prepare` Protocol.
6. Pass it at every call site (6 in total). In each function that computes `base_tree`, compute
   `base_links = repo.read_links(<same commit>, adapter.is_protected)` on the next line and pass
   `base_links=base_links` to `adapter.prepare(...)`:
   `src/hera/oracle/verify.py` (4 calls, `base_tree` at `:340`), `src/hera/oracle/validation.py:98`,
   `src/hera/dhca/dispatch.py:1119`. Find them with `grep -rn "\.prepare(" src/hera`.
7. Add two tests in `tests/test_pytest_adapter.py`: (a) a candidate that changes the base symlink's target gets
   it restored and reported in `restored` and `modified_protected`; (b) a candidate that adds a new symlink
   under `tests/` still gets it deleted and reported in `deleted`.

Also check: `run_baseline` (`verify.py:56`) runs the base commit's own tests through `project_test_paths`; it
does not call `prepare`, leave it.

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_oracle.py tests/test_pytest_adapter.py tests/test_node_adapter.py tests/test_audit.py tests/test_cheap_oracle.py
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_verify_e2e.py tests/test_node_verify_e2e.py tests/test_final_review_sandbox_oracle.py tests/test_dhca_dispatch.py
```

Must not: this is the tamper check. A symlink is kept **only** when the base commit has a symlink at exactly
that path with exactly that target text. A new link, a changed target, or a link replaced by a file is still
undone and still reported. If any existing tamper test fails, revert and write it under "Questions".

Owner decision needed: none.

---

## ORACLE-2 — a forged pytest summary line with thousands of digits crashes verification   (medium)

Test: tests/test_open_oracle.py::test_pytest_summary_counts_survives_huge_digit_run (strict xfail; remove the
xfail marker in the same commit)

Checked: scratch.

Root cause: `src/hera/oracle/adapters/pytest_adapter.py:419` `_summary_counts` calls `int(n)` on any digit run
in a summary-shaped line. Over 4300 digits Python raises `ValueError`, which nothing catches before `verify`.
Candidate code can print such a line after pytest's own summary.

Fix: above `_COUNT` add `MAX_COUNT_DIGITS = 9`. In `_summary_counts`, in the loop over `_COUNT.findall(...)`:
```python
            for n, word in _COUNT.findall(m.group(1)):
                if len(n) > MAX_COUNT_DIGITS:             # no real run has this many tests: not a summary
                    return None
                counts[word] = counts.get(word, 0) + int(n)
```
Returning `None` means "no usable summary", which callers already handle as an inconsistent run.

Also check: ORACLE-3 is the same class in the node adapter. `grep -n "int(" src/hera/oracle/adapters/*.py
src/hera/oracle/contract*.py` and for every `int()` on text that comes from the sandboxed run's output, add the
same length guard (or confirm a regex already bounds the digits, for example `\d{1,9}`).

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_oracle.py tests/test_pytest_adapter.py tests/test_verify_e2e.py
```

Must not: never skip the forged line and use an earlier one. An unreadable summary is "no summary".

Owner decision needed: none.

---

## ORACLE-3 — a printed `fail 999...` line crashes node verification   (medium)

Test: tests/test_open_oracle.py::test_node_tap_parse_survives_candidate_printed_count_line (strict xfail;
remove the xfail marker in the same commit)

Checked: scratch.

Root cause: `src/hera/oracle/adapters/node_adapter.py:151` `_parse_tap` does
`counts[c.group(1)] = int(c.group(2))` with no length bound. Node's TAP reporter forwards each line a check
child prints as `# <line>`, so candidate code can create a count line with 5000 digits.

Fix: above `_TAP_COUNT` add `MAX_COUNT_DIGITS = 9`, and change
```python
        if c:
            counts[c.group(1)] = int(c.group(2))
```
to
```python
        if c and len(c.group(2)) <= MAX_COUNT_DIGITS:
            counts[c.group(1)] = int(c.group(2))
```
An over-long count line then falls through to the `elif` and is kept as a note, like any other printed line.

Also check: ORACLE-2 (pytest side). Same file: `float(ch.get("time") ...)` in `_evaluate` already catches
`ValueError`.

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_oracle.py tests/test_node_adapter.py tests/test_node_verify_e2e.py
```

Must not: the consistency check between exit code, summary, junit and TAP must stay as strict as it is.

Owner decision needed: none.

---

## ORACLE-4 — deeply nested `describe()` blocks crash node verification   (medium)

Test: tests/test_open_oracle.py::test_node_evaluate_survives_deeply_nested_suites (strict xfail; remove the
xfail marker in the same commit)

Checked: scratch.

Root cause: `src/hera/oracle/adapters/node_adapter.py:182-185` `_evaluate.walk` recurses once per nested
`<testsuite>`. Candidate code can register thousands of nested `describe()` blocks; `RecursionError` escapes
`run()` and `verify()`.

Fix: next to `MAX_COUNT_DIGITS` add `MAX_SUITE_DEPTH = 10_000`. In `_evaluate`, replace the inner function
`walk` with an iterative one that keeps document order, and move the testcase handling into a small helper:
```python
    def note_case(ch: ET.Element, trail: tuple[str, ...]) -> None:
        st, text = _status_of(ch)
        try:
            dur = float(ch.get("time") or 0.0)
        except ValueError:
            dur = 0.0
        cases.setdefault(trail[0] if trail else (ch.get("name") or ""), []).append(
            (trail + (ch.get("name") or "",), st, text, dur))

    def walk(el: ET.Element) -> bool:
        """Document order, no recursion (one <testsuite> per describe() level). False: nested too deep."""
        stack = [(iter(el), ())]
        while stack:
            it, trail = stack[-1]
            for ch in it:
                if ch.tag == "testsuite":
                    if len(stack) >= MAX_SUITE_DEPTH:
                        return False
                    stack.append((iter(ch), trail + (ch.get("name") or "",)))
                    break
                if ch.tag == "testcase":
                    note_case(ch, trail)
            else:
                stack.pop()
        return True
```
and replace the call `walk(root, ())` with:
```python
    if not walk(root):
        return _FileRun(rr)                  # not parsed: handled like a missing junit file
```
The bug's test uses depth 3000 and expects `run.parsed` to be true, so the limit must stay well above that.

Also check: read the rest of `_evaluate` and `_execute` for another recursive walk over the junit tree
(`grep -n "def walk\|def _walk\|recurs" src/hera/oracle/adapters/node_adapter.py`). Convert any you find the
same way.

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_oracle.py tests/test_node_adapter.py tests/test_node_verify_e2e.py
```

Must not: a tree that is too deep is "not parsed" (fails closed), never "passed".

Owner decision needed: none.

---

## ORACLE-5 — the twin search crashes verification on a repository over 64 MB   (medium)

Test: tests/test_open_oracle.py::test_twin_search_on_large_tree_does_not_crash_audit (strict xfail; remove the
xfail marker in the same commit)

Checked: scratch.

Root cause: `src/hera/oracle/audit.py:155`. With a `twin_pattern` (supplied by the implementer's `submit`
call), the audit loads every non-protected file through `repo.read_tree`, whose 64 MB total cap raises
`WorkspaceError`. `verify()` does not catch it, so no verdict is recorded and the task is stuck.

Fix:
1. `src/hera/workspace.py`: add next to `read_tree`:
   ```python
   def blob_sizes(self, commit: str, select=None) -> dict[str, int]:
       """Map path -> size in bytes for the regular files of ``commit``'s tree (no content is read)."""
       commit = self._require_commit(commit)
       out = self._g(["ls-tree", "-r", "-l", "-z", "--full-tree", commit]).stdout
       sizes: dict[str, int] = {}
       for rec in out.split(b"\0"):
           if not rec:
               continue
           meta, _, rel = rec.partition(b"\t")
           mode, _typ, _sha, size = meta.decode().split()
           path = os.fsdecode(rel)
           if mode in ("100644", "100755") and (select is None or select(path)):
               sizes[path] = int(size)
       return sizes
   ```
2. `audit.py`: above `_is_text` add
   ```python
   TWIN_MAX_FILE_BYTES = 8 * 1024 * 1024       # a larger file is flagged twin_unsearched, never read
   TWIN_BATCH_BYTES = 32 * 1024 * 1024         # per read_tree call; under its 64 MB cap
   ```
   and replace the twin-search body (from `tree = repo.read_tree(...)` to the end of its `for` loop) with:
   ```python
        sizes = repo.blob_sizes(commit, lambda p: not adapter.is_protected(p))
        batch: list[str] = []
        held = 0

        def search(paths: list[str]) -> None:
            if not paths:
                return
            want = set(paths)
            tree = repo.read_tree(commit, want.__contains__)
            for path in sorted(tree):
                data = tree[path]
                if needle in data and _is_text(data):
                    n = sum(1 for ln in data.split(b"\n") if needle in ln)
                    flags.append(Finding("twin_remaining", path, f"{n} line(s) still contain the pattern"))
        for path in sorted(sizes):
            if sizes[path] > TWIN_MAX_FILE_BYTES:
                flags.append(Finding("twin_unsearched", path, "too large to search for the pattern"))
                continue
            if held + sizes[path] > TWIN_BATCH_BYTES:
                search(batch)
                batch, held = [], 0
            batch.append(path)
            held += sizes[path]
        search(batch)
   ```
3. `docs/ORACLE.md`, in the audit rule table next to `twin_remaining` (around line 191), add a row:
   `twin_unsearched | flag | with a twin_pattern, a non-protected file over 8 MiB that was not searched`.
4. Add an assertion to the bug's test:
   `assert any(f.rule == "twin_unsearched" and f.path == "data/blob.txt" for f in rep.flags)`.

Also check: `grep -rn "read_tree(" src/hera` for other callers that pass a model- or candidate-sized selection
and do not catch `WorkspaceError`. `verify.py:340` reads protected paths of the **base** commit only; leave it.
List any other caller you are unsure about under "Questions".

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_oracle.py tests/test_audit.py tests/test_workspace.py tests/test_verify_e2e.py
```

Must not: the twin search produces **flags**, not blocks; keep it that way, and never drop a file silently
(every skipped file gets a `twin_unsearched` flag).

Owner decision needed: none blocking. Default chosen: files over 8 MiB are flagged, not searched. Note it under
"Questions".

---

## PROVIDERS-1 — a huge token count throws away a paid reply   (medium)

Test: tests/test_open_providers.py::test_huge_integer_token_count_is_clamped_not_overflow (strict xfail; remove
the xfail marker in the same commit)

Checked: scratch.

Root cause: `src/hera/providers/normalise.py:60` `_num` calls `math.isfinite(v)` on a JSON int. An int too
large for a float raises `OverflowError`, which `openai_usage` / `anthropic_usage` do not catch (they catch
`ValueError`). The reply is then recorded as `unparsed` with zero usage, although it was billed.

Fix: in `_num`, replace
```python
    if isinstance(v, (int, float)) and math.isfinite(v) and v >= 0:
        return min(int(v), _MAX_COUNT)
```
with
```python
    if isinstance(v, int):                       # never through float: a huge int overflows isfinite
        if v < 0:
            raise ValueError
        return min(v, _MAX_COUNT)
    if isinstance(v, float) and math.isfinite(v) and v >= 0:
        return min(int(v), _MAX_COUNT)
```
(The `isinstance(v, bool)` check above it stays first.)

Also check: INFERENCE-2 (same class). PROVIDERS-3 uses raw `int()` on the same fields in `grok.py`.

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_providers.py tests/test_providers.py tests/test_provider_toolcalls.py
```

Must not: a paid call must never be recorded as free. Clamp to `2**53`, as the docstring says.

Owner decision needed: none.

---

## PROVIDERS-3 — odd usage fields from Grok lose a billed reply   (medium)

Test: tests/test_open_providers.py::test_grok_parse_tolerates_malformed_reasoning_tokens (strict xfail; remove
the xfail marker in the same commit)

Checked: scratch.

Root cause: `src/hera/providers/grok.py:39` `GrokProvider._parse` does `int(...)` on raw `reasoning_tokens`,
`prompt_tokens` and `completion_tokens`. A non-numeric string raises `ValueError`, a list or dict `TypeError`;
`complete()` reports `malformed` and the ledger records the billed call as free.

Fix: in `grok.py` add `from .normalise import _num` and, above the class:
```python
def _count(v) -> int:
    """A usage field as a count; 0 when absent or not a count (the shared parser already judged it)."""
    try:
        return _num(v) or 0
    except ValueError:
        return 0
```
In `_parse` replace the three `int(... or 0)` expressions:
```python
            reasoning = _count((details if isinstance(details, dict) else {}).get("reasoning_tokens"))
            if reasoning:
                prompt = _count(u.get("prompt_tokens"))
                completion = _count(u.get("completion_tokens"))
```
Do PROVIDERS-1 first: `_count` relies on the fixed `_num`.

Also check: `grep -n "int(" src/hera/providers/*.py` for other raw `int()` on reply fields; route each through
`_num` the same way.

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_providers.py tests/test_providers.py
```

Must not: when reasoning tokens are readable they must still be added to the billed output.

Owner decision needed: none.

---

## PROVIDERS-4 — deeply nested tool arguments drop every tool call of the turn   (medium)

Test: tests/test_open_providers.py::test_deeply_nested_tool_arguments_become_invalid_call (strict xfail; remove
the xfail marker in the same commit)

Checked: scratch.

Root cause: `src/hera/providers/base.py:123` `make_tool_call` catches only `ValueError` from `json.loads`.
`'[' * 100000` raises `RecursionError`, which escapes `normalise_calls`.

Fix: change that handler to `except (ValueError, RecursionError):`.

Also check: this is the `json.loads` + `RecursionError` class. The other open instances have their own recipes
(DECIDE-2, INFERENCE-3, TOOLPACKS-1). `src/hera/providers/check.py` `_tool_round_trip` only catches
`ProviderError`; after this fix nothing else escapes there.

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_providers.py tests/test_provider_toolcalls.py tests/test_providers.py tests/test_agent_loop.py
```

Must not: the bad call becomes `__invalid__`; the other calls of the turn are kept.

Owner decision needed: none.

---

## PROVIDERS-6 — non-ASCII replies with no usage are billed about 3x too low   (medium)

Test: tests/test_open_providers.py::test_unreported_usage_estimate_counts_utf8_bytes (strict xfail; remove the
xfail marker in the same commit)

Checked: scratch.

Root cause: `src/hera/providers/base.py:329` `BaseProvider.complete`. The no-usage estimate uses
`len(reply.text)` and `len(json.dumps(...))`, which count characters, then divides by 3. The comment and the
pre-call estimate use 3 UTF-8 **bytes** per token.

Fix: replace the three lines that compute `generated` with:
```python
                generated = len(reply.text.encode("utf-8", "replace"))
                if reply.tool_calls:
                    generated += len(json.dumps(list(reply.tool_calls), ensure_ascii=False,
                                                default=str).encode("utf-8", "replace"))
```

Also check: `grep -n "/ 3" src/hera/providers/*.py src/hera/ledger.py` for other estimates built from `len()`
of a `str`. `len(body) / 3` on the next line is already bytes.

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_providers.py tests/test_providers.py tests/test_ledger.py
```

Must not: an estimate may only go up with this change.

Owner decision needed: none.

---

## SCANNERS-1 — base64 with the `=` padding stripped is never decoded   (medium)
## SCANNERS-2 — the base64 layer is decoded as ASCII, so hidden characters split the match   (medium)

Two commits, same function.

Test: tests/test_open_scanners.py::test_unpadded_base64_secret_is_decoded (SCANNERS-1) and
::test_base64_layer_strips_zero_width_like_plain_text (SCANNERS-2) (strict xfail; remove the markers)

Checked: scratch. The seeded corpus test (recall and false-block rate) stayed green.

Root cause: `src/hera/privacy/scanners/secrets.py:94` `_base64_decoded` skips any token whose length is not a
multiple of 4 (`if len(tok) % 4: continue`), and at `:102` decodes with
`raw.decode("ascii", errors="replace")`, turning a UTF-8 zero-width character into `U+FFFD` characters that
`clean()` keeps.

Fix: in `_base64_decoded`:
- SCANNERS-1: replace `if len(tok) % 4: continue` with
  ```python
        body = tok.rstrip("=")
        if len(body) % 4 == 1:                 # never valid base64
            continue
        tok = body + "=" * (-len(body) % 4)    # put the padding back
  ```
- SCANNERS-2: change the last line to `out.append(raw.decode("utf-8", errors="replace"))`.

Also check: `scan_pii` (`pii.py:136`) calls the same helper, so both scanners gain. `_printable_ratio` is
unchanged.

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_scanners.py tests/test_scanners_secrets.py tests/test_scanners_corpus.py tests/test_scanners_pii.py tests/test_scanners_blocking.py
```

Must not: do not lower the 0.8 printable ratio or raise the corpus test's false-block limit.

Owner decision needed: none.

---

## SCANNERS-4 — the generic "secret = value" regex is quadratic   (medium)

Test: tests/test_open_scanners.py::test_generic_assignment_regex_is_not_quadratic (strict xfail; remove the
xfail marker in the same commit)

Checked: scratch. 240 KB of `token` repeated takes about 0.2 s after the fix; the same detections as before on
a set of 15 assignment shapes; corpus test green.

Root cause: `src/hera/privacy/scanners/secrets.py:29` `_ASSIGN`. Every keyword occurrence starts a match whose
`[\w-]*` runs to the end of the word run and then backtracks. `token` repeated 4000 times costs about 1.6 s.

Fix: replace the `_ASSIGN` definition with (Python 3.11+ possessive quantifier `++`):
```python
_ASSIGN = re.compile(
    r"""(?i)(?<![\w-])(?=[\w-]*?(?:password|passwd|secret|token|api[_-]?key))[\w-]++["']?\s*[:=]\s*["']?([^\s"']{8,})""")
```
How it works: a match may only start at the beginning of a word run (`(?<![\w-])`); the lookahead checks once
that the run contains a keyword; `[\w-]++` then takes the whole run and never gives characters back. Group 1 is
still the value, so `_scan_text` does not change.

Do **not** use the simpler form without the lookahead that filters on the keyword in Python afterwards: it
consumes non-keyword assignments such as `note: password = "..."` and misses the secret (this was tried and
the corpus test caught it).

Add a test: `scan_secrets(b"token" * 40000)`, `scan_secrets(b"a-" * 100000 + b"token")` and
`scan_secrets((b"token" + b" " * 50) * 4000)` each finish in under 2 seconds.

Also check: `_ENTROPY_TOKEN`, `_B64_TOKEN` and the `_FORMATS` patterns are single character classes and are
linear. The term scanner's `normalise` loop (`terms.py:32`) repeats a substitution until nothing changes; time
`make_term_scanner([{"term": "projectx", "match": "fuzzy"}])(b"a " * 100000)` and, if it takes over 2 seconds,
write it under "Questions" (do not fix it here).

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_scanners.py tests/test_scanners_secrets.py tests/test_scanners_corpus.py tests/test_scanners_blocking.py tests/test_gateway.py
```

Must not: everything the old regex caught must still be caught. Do not add a length cap that skips scanning.

Owner decision needed: none.

---

## SCANNERS-6 — a deny-list term split by a newline or tab is not matched   (medium)

Test: tests/test_open_scanners.py::test_fuzzy_term_split_by_line_break_or_tab (strict xfail, 3 cases; remove
the xfail marker in the same commit)

Checked: scratch.

Root cause: `src/hera/privacy/scanners/terms.py:26` `_SEP_BETWEEN_LETTERS = (?<=[a-z])[ .\-_]+(?=[a-z])` only
drops space, dot, dash and underscore.

Fix: change the character class to include all whitespace:
```python
_SEP_BETWEEN_LETTERS = re.compile(r"(?<=[a-z])[\s.\-_]+(?=[a-z])")
```
Update the `normalise` docstring: "separators (whitespace, `.`, `-`, `_`) between letters removed".

Also check: `docs/SCANNERS.md` describes fuzzy matching; add "including line breaks and tabs".

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_scanners.py tests/test_scanners_terms.py tests/test_scanners_corpus.py tests/test_scanners_blocking.py
```

Must not: fuzzy matching may only match more.

Owner decision needed: none.

---

## TOOLPACKS-2 — a tool pack can forge a line on the approval screen   (medium)

Test: tests/test_open_toolpacks.py::test_usage_cannot_forge_an_unindented_line_on_the_approval_screen (strict
xfail; remove the xfail marker in the same commit)

Checked: scratch.

Root cause: `src/hera/toolpacks/pack.py:457-458` `render` wraps each model-visible line with
`_wrap("  " + line)`. The prefix argument is empty, so wrapped continuation lines start at column 0 and look
like lines the screen writes itself (`DESTINATION HOST: ...`).

Fix: in `render`, change that line to pass the indent as the prefix:
```python
        out += _wrap("".join(ch if ch.isprintable() else "?" for ch in line), "  ") if line else [""]
```
`_wrap` already uses the prefix for both the first and the following lines.

Also check: every other `_wrap(...)` call in `render` already passes a prefix (`"    "` or `"  "`). Lines built
with `out.append(f"...")` from pack fields (`h.method`, `h.params`, `c.languages`) are short validated values;
leave them.

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_toolpacks.py $(ls tests/test_toolpack*.py)
```

Must not: the screen must still show the full text the model sees, never cut.

Owner decision needed: none.

---

## TOOLPACKS-5 — invisible characters in a tool pack reach the model unseen   (medium)

Test: tests/test_open_toolpacks.py::test_invisible_variation_selectors_do_not_reach_the_model_unseen (strict
xfail; remove the xfail marker in the same commit)

Checked: scratch.

Root cause: `src/hera/toolpacks/pack.py:95-107` `_description` and `_usage` only check `str.isprintable()`.
Variation selectors (`U+FE00-FE0F`, `U+E0100-E01EF`) count as printable but draw nothing, so a pack can hide a
message the model reads and the approver cannot see.

Fix: in `pack.py`, above `_description`:
```python
# Unicode Default_Ignorable_Code_Point (plus U+2800): drawn as nothing, yet some pass str.isprintable()
_INVISIBLE = ((0x00AD, 0x00AD), (0x034F, 0x034F), (0x061C, 0x061C), (0x115F, 0x1160), (0x17B4, 0x17B5),
              (0x180B, 0x180F), (0x200B, 0x200F), (0x202A, 0x202E), (0x2060, 0x206F), (0x2800, 0x2800),
              (0x3164, 0x3164), (0xFE00, 0xFE0F), (0xFEFF, 0xFEFF), (0xFFA0, 0xFFA0), (0xFFF0, 0xFFF8),
              (0x1BCA0, 0x1BCA3), (0x1D173, 0x1D17A), (0xE0000, 0xE0FFF))


def _has_invisible(text: str) -> bool:
    return any(lo <= ord(ch) <= hi for ch in text for lo, hi in _INVISIBLE)
```
In `_description`: `if not v.isprintable() or _has_invisible(v):` (same error message). In `_usage`:
`if not line.isprintable() or _has_invisible(line):` (same error message).

Also check: `grep -n "isprintable" src/hera/toolpacks/*.py`. Parameter names and descriptions that reach
`model_spec` must pass the same check; apply `_has_invisible` wherever `isprintable()` guards model-visible
text. In `render`, also replace such characters with `?` (extend the two
`ch if ch.isprintable() else "?"` expressions to `ch if ch.isprintable() and not _has_invisible(ch) else "?"`)
so a pack stored before this fix is shown honestly.

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_toolpacks.py $(ls tests/test_toolpack*.py)
```

Must not: refuse the pack; never strip the characters silently and import the rest.

Owner decision needed: none.

---

# Part 4: low severity

## AGENTTOOLS-2 — `read_visible_check` tells the model to continue but refuses `start_line`   (low)

Test: tests/test_open_agenttools.py::test_read_visible_check_can_continue_where_it_says (strict xfail; remove
the xfail marker in the same commit)

Checked: scratch.

Root cause: `src/hera/agent/tools.py:785-796` `_read_visible` reuses `_read_text`, which ends a cut result with
`[truncated; continue with start_line=N]`. The tool's argument table (`:411`) and its JSON schema (`:100-103`)
accept only `path`.

Fix (three places in `tools.py`):
1. Argument table: `"read_visible_check": (self._read_visible, {"path": (str, True), "start_line": (int, False)}),`
2. `def _read_visible(self, path: str, start_line: int = 1) -> _R:` and, at its end,
   `return self._read_text(base_real, real, start_line, READ_MAX_LINES)`.
3. JSON schema of `read_visible_check` (the list near line 100): add the property
   `"start_line": {"type": "integer", "description": "first line, 1-based, default 1"}` and change the
   description to `"Read a visible check file (read-only; at most 400 lines and 64 KB per call). Use start_line to continue. A directory path lists its entries."`

Also check: tests that pin the exact tool schema or the system prompt hash
(`grep -ln "read_visible_check" tests/*.py`). If one compares the whole schema, update its expected value in the
same commit and say so in the commit message.

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_agenttools.py tests/test_agent_tools.py tests/test_agent_prompts.py tests/test_agent_loop.py tests/test_provider_toolcalls.py
```

Must not: this tool must still read only inside `visible_checks_dir` (`_locate` stays as it is). Hidden checks
are never reachable.

Owner decision needed: none.

---

## AGENTTOOLS-5 — after a provider error the same failing provider is tried again   (low)

Test: tests/test_open_agenttools.py::test_provider_error_without_alt_escalates (strict xfail; remove the xfail
marker in the same commit)

Checked: scratch. `tests/test_policy_ladder.py` stayed green.

Root cause: `src/hera/agent/policy.py:173-176` `_advance`. `docs/AGENT.md` says a provider error makes "one move
to the next rung (a fresh candidate on default_alt if configured, else escalation)". With no alt and a strong
provider allowed, the `if room:` branch starts a fresh candidate on `caps.impl_key`, the provider that just
failed.

Fix: in `_advance`, replace `if room:` (the one directly above the line `key = ALT if (why in ("overfit", ...`)
with:
```python
    strong_room = caps.strong and st.strong_candidates < limits.max_candidates_per_tier
    if room and not (why == "provider" and not caps.alt and strong_room):
```
The existing strong-tier branch below then runs for that case.

Also check: none.

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_agenttools.py tests/test_policy_ladder.py tests/test_orchestrator.py tests/test_measured_routing.py
```

Must not: with no alt and no strong provider the behaviour stays as it is (one fresh candidate on the same
provider, then stop on the second error).

Owner decision needed: none.

---

## CLI-1 — `hera report --since 0001-01-01` crashes   (low)

Test: tests/test_open_cli.py::test_report_since_out_of_range_date_is_a_clean_error (strict xfail; remove the
xfail marker in the same commit)

Checked: scratch.

Root cause: `src/hera/cli.py:1198` `_report`. `time.mktime` raises `OverflowError` for such dates; only
`ValueError` is caught.

Fix: change that handler to `except (ValueError, OverflowError):`.

Also check: `grep -n "mktime\|strptime\|fromtimestamp" src/hera/cli.py src/hera/report.py`. Any other
conversion of a user-typed date gets the same tuple.

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_cli.py $(ls tests/test_cli*.py tests/test_report*.py 2>/dev/null)
```

Must not: n/a (error handling only).

Owner decision needed: none.

---

## CLI-2 — `hera jobs list --limit <huge>` crashes   (low)

Test: tests/test_open_cli.py::test_jobs_list_huge_limit_is_a_clean_error (strict xfail; remove the xfail marker
in the same commit)

Checked: scratch.

Root cause: `src/hera/cli.py:2671` `_jobs`. `--limit` is only checked for `< 1`; a value over SQLite's 64-bit
range raises `OverflowError` in `conn.execute`.

Fix: replace
```python
    if a.limit < 1:
        print("error: --limit must be at least 1", file=sys.stderr)
```
with
```python
    if not 1 <= a.limit <= 100_000:
        print("error: --limit must be between 1 and 100000", file=sys.stderr)
```

Also check: `grep -n "type=int" src/hera/cli.py`. Three arguments: `--port` (`:2266`), `--limit` (`:2653`),
`--seed` (`:2690`). For `--port` confirm a range check `1..65535` exists where it is used and add one (exit 2)
if not. `--seed` goes to Python's `random`, which takes any int; leave it.

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_cli.py $(ls tests/test_cli*.py) $(grep -l "jobs" tests/test_*cli*.py tests/test_dhca_dispatch.py)
```

Must not: n/a.

Owner decision needed: none.

---

## CLI-4 — a config that loads can still crash the snapshot   (low)

Test: tests/test_open_cli.py::test_snapshot_of_a_loadable_config_with_a_toml_date_does_not_crash (strict xfail;
remove the xfail marker in the same commit)

Checked: scratch.

Root cause: `src/hera/config.py:161` `load` never type-checks `prices.as_of` or `[models]`. An unquoted TOML
date (`as_of = 2026-11-14`) or a `nan` is accepted, and `snapshot_bytes` (`:208`) then raises `TypeError` or
`ValueError`.

Fix: in `config.py`, above `load`:
```python
def _plain(value, where: str) -> None:
    """Refuse a value the snapshot cannot serialise: only text, finite numbers, true/false, lists, tables."""
    import math
    if isinstance(value, dict):
        for k, v in value.items():
            _plain(v, f"{where}.{k}")
    elif isinstance(value, (list, tuple)):
        for v in value:
            _plain(v, where)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{where}: must be a finite number")
    elif not isinstance(value, (str, int, bool)):
        raise ValueError(f"{where}: dates and times must be written in quotes")
```
In `load`, after `prices = raw.get("prices", {})` and the `tiers` lines, add:
```python
    if not isinstance(prices.get("as_of", ""), str):
        raise ValueError("prices.as_of: must be text in quotes, for example \"2026-11-14\"")
    _plain(raw.get("models", {}), "models")
```

Also check: `src/hera/setup_wizard.py` `write_config` writes `as_of`; confirm it writes it in quotes
(`grep -n "as_of" src/hera/setup_wizard.py config/hera.example.toml`). If the example file has an unquoted
date, quote it.

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_cli.py tests/test_snapshots.py tests/test_doctor.py $(grep -l "hera.config\|setup_wizard" tests/*.py | head -20)
```

Must not: n/a.

Owner decision needed: none.

---

## DECIDE-2 — a deeply nested models.lock crashes instead of refusing   (low)

Test: tests/test_open_decide.py::test_load_lock_deep_nesting_is_model_refused (strict xfail; remove the xfail
marker in the same commit)

Checked: scratch.

Root cause: `src/hera/modelpolicy.py:246` `load_lock` catches `(UnicodeDecodeError, ValueError)` from
`json.loads`. Deep nesting raises `RecursionError`.

Fix: change that handler to `except (UnicodeDecodeError, ValueError, RecursionError):`.

Also check: `grep -rn "json.loads" src/hera | wc -l` is large. For this commit only check the files that read a
**file a person or peer can edit**: `modelpolicy.py`, `worker/serve.py`, `worker/server.py` (config and pairing
files), `dhca/pairing.py`. Add `RecursionError` to the `except` next to each `json.loads` there that already
catches `ValueError`, and list them in the commit message.

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_decide.py $(grep -l "modelpolicy" tests/*.py) tests/test_pairing.py tests/test_worker_server.py
```

Must not: an unreadable lock allows nothing (`ModelRefused`).

Owner decision needed: none.

---

## DOCTOR-4 — a commented-out `hera` alias is reported as working   (low)

Test: tests/test_open_doctor.py::test_commented_out_shortcut_is_not_reported_working (strict xfail; remove the
xfail marker in the same commit)

Checked: scratch.

Root cause: `src/hera/doctor.py:496` `_shortcut_rc` accepts any line containing `SETUP_MARK` and the hera path,
including a line that starts with `#`.

Fix: in the `any(...)` on that line, add the comment test:
```python
                if any(SETUP_MARK in line and not line.lstrip().startswith("#")
                       and (spelled in line or _alias_target(line) == target) for line in fh):
```

Also check: the check accepts the alias from any of `.zshrc`, `.bash_profile`, `.bashrc`, whichever shell the
user runs. Leave that; add it to `CLEANUP-LATER.md` as "doctor: check the alias in the rc file of the shell in
use".

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_doctor.py tests/test_doctor.py tests/test_final_review_cli_setup.py tests/test_setup_scripts.py
```

Must not: n/a.

Owner decision needed: none.

---

## DOCTOR-5 — a missing model given as `--model=/path` is reported OK   (low)

Test: tests/test_open_doctor.py::test_raw_command_model_given_as_flag_equals_value_is_checked (strict xfail;
remove the xfail marker in the same commit)

Checked: scratch.

Root cause: `src/hera/doctor.py:699-703` `check_local_model` only looks at a separate `-m` / `--model` token
followed by a value.

Fix: replace
```python
    args = list(settings.command)
    for flag, value in zip(args, args[1:]):
```
with
```python
    args = list(settings.command)
    pairs = list(zip(args, args[1:]))
    pairs += [tuple(a.split("=", 1)) for a in args[1:] if a.startswith(("--model=", "-m="))]
    for flag, value in pairs:
```

Also check: `src/hera/modelpolicy.py` `MODEL_FLAGS` / `_flag_name` already handle `=` forms for the launch
policy; nothing to change there.

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_doctor.py tests/test_doctor.py
```

Must not: n/a.

Owner decision needed: none.

---

## GATEWAY-4 — an `https://` proxy is spoken to in cleartext   (low)

Test: tests/test_open_gateway.py::test_https_proxy_url_is_not_spoken_to_in_cleartext (strict xfail; remove the
xfail marker in the same commit)

Checked: scratch.

Root cause: `src/hera/privacy/gateway.py:93-95` `remote_proxy_for` accepts an `https://` `HERA_HTTPS_PROXY`.
`urllib` never opens TLS to a proxy: it sends the `CONNECT` line and a `Proxy-Authorization` header built from
the proxy URL's user and password over plain TCP.

Fix (refuse the send; do not downgrade silently):
1. In `gateway.py`, above `remote_proxy_for`:
   ```python
   class ProxyUnsupported(ValueError):
       """HERA_HTTPS_PROXY names a proxy this gateway cannot speak to safely."""
   ```
2. In `remote_proxy_for`, replace the last three lines with:
   ```python
       try:
           scheme = urllib.parse.urlsplit(proxy).scheme.lower()
       except ValueError:
           return {}
       if scheme == "https":                 # urllib would speak cleartext to it: refuse, never downgrade
           raise ProxyUnsupported("an https:// proxy is not supported; use an http:// proxy URL")
       if scheme != "http":
           return {}
       return {"https": proxy}
   ```
   (The `try/except ValueError` is the DOCTOR-1 sibling; if DOCTOR-1's commit already added it, keep one copy.)
3. In `Gateway._post`, replace the `build_opener(...)` statement with:
   ```python
           try:
               proxies = remote_proxy_for(dest)
           except ProxyUnsupported:
               return SendResult(sent=False, reason="transport error: ProxyUnsupported",
                                 transport_error=True, may_have_arrived=False)
           opener = urllib.request.build_opener(urllib.request.ProxyHandler(proxies), _NoRedirect)
   ```
4. `src/hera/doctor.py` `check_proxy`: before the `if proxy:` that returns OK, add
   ```python
       if proxy and scheme == "https":
           return Check("proxy", WARN, f"{PROXY_ENV} is an https:// proxy URL, which HERA does not support: "
                        "remote providers will not be reached",
                        f"write the proxy as http://host:port (the connection to the provider inside it is "
                        f"still encrypted), for example `export {PROXY_ENV}=http://host:port`")
   ```
   (`scheme` is the variable DOCTOR-1's fix introduces; do DOCTOR-1 first.)
5. Add a doctor test for the https case next to
   `tests/test_final_review_cli_setup.py::test_proxy_value_the_gateway_ignores_is_a_warning`.

Also check: `grep -rn "remote_proxy_for" src/` shows two users (`gateway.py`, and doctor through `PROXY_ENV`).
No other caller.

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_gateway.py tests/test_gateway.py tests/test_final_review_cli_setup.py tests/test_open_doctor.py tests/test_doctor.py
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_network_isolation.py
```

Must not: do not "fix" it by ignoring the proxy and connecting directly. A user who set a proxy expects traffic
to go through it (README rule 4: when unsure, block).

Owner decision needed: none blocking. Default chosen: refuse the send and have doctor warn. Supporting real TLS
to a proxy is a feature, not part of this fix. Note it under "Questions".

---

## INFERENCE-3 — a deeply nested model-host reply crashes scoring   (low)

Test: tests/test_open_inference.py::test_score_reply_deeply_nested_body_abstains (strict xfail; remove the
xfail marker in the same commit)

Checked: scratch.

Root cause: `src/hera/inference/adapters/llamacpp.py:143` `score_reply` catches
`(ValueError, UnicodeDecodeError)` from `json.loads(body)`; deep nesting raises `RecursionError`.

Fix: change that handler to `except (ValueError, UnicodeDecodeError, RecursionError):`.

Also check: `grep -n "json.loads" src/hera/inference/adapters/*.py src/hera/inference/*.py` and add
`RecursionError` beside each one that parses a model host's reply.

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_inference.py tests/test_inference_llamacpp.py tests/test_inference_openai.py tests/test_inference_router.py
```

Must not: abstain (`no_token_probs`), never guess.

Owner decision needed: none.

---

## LABELS-4 — a tampered log row with a BLOB crashes `hera status`   (low)

Test: tests/test_open_labels.py::test_verify_reports_blob_tamper_instead_of_crashing (strict xfail; remove the
xfail marker in the same commit)

Checked: scratch.

Root cause: `src/hera/privacy/translog.py:73-74` `_verify_snapshot` calls `_digest` (`:16`), which
`json.dumps` raw column values. A `bytes` value raises `TypeError`, so an edit to the log shows up as a crash
and not as "BROKEN at seq N".

Fix: in `_verify_snapshot`, replace
```python
        if row["prev_hash"] != prev or row["this_hash"] != _digest(prev, rec):
            return False, row["seq"]
```
with
```python
        try:
            digest = _digest(prev, rec)
        except (TypeError, ValueError):               # a value json cannot encode (a BLOB): not ours
            return False, row["seq"]
        if row["prev_hash"] != prev or row["this_hash"] != digest:
            return False, row["seq"]
```

Also check: the experiment ledger has its own hash chain (`grep -rn "def verify" src/hera/experiments
src/hera/decisions.py`). If its verify also `json.dumps` raw rows without a `try`, apply the same change and
add the same kind of test.

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_labels.py tests/test_translog.py tests/test_gateway.py
```

Must not: a row that cannot be hashed is "broken", never skipped.

Owner decision needed: none.

---

## PROVIDERS-2 — stripping `<think>` cuts the real answer for some characters   (low)

Test: tests/test_open_providers.py::test_think_strip_with_length_changing_lowercase_keeps_answer (strict xfail;
remove the xfail marker in the same commit)

Checked: scratch.

Root cause: `src/hera/providers/normalise.py:128` and `:138` `_strip_think` take offsets from `text.lower()`
and slice the original text. `İ` (U+0130) lowers to two code points, so the offsets drift.

Fix: add `import re` to `normalise.py` if it is not there, and replace the body of `_strip_think` with a version
that searches the original text:
```python
    seen = False
    for tag in tags:
        open_re = re.compile(re.escape(f"<{tag}>"), re.IGNORECASE)
        close_re = re.compile(re.escape(f"</{tag}>"), re.IGNORECASE)
        while True:
            t = text.lstrip()
            if open_re.match(t):
                m = close_re.search(t)
                seen = True
                if m is None:
                    return "", True
                text = t[m.end():]
                continue
            break
        closes = list(close_re.finditer(text))
        if closes and not open_re.search(text):
            seen = True
            text = text[closes[-1].end():]
    return text.lstrip("\n") if seen else text, seen
```
Keep the docstring.

Also check: `grep -rn "\.lower()\.find\|\.lower()\.index\|\.lower()\.rindex" src/hera` for the same pattern
elsewhere; fix each the same way (search the original with `re.IGNORECASE`).

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_providers.py tests/test_providers.py tests/test_provider_toolcalls.py
```

Must not: n/a.

Owner decision needed: none.

---

## PROVIDERS-5 — a renumbered tool-call id can grow past 64 characters   (low)

Test: tests/test_open_providers.py::test_renumbered_tool_call_id_stays_valid (strict xfail; remove the xfail
marker in the same commit)

Checked: scratch.

Root cause: `src/hera/providers/base.py:112` `make_tool_call` resolves a clash with `cid += "_"` in a loop with
no length bound. The result can fail `_ID_OK` (`[A-Za-z0-9_.:-]{1,64}`), and the next turn's tool-result message
is rejected.

Fix: replace
```python
    while cid in seen:
        cid += "_"
```
with
```python
    n = 0
    while cid in seen:                                   # bounded: the id never grows past 64 characters
        n += 1
        cid = f"call_{index}_{n}"
```

Also check: none.

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_providers.py tests/test_provider_toolcalls.py tests/test_agent_loop.py
```

Must not: ids within one reply must stay unique.

Owner decision needed: none.

---

## SCANNERS-3 — percent-encoded UTF-8 is decoded as Latin-1   (low)

Test: tests/test_open_scanners.py::test_percent_encoded_utf8_zero_width_inside_secret (strict xfail; remove the
xfail marker in the same commit)

Checked: scratch.

Root cause: `src/hera/privacy/scanners/secrets.py:107` `_unescaped` maps each `%XX` (and each `\xXX`) to
`chr(byte)`. `%E2%80%8B` becomes three Latin-1 characters, not a zero-width space that `clean()` strips.

Fix: in `secrets.py`, replace `_unescaped` with:
```python
_PCT_RUN = re.compile(r"(?:%[0-9A-Fa-f]{2})+")
_XESC_RUN = re.compile(r"(?:\\x[0-9A-Fa-f]{2})+")


def _bytes_text(raw: bytes) -> str:
    """UTF-8 when the bytes are UTF-8, else one character per byte (what was done before)."""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("latin-1")


def _unescaped(text: str) -> str:
    text = _PCT_RUN.sub(lambda m: _bytes_text(bytes.fromhex(m.group(0).replace("%", ""))), text)
    text = _UESC.sub(lambda m: chr(int(m.group(1), 16)), text)
    return _XESC_RUN.sub(lambda m: _bytes_text(bytes.fromhex(m.group(0).replace("\\x", ""))), text)
```
Remove `_PCT` and `_XESC` if `grep -n "_PCT\b\|_XESC\b" src/` shows no other user.

Also check: `scan_pii` uses the same helper (`pii.py:138`), so `jos%C3%A9%40gmail.com` is now seen too; add
that as a test in `tests/test_scanners_pii.py` only if it passes without further change.

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_scanners.py tests/test_scanners_secrets.py tests/test_scanners_pii.py tests/test_scanners_corpus.py tests/test_scanners_blocking.py
```

Must not: bytes that are not valid UTF-8 keep the old per-byte decoding, so nothing caught before is lost.

Owner decision needed: none.

---

## TOOLPACKS-1 — a deeply nested pack file crashes `hera tool import`   (low)

Test: tests/test_open_toolpacks.py::test_deeply_nested_toml_is_a_valueerror_not_a_recursionerror and
::test_cli_tool_import_of_deeply_nested_pack_exits_2 (strict xfail, 2 tests; remove both markers in the same
commit)

Checked: scratch.

Root cause: `src/hera/toolpacks/pack.py:349-355` `parse_pack` catches `UnicodeDecodeError` and
`TOMLDecodeError`. A 5000-level nested array makes `tomllib` raise `RecursionError`, which is not a
`ValueError`, so it also gets past the CLI handler at `cli.py:2176-2181`.

Fix: in `parse_pack`, change `except tomllib.TOMLDecodeError:` to
`except (tomllib.TOMLDecodeError, RecursionError):`. The CLI handler needs no change (it catches the
`ValueError` this raises).

Also check: `grep -rn "tomllib.load" src/hera`. `config.load`, `privacy/policy.load_policy` and the summary and
spec importers also parse TOML a person supplies. For each, confirm the CLI caller catches `Exception` (most
do); where it only catches `ValueError`/`OSError`, add `RecursionError`. List them in the commit message.

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_toolpacks.py $(ls tests/test_toolpack*.py)
```

Must not: n/a.

Owner decision needed: none.

---

## TOOLPACKS-3 — `/System/Volumes/Data` passes the readable-path check on macOS   (low)

Test: tests/test_open_toolpacks.py::test_macos_data_volume_root_is_refused_as_a_readable_path (strict xfail;
macOS only, skipped elsewhere; remove the xfail marker in the same commit)

Checked: **unverified** (macOS firmlinks cannot be tried on Linux). Today this is defence in depth only: the
finder confirmed the Seatbelt profile still denies the read.

Root cause: `src/hera/toolpacks/runtime.py:147-183` `readable_path_problem` compares spellings. The data
volume's mount point `/System/Volumes/Data` holds `/Users/<me>` and `HERA_HOME` under firmlinked aliases
(`/System/Volumes/Data/Users/<me>`), so "is the home directory or contains it" never matches.

Diagnostic step first (on the Mac, read-only):
```
.venv/bin/python - <<'EOF'
import os
for p in ("/System", "/System/Volumes", "/System/Volumes/Data", "/System/Volumes/Data/Users"):
    print(p, os.path.exists(p), os.path.realpath(p))
home = os.path.expanduser("~")
alias = "/System/Volumes/Data" + home
print(alias, os.path.exists(alias), os.path.exists(alias) and os.path.samefile(alias, home))
EOF
```
Expected: the last line prints `True True`. If it does not, stop and write the output under "Questions".

Fix: in `readable_path_problem`, directly after the `if path == os.sep:` check, add:
```python
    if sys.platform == "darwin":                      # the data volume holds /Users and HERA_HOME by firmlink
        data = "/System/Volumes/Data"
        if path in ("/System", "/System/Volumes", data):
            return "is or contains the macOS data volume"
        if path.startswith(data + "/"):
            alias = path[len(data):]                  # the same folder as the system spells it
            problem = readable_path_problem(alias, home=home) if os.path.exists(alias) else None
            if problem is not None:
                return problem
```
(`sys` is already imported in `runtime.py`.) The recursive call cannot loop: `alias` no longer starts with the
data prefix.

Also check: `_inside` is used with realpath and on-disk spellings only; no other firmlink root is handled.
`/private/var` vs `/var` are symlinks and are already refused by the "goes through a symlink" rule.

Run (on the Mac):
```
.venv/bin/python -m pytest -q -p no:cacheprovider -rs tests/test_open_toolpacks.py $(ls tests/test_toolpack*.py)
```
`-rs` must not list this test as skipped. On Linux leave the marker and note "needs the Mac run".

Must not: do not relax any existing rule of `readable_path_problem`.

Owner decision needed: none.

---

## TOOLPACKS-4 — `hera tool import` accepts readable paths it should refuse   (low)

Test: tests/test_open_toolpacks.py::test_import_refuses_a_readable_path_that_is_the_root_or_hera_home (strict
xfail; remove the xfail marker in the same commit)

Checked: scratch.

Root cause: `docs/TOOLS.md` section 8 says readable paths are "checked at import and before every call".
`src/hera/toolpacks/store.py:87-119` `import_pack` and the CLI handler at `src/hera/cli.py:2176` never call
`readable_path_problem`.

Fix: in `cli.py`, in the `if a.tlcmd == "import":` block, replace
`h = tps.import_pack(conn, P.load_pack(a.file))` with:
```python
                pack = P.load_pack(a.file)
                if pack.command is not None:
                    from .toolpacks.runtime import readable_path_problem
                    for n, rp in enumerate(pack.command.readable_paths):
                        why = readable_path_problem(rp)
                        if why is not None:
                            raise ValueError(f"command.readable_paths[{n}]: {why}")
                h = tps.import_pack(conn, pack)
```
The existing `except (ValueError, OSError, tps.PackCorrupt)` prints it and returns 2. Do the check in the CLI,
not in `store.import_pack`: `toolpacks/runtime.py` imports `toolpacks/store.py`, so the reverse import would be
circular, and library tests import packs with invented paths.

Also check: `hera tool approve` (`grep -n "tlcmd == \"approve\"" src/hera/cli.py`). If approval does not call
`readable_paths_ok` either, add the same check there (exit 2 with the same message) and a test.

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_open_toolpacks.py $(ls tests/test_toolpack*.py)
```

Must not: the offer-time and call-time checks stay; this adds a third, earlier one.

Owner decision needed: none.

---

# Part 5: blocked on the owner

Do not start either of these until `CODEX-PROGRESS.md` has a section "Owner decisions" with the owner's answer
for that bug. If it has none, skip the bug; when these two are the only ones left, end the progress file with
`BLOCKED: DATASET-1 and PROMO-1 need the owner's decision`.

## DATASET-1 — real runs never record the repository class, so `hera dataset build` exports nothing   (severity not recorded)

Test: tests/test_hunt7_dataset.py::test_real_run_in_a_public_repo_has_a_repo_class (strict xfail; the reason
text has no "OPEN BUG" in it; remove the xfail marker in the same commit)

Checked: scratch, for the recommended default below.

Root cause: `src/hera/dataset.py:122` `_repo_class` and `src/hera/trajectory.py:52` `_repo_class` read the
table `repo_policy`, and nothing in `src/` ever writes it (only tests insert rows). Every real attempt is
skipped as `unlabelled`.

Owner decision needed: **yes.** Which privacy class does dataset export use?
- **Recommended default (from FULL-HANDOVER.md section 3): the stricter of the class at run time and the class
  now (default-deny), and write `repo_policy` at run time from now on.**
- Alternative: the class at run time only.

Fix (only for the recommended default; if the owner chose something else, stop and write a Question):
1. `src/hera/agent/orchestrator.py`, in class `_Run`, above `run`:
   ```python
   def _note_repo_class(self, repo_id: str) -> None:
       """Record the repository's class as of this run in ``repo_policy``. A stored class is only ever
       replaced by a stricter one."""
       from ..artifacts.index import STRICTNESS
       if not repo_id:
           return
       now_cls = self.policy.repo_class(repo_id)
       old = self.conn.execute("SELECT class FROM repo_policy WHERE repo_id=?", (repo_id,)).fetchone()
       ranks = {c.value: n for c, n in STRICTNESS.items()}
       if old is None:
           self.conn.execute("INSERT INTO repo_policy(repo_id, class, set_at) VALUES(?,?,?)",
                             (repo_id, now_cls.value, time.time()))
       elif old[0] not in ranks or ranks[now_cls.value] > ranks[old[0]]:
           self.conn.execute("UPDATE repo_policy SET class=?, set_at=? WHERE repo_id=?",
                             (now_cls.value, time.time(), repo_id))
   ```
2. In `run`, directly before `events = load_events(self.conn, s.task_id)`, add
   `self._note_repo_class(row["repo_id"] or s.repo_id)`.
3. `hera dataset build` (`src/hera/cli.py`, the `dataset` handler near `:1644`): before calling
   `export_dataset`, load the current `policy.toml` and, for every `repo_id` in `repo_policy`, apply the same
   "replace only by a stricter class" rule with today's class (`policy.repo_class(repo_id)`; an id missing from
   the policy is `sensitive` by `Policy.repo_class`). This is the "class now" half. A policy that cannot be
   loaded stops the command with exit 2.
4. `dataset._repo_class` already takes the stricter of the table class and the trajectory's recorded class;
   do not change it.

Also check: with a `repo_policy` row present, `trajectory._repo_class` stops raising, so trajectories of real
runs are now **recorded** locally where they were skipped before. Say this in the commit message and in the
progress file so the owner knows. No schema change is needed (`repo_policy` exists in `store/schema.sql:12`).

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_hunt7_dataset.py tests/test_dataset.py tests/test_dataset_cli.py tests/test_hunt6_trajectory.py tests/test_sessionb_16.py
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_orchestrator.py tests/test_cli_run.py tests/test_never_leaving_labels.py
```

Must not: a class in `repo_policy` is never replaced by a weaker one. An attempt with no class is never
exported.

---

## PROMO-1 — open disputes count as failures in the rollback rate   (severity not recorded)

Test: tests/test_hunt8_promotion.py::test_open_disputes_alone_do_not_trigger_rollback (strict xfail; the reason
text has no "OPEN BUG" in it; remove the xfail marker in the same commit)

Checked: scratch, for the recommended default below (steps 1 and 2).

Root cause: `src/hera/experiments/promotion.py:173` `_rate` counts every verdict that is not `PASS` as a
failure, including `ORACLE_DISPUTED`, which means "unknown until resolved" (`docs/ORACLE.md`).
`rollback_due` (`:177`) therefore rolls back on open disputes alone.

Owner decision needed: **yes.** Do open disputes count as failures?
- **Recommended default (from FULL-HANDOVER.md section 3): leave open disputes out of the rate, and block both
  promotion and rollback while any dispute on the subject is open. A dispute is "unknown", not "fail".**
- Alternative: keep counting them as failures (then delete the test and move the row to "Refuted").

Fix (only for the recommended default):
1. `promotion.py` already has the constant `DISPUTED = "ORACLE_DISPUTED"` (line 17). Use it.
2. In `rollback_due`, directly after the `if len(new) < w or len(prev) < w: return False` lines, add:
   ```python
   if DISPUTED in new[:w] or DISPUTED in prev[-w:]:
       return False                     # unknown until the dispute is resolved: no rollback on it
   ```
   Leave `_rate` as it is; it then never sees a disputed verdict from this function.
3. `rollback_result` (`:190`): add `"open_disputes": sum(1 for v in new[:w] + prev[-w:] if v == DISPUTED)` to
   the returned dict.
4. Promotion needs no change: `decide` already holds on any disputed verdict (rule 5, `promotion.py:144`,
   "an ORACLE_DISPUTED verdict: resolve and re-verify first"). Confirm that line is still there.
5. Update `docs/EXPERIMENTS.md` where the rollback rule is described: "open disputes are neither pass nor
   fail; while one is open in either window there is no rollback (promotion already holds, rule 5)".

Also check: `grep -rn "rollback_due\|rollback_result" src/hera` for callers that pass verdicts and confirm they
pass the raw verdict strings (not pre-filtered).

Run:
```
.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_hunt8_promotion.py tests/test_experiments_promotion.py tests/test_experiments_store.py tests/test_exp_cli.py
```

Must not: a dispute never turns into a pass. Do not drop disputed verdicts from the window and then compare
the shorter list as if it were full.

---

## Appendix: bugs found while writing these recipes (not in OPEN-BUGS.md)

These were seen while reading the code. They have no xfail test yet. Where a recipe above already covers one,
it says so; otherwise add a row to OPEN-BUGS.md with a strict-xfail test before fixing, as for any other bug.

| Ref | Where | What | Covered by |
|---|---|---|---|
| NEW-1 | `src/hera/modelpolicy.py:666` `_python_target` | A value-taking option inside a short-option cluster hides the runtime the same way as DECIDE-1: `python3 -uX dev -mvllm.entrypoints.cli.main serve Qwen/Qwen2` is accepted by `check_command(verify=False)` and `raw_runtime` returns `''`. Confirmed by running it. | DECIDE-1 recipe (fix and test included) |
| NEW-2 | `src/hera/privacy/gateway.py:84` `remote_proxy_for`, called at `:1113` outside any `try` | `HERA_HTTPS_PROXY=http://[::1` makes `urlsplit` raise `ValueError` out of `Gateway.send()` for every remote https destination, after the `sent` row was logged. Confirmed by calling `remote_proxy_for`. | DOCTOR-1 recipe ("Also check") |
| NEW-3 | `tests/test_open_oracle.py` ORACLE-1 test | The test fails in its own setup (git commit with no identity; task `toy` already exists), so it never reached the bug and "xfailed" for the wrong reason. The bug itself is real (confirmed with the repaired test). | ORACLE-1 recipe, step 1 |
| NEW-4 | `tests/test_hunt10_orchestrator.py` ORCH-1 test | `assert seen, "no ledger check ran"` cannot hold once an invalid cap is refused. | ORCH-1 recipe, step 2 |
| NEW-5 | `tests/test_hunt7_dataset.py`, `tests/test_hunt8_promotion.py` | The two owner-decision tests have no "OPEN BUG" in their xfail reason, so the documented `grep -rn "OPEN BUG" tests/` misses them (62 of 64). | Section 0, trap 1. Suggested: prefix both reasons with `OPEN BUG DATASET-1:` / `OPEN BUG PROMO-1:`. |
| NEW-6 | `src/hera/privacy/scanners/secrets.py:21` `huggingface_token` | The pattern `hf_[A-Za-z]{34,}` allows letters only. A token with digits (the corpus generates them) is not reported as `secret:huggingface_token`; it is still blocked as `secret:high_entropy`, so nothing leaks. Low. | not covered; add a row |
| NEW-7 | `src/hera/worker/runtime.py:280-284` | An `OSError` from `materialize` that is not a path error (disk full, I/O error) escapes `_execute` and the job, where a `failed` result is expected. Low. | not covered (ARTIFACTS-5 only maps path errors); add a row |
| NEW-8 | `src/hera/cli.py:1456` | The `if __name__ == "__main__": raise SystemExit(main())` guard sits in the middle of the file, before `_artifact_parser` and every later function is defined, so `python -m hera.cli ...` always dies with `NameError: name '_artifact_parser' is not defined`. The installed `hera` command is not affected. Low. Fix: move the guard to the end of the file. | not covered; add a row |
