# Live-device ledger

Written by Codex, one entry per iteration of docs/dev-notes/CODEX-LIVE-DEVICE-LOOP.md.
No secrets, no pairing line, no keychain item names, no user name in paths (write ~).

## Status

| Check | What | MAC | PC | Last run (date, commit) | Note |
|---|---|---|---|---|---|
| L1 | real-keychain SANDBOX-1 test | NOT-RUN | n/a | | |
| L2 | macOS sandbox tests | PASS | n/a | 2026-12-08, a0cf998 | macOS 26.6.2 (25G83), APFS, normal user; SANDBOX-3 and SANDBOX-4 tests pass |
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
- date: 2026-12-08 (macOS 26.6.2, build 25G83, Darwin arm64)
- branch: work/hw2-mac (work-queue lane for HW2)
- python: 3.12.16 (.venv)
- port 8080: listening on 127.0.0.1, pid 70682; left alone, same pid at the end
- port 11434: nothing listening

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

### 2026-12-08 MAC L2: PASS
- commit before: a0cf998
- command: `.venv/bin/python -m pytest -q -p no:cacheprovider -rs tests/test_sandbox.py tests/test_open_sandbox.py
  tests/test_sessiona_6.py tests/test_sessiona_integrate.py tests/test_final_review_sandbox_oracle.py
  tests/test_toolpacks_need_sandbox.py tests/test_tool_draft_sandboxed.py`, then
  `.venv/bin/python -c "from hera.sandbox import detect_mechanism; print(detect_mechanism())"`
- expected: `sandbox-exec`; no `failed` or `error`; no `needs macOS sandbox-exec` or `no sandbox` skip; the
  SANDBOX-3 and SANDBOX-4 tests passed (both have rows under `## Fixed` in OPEN-BUGS.md).
- got: `sandbox-exec`; `77 passed, 1 skipped`; the one skip is the SANDBOX-1 keychain opt-in.
- classification and why: PASS. Every condition holds. Run as a normal user (uid 501, not root), so
  `test_private_tmp_removed_even_if_child_locks_it` (SANDBOX-3) proves something, and it passed; SANDBOX-4's test
  ran on the case-insensitive APFS disk instead of skipping, and passed.
- change made: none in this entry. Before the run this branch fixed SANDBOX-4 (8dddec0, `src/hera/workspace.py`)
  and TOOLPACKS-3 (a0cf998, `src/hera/toolpacks/runtime.py`) and removed both strict-xfail markers.
- tests run: the L2 files above, `77 passed, 1 skipped`; HW2 Accept (`tests/test_open_sandbox.py
  tests/test_open_toolpacks.py tests/test_workspace*.py tests/test_toolpack*.py`), `210 passed, 1 skipped`;
  isolation set, `56 passed`. Proxy variables unset.
- evidence (at most 30 lines, no secrets):
  ```
  $ sw_vers
  ProductName:            macOS
  ProductVersion:         26.6.2
  BuildVersion:           25G83
  $ uname -sm; id -u
  Darwin arm64
  501
  $ .venv/bin/python -c "from hera.sandbox import detect_mechanism; print(detect_mechanism())"
  sandbox-exec
  $ .venv/bin/python -m pytest -q -p no:cacheprovider -rs <the L2 files>
  SKIPPED [1] tests/test_open_sandbox.py:36: set HERA_TEST_REAL_KEYCHAIN=1 to run (touches the real login keychain)
  77 passed, 1 skipped in 23.37s
  $ .venv/bin/python -m pytest -p no:cacheprovider -v <the three former open-bug tests>
  tests/test_open_sandbox.py::test_private_tmp_removed_even_if_child_locks_it PASSED
  tests/test_open_sandbox.py::test_checkout_never_creates_directories_outside PASSED
  tests/test_open_toolpacks.py::test_macos_data_volume_root_is_refused_as_a_readable_path PASSED
  ```
- next: L1 (work-queue HW1: the SANDBOX-1 fix, then the run with `HERA_TEST_REAL_KEYCHAIN=1` set by the owner).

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
