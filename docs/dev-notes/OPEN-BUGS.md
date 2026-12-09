# Open bugs: found, not yet fixed

Every bug below has a test marked `@pytest.mark.xfail(strict=True, reason="OPEN BUG <ID>: ...")`.
- The suite stays green while the bug exists.
- Once a fix lands, the test XPASSes, and strict mode turns that into a failure. That is the reminder to delete the `xfail` marker.

Find them all with `grep -rn "OPEN BUG" tests/`.

**How to work through this list:**
1. Pick an ID, read its test and the code it names, and fix the code.
2. Remove the marker and run that test file, then every test file that imports the module.
3. Move the entry to "Fixed" at the bottom.

**Rules for fixes:**
- Never weaken a safety or tamper check.
- Never touch `~/.hera`; tests use `tmp_path`.
- Commits use the author `Claude <noreply@anthropic.com>`.

## Found while designing DACP

DACP-F1 and DACP-F2 are design-appendix findings; the third, DACP-F3, was refuted (below the table). DACP-F4,
reproduced in the architect answers (DACP-ARCHITECT-ANSWERS-2026-12-02.md section 10), is fixed by T37 (see
"Fixed").

| ID | Sev | Where | Bug | Reachable from |
|---|---|---|---|---|
| DACP-F1 | medium | `dhca/transfer.py:283-305` `scan_artifact` with `privacy/gate.py:22`; contrast `privacy/control_scan.py:39-49` | A stored artifact that *names* SHA-256 hashes in hex (a `hera-tree/1` manifest, a job spec's `inputs`) is scanned as raw bytes. About 1 random hash in 500 holds a digit run the card or tracking rule reads as personal data (measured: 40 of 20,000 single hashes; 47 of 3,000 eight-member manifests). The finding goes into the artifact's label and the gate then permits nothing remote, so that tree or spec can never be sent to a worker, and no grant overrides it. W4.G solved the same problem for control headers only. Content-derived, so retrying does not help. Test: `tests/test_open_dacp.py::test_member_hash_in_a_tree_manifest_does_not_block_sending`. The fix touches the privacy path and waits for the owner's answer to WORK-QUEUE Q5. | any `Dispatcher.run_job` whose input tree manifest or job spec holds such a hash (`hera verify --worker`) |
| DACP-F2 | low | `worker/runtime.py:300-303` (`put_tree`, `put`), `worker/server.py` (no collection anywhere) | Every job stores its whole workspace tree, stdout and stderr in the worker's `store_root`, and nothing ever removes them: the worker program has no index and no gc. A long-lived worker fills its disk. Test: `tests/test_open_dacp.py::test_a_released_job_leaves_nothing_in_the_worker_store` (after `release`, the 5 objects the job added are all still in `store_root`). The test takes `release` as the point after which a job's products may go; the intended design waits for the owner's answer to WORK-QUEUE Q6, and the test follows that answer. | every job a worker runs |

### Refuted while writing the tests (listed so nobody re-reports them)
- DACP-F3 (`dhca/leases.py:39`, `201-204`; `worker/server.py:131`): "`max_lease_total_ms` (30 min) equals the
  worker's default `max_wall_s` (1800 s), and the total-time expiry also applies in COLLECTING, so a `command` job
  with `wall_s` near 1800 loses its result." Refuted on reachability on 2026-12-08 (WORK-QUEUE C28); no test was
  added.
  - The mechanism is real in the pure lease machine. A lease whose poll said `done` at 1,795 s, and whose result is
    being fetched, expires on the tick at `started + 30 min`. That cap in COLLECTING is documented as intended
    (`leases.py` module docstring and `_collecting`, W4.2 review).
  - No product path sends such a job under the default `LeaseConfig`. The only default-config caller is
    `hera verify --worker` (`dhca/dispatch.py` `run_visible_checks`), and its `wall_s` is a contract check's
    `timeout_s`, at most 120 s (`oracle/contract.py` `MAX_TIMEOUT_S`).
  - DACP never uses the default. `dacp/cli.py` sets `max_lease_total_ms` to the job's `round_deadline_ms`, and a
    `train` job's `wall_s` is that deadline rounded up. The round deadline starts before any lease, so it always
    ends a slot first; a late delivery is dropped by design. The 600 s preflight runs under the same per-job cap. Only
    a preflight that needs nearly the whole cap is lost, and that worker could not deliver a slot within one round,
    because a slot repeats the model load.
  - A direct `Dispatcher.run_job` with a hand-built `command` spec is library use only.
  - WORK-QUEUE Q6 still asks whether `max_lease_total_ms` should exceed `max_wall_s` plus the poll and collect
    windows. That must be settled before any product path sends a `command` job whose `wall_s` comes near 30 minutes
    under the default `LeaseConfig`.

## Workflow hunt, Dec 1 2026: 59 bugs (4 high, 35 medium, 20 low)

**How these were found:**
- 15 areas were hunted, one finder agent each.
- Every finding is proven by a failing test, marked `xfail(strict)` in `tests/test_open_<area>.py`.
- A skeptic agent then tried to refute each one. These are the findings that survived; ORACLE-1 alone is unreviewed.

Where a bug's test is marked macOS-only, it skips on Linux, and **SANDBOX-1's test only runs with `HERA_TEST_REAL_KEYCHAIN=1` set**, because it reads the real login keychain.

| ID | Sev | Where | Bug | Reachable from |
|---|---|---|---|---|
| SANDBOX-1 | high | src/hera/sandbox.py:181 _sbpl_profile ("(allow default)" leaves mach-lookup to securityd open) | Candidate code under sandbox-exec can enumerate the user's login keychain. `security dump-keychain` run inside the sandbox returns the same output as outside it (930 lines in my run), even though reading ~/Library/Keychains directly is denied. securityd reads the keychain on the sandboxed process's behalf, and the profile only blocks shm, mach-register, user-preference-write and the pasteboard. This breaks the documented guarantee of 'no view of ... credentials'. Keychain items whose ACL trusts a system helper (for example git-credential-osxkeychain) are probably readable as secrets too; I did not test that against real user data. Anything read this way can be written into the worktree and committed, or shown to the model. | model output (agent shell/test commands and candidate code run through sandbox.run with mechanism sandbox-exec) |

### Refuted by the skeptics (tests deleted, listed so nobody re-reports them)
- GATEWAY-2: The NO_PROXY bypass is real but harmless: it needs the user's own environment or system settings, and the result is a direct TLS connection to the provider they already approved, so the safety rule (local sends never leave through a proxy) still holds; test deleted.
- GATEWAY-3: It is only reachable through the user's own malformed provider URL in config plus HERA_HTTPS_PROXY, and nothing is transmitted: the error is a loud ValueError from the user's own typo, so it is fail-closed in effect; test deleted. Recorded again as GATEWAY-PROXY-1 (WORK-QUEUE R11).
- LABELS-3: Only the exception type differs: the run, continue, freeze and worker call sites catch Exception, and the providers check/probe/pair call sites that do traceback are already OPEN BUG CLI-3, which shows that even a ValueError from a TOML parse error is not caught there, so changing the type would fix nothing.
- DECIDE-3: calibrate has no callers in src/ and fit_temperature keeps T within [0.05, 20], so only a direct library call with a temperature like 1e-320 gives NaN; the module only promises to refuse NaN inputs, so this is harmless.
- DECIDE-4: A collision needs a NUL inside decision_type, and the only caller in src/ (the orchestrator) uses fixed NUL-free types; with a NUL-free type the NUL-joined bytes are unambiguous, so this is reachable only by calling the library directly.
- DOCTOR-2: check_proxy is designed to mirror the gateway's acceptance rule (test_final_review_cli_setup asserts 'doctor's proxy check agrees with the gateway', and remote_proxy_for checks only the scheme), it never promised to test that the proxy can be reached, and the hostless typo already shows up as a transport error, so this is a wish for stricter validation, not a defect; its test was deleted.
- INFERENCE-1: It is reachable only through the library API: the one network consumer (worker/server.py _plan) already catches RecursionError, and the only product path into Dispatcher.run_job (dhca/dispatch.py run_visible_checks, reached from the CLI) builds the spec locally with a flat argv list, so no real input nests deeply, and when it does the error is harmless because the escaping exception aborts before anything runs.
- INFERENCE-4: CommandAdapter is never built anywhere in src/, so this is reachable only through the library API, and the runtime's ValueError is a loud, fail-closed refusal raised before any command runs (the dhca argv path goes through the worker server, which handles it).

## Work queue item A4, Dec 8 2026: 1 bug (low)

A4 made the teacher-review flake (failure 6 of the 2026-12-03 integration run) happen on demand. Its test is in
`tests/test_open_teacher_review.py`. The bug was in the test, not in HERA. E4 fixed the test's count and kept the
estimate row and the resend (TEACHER-1, see "Fixed").

## Flaky never-leaving-labels test, Dec 8 2026: 1 bug (low)

The second bug hunt traced an intermittent failure of
`tests/test_never_leaving_labels.py::test_verdict_output_is_byte_identical_with_and_without_minting` to the check
durations that `receipt_json` stores. Its test is in `tests/test_open_labels.py`. The bug was in the test, not in
HERA: the test now compares receipt_json without the durations, and `verify` still stores them (LABELS-5, see
"Fixed").

## Workflow hunt 2, Dec 8 2026: DHCA and the task log

Confirmed by the second hunt (its findings 10 and 14), reproduced on `consolidate/20261208b`. Both are fixed (see "Fixed").

## Review of the GC-1 and GC-2 fix, Dec 9 2026: artifact gc

Found by the review of 62d9544 and reproduced in `tests/test_open_gc.py`. GC-4 is fixed (see "Fixed"). GC-5's fix
changes the ARTIFACTS-3 refusal, so it waits for the owner's answer (CODEX-PROGRESS.md, "Questions", GC-5); its test
follows option 2 there.

| ID | Sev | Where | Bug | Reachable from |
|---|---|---|---|---|
| GC-5 | medium | `artifacts/gc.py:93-116` `_members` (`:106`, the ARTIFACTS-3 refusal: an object over `manifest.MAX_MANIFEST_BYTES` whose first 12 bytes are `{"entries":[` raises `GcError`), reached through `_record_outputs` (`:80-90`, a record's tree is a member since 62d9544) | Since 62d9544 an accepted job's output tree and every file in it are roots for as long as its record, and `job_results` is append-only. gc reads each of them as a possible tree manifest, so one object over 64 MiB that starts with `{"entries":[`, either a file of the output tree or the record's tree itself, stops every later `hera artifact gc` and `gc --apply` with `GcError` for good. Before 62d9544 the same object stopped gc only while it was younger than the grace period. Honest path, run end to end in a scratch test (not committed: about 5 minutes): a 64 MiB `data.json` starting with `{"entries":[` in the input tree of a `Dispatcher.run_job` command job stays in the worker's output tree, its bytes are in the local store from the upload, and gc a day later raises `GcError`. Worker paths, by code reading: a worker lists a file of its tree, or the tree itself, among its outputs; the dispatcher accepts each output up to 512 MiB and caps the tree at 64 MiB only when it fetches the tree separately (`dhca/dispatch.py:966`, `:975-990`). The same refusal is reachable without 62d9544 through `dacp_slots.delta_hash`, a ledger root whose bytes a DACP worker writes. GC-4 (stdout and stderr) is the part that needed no decision. Test: `tests/test_open_gc.py::test_a_large_part_of_an_output_tree_that_starts_like_a_manifest_does_not_stop_gc` (`file`, `tree`). | `hera verify --worker NAME` on a repository with such a file, or one result from a remote worker that sends such an object, then `hera artifact gc` more than a day later |

## Fixed

| ID | Commit | Summary |
|---|---|---|
| LABELS-5 | LABELS-5: fix the minting test to compare receipt_json without its check durations | tests/test_never_leaving_labels.py `_outcome` compares each stored receipt_json through `_without_durations`: the text without its "timing" member (each check's wall-clock duration, outside the hashed body) plus the ids of the timed checks. The helper also asserts that the stored text is canonical JSON, so nothing else is left out. Two runs whose check durations differ no longer fail `assert minted == plain`. Everything else in the outcome, the rest of the stored text included, is still compared byte for byte. Test-only fix of a test bug; `verify` still stores the durations. Tests: `tests/test_open_labels.py` (check runs that report different durations; what the comparison leaves out). |
| TEACHER-1 | TEACHER-1: fix the recording test's count to leave out a lost request's charge | tests/test_teacher_review_recording.py test_a_failing_recorder_changes_nothing_about_the_task counts its two runs' model calls with `_model_calls`, which leaves out `<purpose>:transport_error:estimated` rows the way report.py does, so a request lost and resent in either run no longer fails the line-61 count (`7 == 8`, or `8 == 7`). The estimate row and the resend are unchanged, and a call whose usage was estimated, or whose reply was rejected or unparsed, still counts. Test-only fix of a test bug. Tests: `tests/test_open_teacher_review.py` (a loss in the first run, a loss in the second run, what the count leaves out). |
| NATIVE-5 | NATIVE-5: fix the lock wait and the exchange to share one deadline | `privacy/native.py` `Client._request` fixes one end time, the call's timeout from the moment it asks for the client lock: the wait and every round trip (a retry included) come out of it, while starting and configuring the child keep their own bounds and do not count. An `exchange` frame gives the child what is left of the deadline less `REPLY_GRACE_S`, and a request whose deadline has passed by the time it would be written is `NativeGatewayBusy` with nothing sent (a model send: `TOOL_TIMEOUT`). A model send now ends within its deadline plus the reply grace however long it waited for another call, and a `resolve` within `RESOLVE_TIMEOUT_S`. Test: `tests/test_native_bugs.py::test_the_wait_for_a_busy_client_comes_out_of_the_send_deadline` (about 2.5 s, was 4 s), with edge cases beside it. |
| ORACLE-6 | ORACLE-6: fix glob matching to cost one segment match per pair of segments | `oracle/adapters/pytest_adapter.py` `_match_parts` works back from the last pattern segment and keeps the set of path positions from which the rest of the pattern matches, so a glob costs at most one `fnmatchcase` per path segment and pattern segment, however many `**` it holds (it tried every split point for each `**`). What a glob means is unchanged: every path and pattern of up to four segments gives the old matcher's answer. A declared scope of 100 entries at the `submit` limit now takes about 0.1 s against a path 150 directories deep. Test: `tests/test_open_oracle.py::test_a_declared_scope_with_many_double_stars_is_audited_in_bounded_work`, with the equivalence and work-bound cases beside it. |
| PROVIDERS-8 | PROVIDERS-8: fix the under-count by billing what total_tokens counts beyond the prompt | `providers/normalise.py` `openai_usage` raises the output to `total_tokens` less the prompt when the total counts more than the prompt plus the output, as for thought tokens left out of `completion_tokens` with no `reasoning_tokens` item (the gemini dialect's promise); a total that is not a count is still ignored and a huge one is clamped like any count. `GrokProvider._parse` no longer lowers that count when it adds itemised reasoning tokens. Test: `tests/test_open_providers.py::test_thought_tokens_that_only_total_tokens_counts_are_billed` (8 in, 9 visible and 511 thought tokens are billed as 520 out), with edge cases beside it. |
| TASKLOG-1 | TASKLOG-1: fix worker lease events clearing a stalled diagnosis | src/hera/agent/orchestrator.py `fold` clears `stalled` only on the kinds it reads as steps (`_STEPS`: routing, attempt_started, attempt_ended, verified, dispute_filed, dispute_rejected, diagnosis, retry, fresh_candidate, escalate). The DHCA lease and outcome events that `hera verify --worker` files under the task no longer end a stall, and neither do the orchestrator's own notices (`summary_override`, `review_not_recorded`, `decision_not_recorded`, `human_judgement`, as `routing_table_invalid` already did not), so `hera task continue` runs the diagnosis the task stopped on. Tests: `tests/test_open_tasklog.py::test_a_worker_check_after_a_stop_at_the_diagnosis_leaves_the_diagnosis_to_continue` (`diagnosis` right after `continued`, one strong-model call, PASSED) and `::test_no_notice_or_worker_event_ends_a_stalled_diagnosis_but_a_step_does` (every DHCA kind and notice, before or after the stop, leaves the diagnosis to the continuation; a step still ends the stall). |
| DHCA-4 | DHCA-4: fix a job with an empty input file never reaching a worker | src/hera/dhca/transfer.py `_preflight` no longer refuses an empty artifact; every other check still runs before any request. `upload` then sends only `blob/has`: src/hera/worker/server.py `_on_blob_has` stores the empty object when asked about it (a `blob/put` carries at least 1 byte) and answers present. A worker that still answers absent (its store could not write the object) gets "the worker does not hold the empty object", not a resume error. Tests: `tests/test_open_dhca.py::test_a_job_whose_input_tree_holds_an_empty_file_runs_on_the_worker` (ACCEPTED on pc-1, the job saw a 0-byte `__init__.py`) and the three transfer tests after it (only `blob/has` is sent; unscanned, not-allowed, ungranted proprietary and sensitive empty artifacts are still refused with nothing sent; a worker that cannot store it is refused). |
| TOOLPACKS-7 | TOOLPACKS-7: fix readable_path_problem to refuse macOS path aliases | src/hera/toolpacks/runtime.py readable_path_problem refuses, on macOS, `/.vol`, `/.nofollow` and `/.resolve` and every path under them ("uses a macOS path alias"). The check is on the text, letter case ignored, before the path is opened, so it does not depend on how F_GETPATH spells an alias on a given macOS version. docs/TOOLS.md section 8 lists the data-volume and alias refusals. Tests: `tests/test_open_toolpacks.py::test_macos_path_alias_roots_are_refused_as_readable_paths` (the three roots, and `hera tool import` of each exits 2), plus the home directory and HERA_HOME spelled through each alias, refused by this rule. Run on the Mac (macOS 26.6.2). |
| SANDBOX-5 | SANDBOX-5: fix the Seatbelt profile to deny reads of the unified log | src/hera/sandbox.py `_sbpl_profile` denies `file-read-data` under `/private/var/db/diagnostics` and `/private/var/db/uuidtext` (`_UNIFIED_LOG`) after every read allow and before the deny list, so no `read_only` or `writable` path lifts it. Nothing a child legitimately runs reads them: a process logs through logd over mach. Python with ssl, sqlite3, multiprocessing and zoneinfo, pytest, git and date ran as before, and the time zone data in `/private/var/db/timezone` stays readable. Tests: `tests/test_open_sandbox.py::test_sandboxed_code_cannot_read_the_unified_log` (all 8 DENIED now), plus the same with `read_only` `/private/var/db` (`/etc/localtime` still READ) and the rule's place in the generated profile (every platform). Run on the Mac (macOS 26.6.2) as an admin-group user. |
| WORKSPACE-2 | WORKSPACE-2: fix _rm_tree to open locked folders and remove the tree again | src/hera/workspace.py `_rm_tree` no longer passes an `onerror` to `shutil.rmtree`, so nothing calls `os.open(p)` without flags. It removes the tree with errors ignored; if the tree is still there, it adds owner rwx to `path`, the folder holding it and each folder before `os.walk` enters it (`_open_dir`: real directories only, checked with lstat), as `sandbox._remove_private` does, and removes the tree again. Tests: `tests/test_open_workspace.py`, the WORKSPACE-2 tests (a locked inner folder and a locked top, for `_rm_tree` and `contract_runner._force_rm`; `verify()` on a candidate that locks a folder in each of its 3 checkouts now gives PASS and leaves `verify/` empty), plus locked folders at three depths with a link among them, and the folder holding the tree opened when removing the tree needs it, as the old `onerror` did. |
| WORKSPACE-1 | WORKSPACE-1: fix _rm_tree so it never chmods through a link in the tree | src/hera/workspace.py `_rm_tree`'s onerror adds owner rwx only to real directories (`_open_dir`, checked with lstat, so never through a symlink): the folder holding the entry it could not remove, and the entry when it is a folder. It never chmods a file or a link: removing one needs only its folder, and a chmod of a symlink, or of a hard link, changes a file outside the tree. Tests: `tests/test_open_workspace.py`, the unit and end-to-end WORKSPACE-1 tests (a planted link to a file and one to a folder, for `_rm_tree` and `contract_runner._force_rm`, and `verify()` then `cleanup_verification`), plus a hard link to a file outside and a symlink given as the tree. |
| GC-4 | GC-4: keep an output record's stdout and stderr as byte streams, never read as trees | src/hera/artifacts/gc.py `_members` returns a command output record's tree as a member, read like any other, and its stdout and stderr as leaves: kept as long as the record is, never read as possible tree manifests, since docs/INFERENCE.md section 5 names them byte streams and no reader loads them as trees. So an accepted stdout or stderr over 64 MiB that starts with `{"entries":[` no longer makes `gc.plan` or `gc.apply` raise `GcError` once it is older than the grace period. `_closure` reads every root or member once, even one it first reached as a leaf, and the plan records its leaves, so `apply` still reads a leaf that became pinned or referenced, or was written again, after the plan. The ARTIFACTS-3 refusal is unchanged for roots, tree members, a record's tree and objects younger than the grace period. Tests: the GC-4 tests in `tests/test_open_gc.py`. |
| GC-3 | GC-3: skip an object file removed between gc's listing and its lstat | src/hera/artifacts/gc.py `_objects` skips an object file that is gone by the time it is stat'ed (a `hera artifact gc --apply` in another process removed it), as ARTIFACTS-6 does for temporary files, so `gc.plan`, the fresh scan in `gc.apply`, `hera artifact gc [--apply]` and `hera artifact verify --all` no longer stop with a traceback. An indexed object whose file went that way is still planned as a stale row and still reported `missing` by `verify --all`. Tests: the GC-3 tests in `tests/test_open_gc.py`. |
| GC-2 | GC-1, GC-2: keep what an accepted job's output record names during gc | src/hera/artifacts/gc.py `_members` counts a command output record (docs/INFERENCE.md section 5: the accepted job result that `job_results.output_manifest_hash` holds) as a manifest whose members are its stdout, stderr and tree (`_record_outputs`), so a job's outputs and the files of its output tree stay roots as long as its record does, as `tests/test_dhca_scheduler.py::test_gc_apply_keeps_a_job_result_manifest_and_its_members` already required. The apply re-check sees a result accepted after the plan the same way. Only JSON with exactly the record's six keys is read as a record. Test: `tests/test_open_gc.py::test_gc_keeps_everything_an_accepted_job_record_names`. |
| GC-1 | GC-1, GC-2: keep what an accepted job's output record names during gc | Fixed by the GC-2 change: an accepted lease's output tree stays rooted through its record, so after a crash, an offline `hera artifact gc --apply` and a resume, the round screens both honest deliveries and commits, and an accepted lease whose slot was not yet DELIVERED is read back instead of being dropped as failed. Tests: `tests/test_open_gc.py::test_an_offline_gc_keeps_the_delivered_outputs_of_an_unfinished_round` and `::test_an_offline_gc_keeps_the_output_tree_of_an_accepted_lease_whose_slot_is_not_delivered`. |
| TOOLPACKS-3 | TOOLPACKS-3: Refuse the macOS data volume and its ancestors as readable paths | src/hera/toolpacks/runtime.py readable_path_problem refuses `/System`, `/System/Volumes` and `/System/Volumes/Data` on macOS ("is or contains the macOS data volume"), and checks a path under `/System/Volumes/Data` again under the spelling the system uses for the same folder. On macOS 26.6.2 F_GETPATH already gives the firmlinked spelling (`/Users/...`) for paths under the data volume, so those were refused by the letter-case rule; only the three ancestors passed. Test: `tests/test_open_toolpacks.py::test_macos_data_volume_root_is_refused_as_a_readable_path`, run on the Mac. |
| SANDBOX-4 | SANDBOX-4: Build checkout folders one level at a time, never through a symlink | src/hera/workspace.py TaskRepo._materialize creates each parent folder with `os.mkdir`, one level at a time, and an existing entry must `lstat` as a real folder, so a committed symlink that a later path matches by letter case (APFS) is refused before anything is created outside the checkout or written through it; submodule folders get the same check. Test: `tests/test_open_sandbox.py::test_checkout_never_creates_directories_outside`, run on the Mac (APFS, case-insensitive). |
| DACP-F4 | C21: T37 no-alias rule | A tensor file the coordinator derives from worker data takes a fresh salt instead of becoming a byte-identical indexed object, an unchanged state or momentum reuses the predecessor's file, and each job writes its own genesis objects, so a negating delta no longer adds worker ancestry to the genesis label. Labels are never repaired: a job created before the fix whose genesis label was poisoned stays refused at preflight. Test: `tests/test_open_dacp.py::test_negating_delta_cannot_poison_genesis_lineage`. |
| SCANNERS-7 | D8 | Inspect at most 19 digit groups per window without copying the remaining list. |
| PROVIDERS-7 | D9 | Include cached input in the provider diagnostic. |
| TOOLPACKS-6 | D10 | Persist both kinds of command output truncation in tool-use records. |
| ARTIFACTS-6 | D11 | Skip temporary paths removed after the planning directory scan. |
| CLI-7 | D12 | Return a command error when HTML report output cannot be written. |
| DACP-1 | D13 | Enforce the existing HDT byte cap before assembling tensor data. |
| UI-1 | D14 | Read the same pinned rollback head in DACP summaries and details. |
| GATEWAY-PROXY-1 | R12 | A model URL that `urlsplit` rejects ends as `transport error: ValueError` (`may_have_arrived` False) beside its "sent" row, under every `HERA_GATEWAY` mode and with or without `HERA_HTTPS_PROXY`: `_post` builds the urllib `Request` and runs `remote_proxy_for` inside one `except ValueError`. |
| NATIVE-1 | R14 | A model URL with a tab, CR or LF gets the Python transport's result through the child too: `NativeTransport._post` reads the URL as urllib does (`_urllib_refusal`: `unwrap`, fragment dropped, `_splittype`, `_splithost`) and, where urllib refuses it before connecting (`InvalidURL`, `ValueError`, `URLError`), returns that transport error with `may_have_arrived` True before any frame is sent. URLs urllib sends are sent as before. |
| NATIVE-2 | R16 | A send can no longer be held without limit by the native transport: `_Child.write` writes on a helper thread and gives up after the call's timeout, killing a child that does not read its stdin (`transport error: NativeGatewayError`, `may_have_arrived` False unless the frame was fully written), and `_once` bounds the write and the read together. `Client._request` waits for the lock no longer than the call's timeout (`NativeGatewayBusy`, a `TimeoutError`); a model send then ends with `TOOL_TIMEOUT` and nothing sent. The wait and the exchange each still had the whole timeout, so a send could take up to twice its deadline plus the reply grace; NATIVE-5 makes them share one. |
| NATIVE-3 | R18 | A `hera-gateway` child that fails one `hello` (it would not start, crashed, hung past `HELLO_TIMEOUT_S` or broke the protocol) is started again by the next `select` or `describe`, so a later `Gateway` in the process uses it: `shared_client` keeps in `_REFUSED` only `NativeGatewayRefused`, a binary refused for what its answer to `hello` says it is (a `hello_ok` of another protocol, `fatal` `unsupported_proto`, or a test build nobody allowed), and never starts that one again. Under `HERA_GATEWAY=rust` a binary that cannot be used still refuses every send, never the Python transport. |
| DATASET-1 | B1: persist the stricter repository class for dataset export | Runs record the class for local trajectory recording, and dataset builds enforce the stricter of the stored and current class. |
| PROMO-1 | B2: hold rule-based rollback while a live verdict is disputed | Either rollback window can block the comparison, and the evidence reports open disputes without treating them as failures. |
| NEW-8 | B3: initialise all commands before running the CLI module | `python -m hera.cli` now loads every command parser before calling `main`. |
| SCANNERS-5 | Fix SCANNERS-5: card number followed by expiry/CVV is now matched by digit-group windows | src/hera/privacy/scanners/pii.py:68 _CARD / _has_card |
| ARTIFACTS-3 | Fix ARTIFACTS-3: refuse trees with a manifest over the limit at put time; gc fails closed on an oversize manifest | src/hera/artifacts/manifest.py:139 put_tree / src/hera/artifacts/gc.py:65 _members |
| DECIDE-1 | Fix DECIDE-1: parse interpreter options with values (--check-hash-based-pycs, clustered -uX) so the runtime is found | src/hera/modelpolicy.py:666 _python_target (used by _program / check_command / raw_runtime / escape_hatch) |
| DHCA-1 | Fix DHCA-1: map the worker's epoch-0 unknown_job reply to the lease's epoch in poll and fetch | src/hera/dhca/dispatch.py:791 Dispatcher._poll (also :829 Dispatcher._fetch), together with src/hera/dhca/leases.py:226 coordinator_step |
| DHCA-2 | Fix DHCA-2: cap output sizes (record 64 KiB, object 512 MiB, total 2 GiB) before any download | src/hera/dhca/dispatch.py:860-912 Dispatcher._verify |
| DHCA-3 | Fix DHCA-3: do not count held leases older than the orphan window as in flight (dispatcher snapshot only) | src/hera/dhca/scheduler.py:554 in_flight_counts (used by dispatch.py:672 Dispatcher._snapshot; checked at scheduler.py:384 _view) |
| SANDBOX-2 | Fix SANDBOX-2: refuse out-of-range rlimits in the parent before fork instead of failing in preexec_fn | src/hera/sandbox.py:295-310 _make_preexec.setl / apply (RLIMIT_FSIZE = max_file_mb*1024*1024) |
| ARTIFACTS-1 | Fix ARTIFACTS-1: gc apply re-checks tree membership of roots created since plan | src/hera/artifacts/gc.py:122 _still_unrooted (called from apply:159) |
| ARTIFACTS-2 | Fix ARTIFACTS-2: gc apply skips temp/.part files whose mtime is fresh again | src/hera/artifacts/gc.py:182-189 apply (temp branch) |
| ARTIFACTS-4 | Fix ARTIFACTS-4: directory keys use the same fold as file keys in _check_set | src/hera/artifacts/manifest.py:50-65 _check_set |
| ARTIFACTS-5 | Fix ARTIFACTS-5: materialize turns path-related OSErrors into TreeError after cleanup | src/hera/artifacts/manifest.py:28 check_path / :244 _copy_member (materialize) |
| LOOP-1 | Fix LOOP-1: do not resend a billed refusal/content_filter/truncated reply | A billed `ReplyRejected` (refusal, content_filter or truncated, `had_reply=True`) is retried and billed twice. |
| ORCH-1 | Fix ORCH-1: validate max_usd at the top of continue_ (resumed branch too); replace the self-contradicting test | A resumed continuation skips the `max_usd` check. 0.0 installs a cap of zero; nan and -1 raise ValueError instead of `ContinueRefused`. |
| ORCH-2 | Fix ORCH-2: refuse resuming a task under a different repo_id | An existing task can be resumed with a different `repo_id` (for example a public one), so the wrong privacy label is used. Library API only. |
| CLI-3 | Fix CLI-3: load_policy failures in providers check, probe api and pair are a clean exit-2 error (tests: providers check, probe api; pair needs a network handshake) | src/hera/cli.py:299 _providers (also :424 _probe, :2607 _pair) |
| CLI-5 | Fix CLI-5: config snapshot stores provider URLs without userinfo, query or fragment | src/hera/config.py:194 snapshot_dict |
| CLI-6 | Fix CLI-6: provider local/send_store_false must be real booleans; a string is refused | src/hera/config.py:146 _provider_spec |
| DOCTOR-1 | Fix DOCTOR-1: malformed HERA_HTTPS_PROXY no longer crashes doctor or Gateway (remote_proxy_for ignores it) | src/hera/doctor.py:208 check_proxy |
| DOCTOR-3 | Fix DOCTOR-3: write the doctor report with backslashreplace so a non-UTF-8 environment value cannot crash it | src/hera/doctor.py:975 write_report (via build_report env_lines / paths) |
| GATEWAY-1 | Fix GATEWAY-1: an HTTP error body that is cut short returns a transport-error SendResult instead of raising | src/hera/privacy/gateway.py:1118-1119 Gateway._post |
| INFERENCE-2 | Fix INFERENCE-2: huge JSON ints in llama.cpp probabilities abstain instead of OverflowError (also worker/serve._is_number) | src/hera/inference/adapters/llamacpp.py:70,75 _masses (via score_reply:146 / LlamaCppAdapter.score:236) |
| LABELS-1 | Fix LABELS-1: a repo id listed twice in policy.toml is refused instead of the last entry winning | src/hera/privacy/policy.py:64 load_policy |
| LABELS-2 | Fix LABELS-2: a relative repo path in policy.toml is refused (no longer resolved against the working directory) | src/hera/privacy/policy.py:64 load_policy |
| LEDGER-1 | Fix LEDGER-1: in-flight reservations count against the current window whenever they were reserved | src/hera/ledger.py:195 Ledger._held_since (called from Ledger.check at lines 230 and 234; reservations stamped at= reserve time in Ledger.reserve at line 154) |
| ORACLE-1 | Fix ORACLE-1: keep an unchanged base symlink under a protected path; restore a changed one; repaired the test setup | oracle audit (protected-path check) |
| ORACLE-2 | Fix ORACLE-2: a pytest summary line with an over-long count is no summary (no int() on thousands of digits) | src/hera/oracle/adapters/pytest_adapter.py:419 _summary_counts (called from _parse and _parse_project) |
| ORACLE-3 | Fix ORACLE-3: ignore an over-long TAP count line instead of int() on it | src/hera/oracle/adapters/node_adapter.py:151 _parse_tap |
| ORACLE-4 | Fix ORACLE-4: walk the junit tree iteratively; too-deep nesting is not parsed (fails closed) | src/hera/oracle/adapters/node_adapter.py:182-185 _evaluate.walk |
| ORACLE-5 | Fix ORACLE-5: twin search reads in bounded batches; files over 8 MiB are flagged twin_unsearched | src/hera/oracle/audit.py:155 audit (twin search) |
| PROVIDERS-1 | Fix PROVIDERS-1: token counts that are ints never go through float, so a huge int clamps instead of OverflowError | src/hera/providers/normalise.py:60 _num (used by openai_usage / anthropic_usage) |
| PROVIDERS-3 | Fix PROVIDERS-3: Grok usage fields go through the shared count parser; odd values no longer lose a billed reply | src/hera/providers/grok.py:39 GrokProvider._parse |
| PROVIDERS-4 | Fix PROVIDERS-4: deeply nested tool arguments become an __invalid__ call (RecursionError caught) | src/hera/providers/base.py:123 make_tool_call (via normalise.normalise_calls) |
| PROVIDERS-6 | Fix PROVIDERS-6: no-usage output estimate counts UTF-8 bytes, not characters | src/hera/providers/base.py:329 BaseProvider.complete (no-usage estimate) |
| SCANNERS-1 | Fix SCANNERS-1: decode base64 tokens whose = padding was stripped | src/hera/privacy/scanners/secrets.py:94 _base64_decoded |
| SCANNERS-2 | Fix SCANNERS-2: decode the base64 layer as UTF-8 so hidden characters are stripped like in plain text | src/hera/privacy/scanners/secrets.py:102 _base64_decoded |
| SCANNERS-4 | Fix SCANNERS-4: generic secret-assignment regex is linear (possessive word run, keyword lookahead) | src/hera/privacy/scanners/secrets.py:29 _ASSIGN (used in _scan_text) |
| SCANNERS-6 | Fix SCANNERS-6: fuzzy deny-list matching ignores any whitespace between letters | src/hera/privacy/scanners/terms.py:26 _SEP_BETWEEN_LETTERS / normalise |
| TOOLPACKS-2 | Fix TOOLPACKS-2: wrapped model-visible lines on the approval screen keep their indent | src/hera/toolpacks/pack.py:445-447 _wrap / 457-458 render |
| TOOLPACKS-5 | Fix TOOLPACKS-5: refuse invisible (default-ignorable) characters in pack description/usage; show them as ? on the approval screen | src/hera/toolpacks/pack.py:95-107 _description/_usage (and render 458) |
| AGENTTOOLS-1 | Fix AGENTTOOLS-1: read_file budget counts the bytes actually sent (U+FFFD is 3 bytes), so no lines are skipped | src/hera/agent/tools.py:620-626 ToolBox._read_text |
| AGENTTOOLS-4 | Fix AGENTTOOLS-3+4: escape file names in the initial prompt, list_files and search (one shared fix) | src/hera/agent/prompts.py:83-84 initial_messages |
| AGENTTOOLS-3 | Fix AGENTTOOLS-3: (with AGENTTOOLS-4) escape repository file names on one prompt line; also list_files and search output | src/hera/agent/prompts.py:95 initial_messages |
| AGENTTOOLS-2 | Fix AGENTTOOLS-2: read_visible_check accepts start_line so its continue hint works (updated the pinned request payload hashes in test_agent_loop, which include the tool schema) | src/hera/agent/tools.py:785-796 ToolBox._read_visible (schema at line 411) |
| AGENTTOOLS-5 | Fix AGENTTOOLS-5: after a provider error with no alt provider, escalate to strong instead of retrying the failed provider | src/hera/agent/policy.py:173-176 _advance (from decide, provider_error branch at line 205) |
| CLI-1 | Fix CLI-1: hera report --since catches OverflowError from mktime (the test already XPASSed on this Linux/3.13 box; marker removed) | src/hera/cli.py:1198 _report |
| CLI-2 | Fix CLI-2: jobs list --limit is bounded to 1..100000 | src/hera/cli.py:2671 _jobs |
| CLI-4 | Fix CLI-4: config.load refuses unquoted dates, nan and other non-serialisable values in prices.as_of and [models] | src/hera/config.py:161 load / :208 snapshot_bytes |
| DECIDE-2 | Fix DECIDE-2: a deeply nested models.lock is refused (RecursionError caught); other file/peer json.loads sites already catch it | src/hera/modelpolicy.py:246 load_lock |
| DOCTOR-4 | Fix DOCTOR-4: a commented-out hera alias line is not a working shortcut | src/hera/doctor.py:496 _shortcut_rc (used by check_install) |
| DOCTOR-5 | Fix DOCTOR-5: doctor checks a missing model given as --model=/path or -m=/path | src/hera/doctor.py:699-703 check_local_model |
| GATEWAY-4 | Fix GATEWAY-4: refuse sends through an https:// HERA_HTTPS_PROXY (urllib would speak cleartext to it); doctor warns | src/hera/privacy/gateway.py:93-95 remote_proxy_for |
| INFERENCE-3 | Fix INFERENCE-3: a deeply nested model-host reply makes score abstain (RecursionError caught) | src/hera/inference/adapters/llamacpp.py:143 score_reply |
| LABELS-4 | Fix LABELS-4: a log row with a BLOB is reported as a broken chain, not a crash | src/hera/privacy/translog.py:73-74 _verify_snapshot (via _digest line 16) |
| PROVIDERS-2 | Fix PROVIDERS-2: strip think tags by searching the original text (no offsets from a lower-cased copy) | src/hera/providers/normalise.py:128 and :138 _strip_think |
| PROVIDERS-5 | Fix PROVIDERS-5: renumbered tool-call ids are bounded (call_<index>_<n>) | src/hera/providers/base.py:112 make_tool_call (id dedupe) |
| SCANNERS-3 | Fix SCANNERS-3: percent/hex escape runs decode as UTF-8 (fall back to per byte) | src/hera/privacy/scanners/secrets.py:107 _unescaped |
| TOOLPACKS-1 | Fix TOOLPACKS-1: a deeply nested pack TOML is a ValueError (RecursionError caught); same for SUMMARY.toml; other tomllib callers already catch Exception | src/hera/toolpacks/pack.py:349-355 parse_pack (also cli.py:2176-2181 _tool import handler) |
| TOOLPACKS-4 | Fix TOOLPACKS-4: hera tool import and approve refuse readable paths that readable_path_problem rejects (no separate approve test added) | src/hera/toolpacks/store.py:87-119 import_pack (and cli.py:2176 _tool import) |
| SANDBOX-3 | Fix SANDBOX-3: open up directories the child locked before removing a run's private temp dir | src/hera/sandbox.py:656 run (finally), now via _remove_private:347 (the _open_up approach of worker/runtime.py) |

The AGENTTOOLS-5 integration test follow-up is complete. On 2026-12-02 the owner confirmed automatic escalation
through the existing checks when no alternate is configured. The continuation tests now reach a genuine stop
by failing both default providers, and a separate regression test covers automatic escalation.
Commit subject: `AGENTTOOLS-5: Cover automatic escalation and provider-error continuation`.

## Left open (not fixed in this pass)

- SANDBOX-1: left for owner/Mac (macOS-only).
- DATASET-1 and PROMO-1 were approved 2026-12-02. Both fixes are listed above.
