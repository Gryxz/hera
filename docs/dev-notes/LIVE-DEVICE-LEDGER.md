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
