# Rust session handover (2026-12-03)

> **This session ended on 2026-12-03.** Its remaining items moved to [WORK-QUEUE.md](WORK-QUEUE.md) (sections R, P, HW, W and Questions); Alex owns them.

This replaces the 2026-12-02 handover. The session that imported the bundle (`hera-rust-2026-12.bundle`) ran seven
tickets on Connor's machine: R1A, R2, R4, R3, R6, R8 and R7. All seven are merged into `claude/happy-maxwell-l62nng`.
R7 is merged; its open part R7-A was done on 2026-12-03 (`ticket/R7A`, below). Nothing was pushed, and `main` was
not touched.

Read DR-RUST-2 first. Section 6 is the quality bar, section 9 the tickets and file ownership, and section 12 is the
new amendment A1.

## Branches

| Branch | State |
|---|---|
| `claude/happy-maxwell-l62nng` | Integration branch. Continue from here. It holds everything below, ending at aa472f3. |
| `ticket/R1A`, `R2`, `R3`, `R4`, `R6`, `R7`, `R8` | Each points at its ticket's last commit. All merged. Safe to delete. |
| `wip/r2-netcheck`, `wip/r6-tensor` | The bundle's WIP vector commits. Each was cherry-picked onto the integration base as one commit (6684dcd, 5e104f2), not merged on its old base. Git does not show them as merged; that is expected. |
| `audit/R1` | Review fixes for R1. Ported by hand as aa472f3, because a cherry-pick conflicted with R1A. Not merged as a branch. |
| `audit/R5` | Review fixes for R5. Merged (bf339d9). |
| `fix/SANDBOX-3` | Merged (6ced418). |
| `audit/C` | **Not merged.** It reverts C1's dict dispatch in `cli.py` and corrects this file (see "Owner decisions"). D-DISPATCH keeps the dict dispatch, so the revert stays unmerged; only its handover corrections may be taken. |
| `ticket/P1` | D-CLI stream, not part of this session. Not merged. |
| `worktree-wf_*` | Leftover workflow worktree branches. Safe to delete once their worktrees are removed. |

The integration branch also has merges this session did not write: the gryxz merge playbook (`main`, PR 19),
`design/cli-providers` (D-CLI), `design/dacp-answers` (D-DACP-ARCH) and `LANES.md`.

## Done

Before this session (from the bundle): DR-RUST-2, R1 (`hera-ipc`), R5 (`hera-gpu`, NVML stub), C2, C3, and C1
partial. See the previous version of this file (ccc1b30) for details.

This session, per ticket:

- **R1A, amendment A1** (`hera-ipc`, DR-RUST-2 section 12). Merged. Additive only; no existing type, field or test
  changed. It adds:
  - `resolve`, `open`, `close` (replies `resolved`, `opened`, `closed`), so each `gateway.py` seam maps to one
    child message and the "sent" row keeps its place (after connect and pin check, before any request byte);
  - 10 failure codes, so `(code, stage)` picks exactly one Python exception name;
  - per-kind rules: cleartext to loopback is allowed, tool and worker bodies are cut at the cap, model bodies fail
    over the cap;
  - a third test seam, `test_connect`, which redirects only the TCP connect.

  A 3xx is an ordinary `response` (D-REDIRECT). `redirect_refused` stays in the list, unused.
- **R2** (`hera-netcheck`, `hera-http1`). Merged. `hera-http1` is a port of http.client's response side, without
  `httparse`, because the vectors need http.client's leniency and exception names. Vectors: 809 http1 cases. They
  also pin IPv4-mapped loopback (`::ffff:127.0.0.0/104`): 49 cases in `urls.json`, 6 in `addresses.json`.
- **R6** (`hera-tensor`). Merged. It matches every Python vector, including 4,554 sort vectors. The generator was
  fixed (depth cases, NaN cases, new refusal cases) and the vectors regenerated. Nothing under `src/hera/dacp/`
  changed.
- **R3** (`hera-gateway` child). Merged. 49 unit tests, 19 plain-build integration tests, 17 test-seams integration
  tests. Every test checks that the secret never reaches stdout or stderr. It uses invented EC test certificates in
  `rust/crates/hera-gateway/tests/fixtures` (README has the openssl commands). No proxy is read anywhere (D-PROXY).
- **R4** (`src/hera/privacy/native.py`, `tests/test_native_client.py`). Merged. `gateway.py` changed only at the two
  allowed points (+9 lines). `HERA_GATEWAY=auto|rust|python`, with `auto` the default. Under `auto`, a proxied send
  uses Python (D-PROXY). The module docstring lists every known difference under "Not reproducible exactly".
- **R7** (parity suite `tests/test_gateway_native.py`, `hera doctor` line in `src/hera/doctor.py`). Merged. Part A
  (R7-A, the `transport` field in the transmission row) was left open at the merge, although the merge commit
  c1d6fda is titled "transport field in the transmission row". **Done 2026-12-03** on `ticket/R7A`, after decision 9
  (see "Owner decisions"): every row's `scanner_json` has `transport: rust|python`, and the ten strict xfails are
  gone.
- **R8** (CI jobs `rust`, `native-parity`, `no-go`; setup scripts; `src/hera/_native` as ignored package data;
  `docs/COMPATIBILITY.md`). Merged. Build from source only. The four Python CI jobs stay toolchain-free.
- **R1 audit** (aa472f3, directly on the integration branch):
  - `hera_ipc::TEST_SEAMS`, now used by the gateway's `hello_ok`;
  - `peer_cert_sha256` required (null allowed) on decode, for `response` and `opened`;
  - doc fixes, new tests only;
  - `rust/clippy.toml` drops `allow-dbg-in-tests` and `allow-print-in-tests`.

  It skipped the audit's own failure codes and its `MAX_RESPONSE_BYTES` check, because A1 already covers them
  differently.

## Remaining, in order

1. **Done 2026-12-03 (`ticket/R7A`).** ~~**R7-A**, after owner or architect decision 9 below. Then put
   `transport` into the `scanner` dict in `_log` and `_log_seq` (`gateway.py`), using
   `self.native.transport_for(dest)` (`native.py:862`), not `self.native is not None`. Remove the 10
   `TRANSPORT_FIELD_PENDING` xfails in the same commit, and update `docs/COMPATIBILITY.md:75`.~~ Decision 9 is
   recorded in DR-RUST-2 section 12 (note of 2026-12-03).
2. **Architect decisions on the open protocol questions**, before more gateway work (list under "Questions from the
   builders"). The most urgent: an `exchange` whose id names an earlier `open` while nothing is held silently takes
   the one-shot path.
3. **Fix the R7 acceptance text in DR-RUST-2 section 9.** `cargo build --locked --features test-seams` at the
   workspace root puts the seams binary at `target/debug/hera-gateway`. CI correctly builds it into
   `target/seams`. The text should say `--target-dir target/seams`.
4. **One full Python suite run** (~28 min) under `HERA_GATEWAY=python`, compared with the baseline. Not done this
   session, so R4's full-suite parity is unverified.
5. **A fresh `scripts/setup-linux.sh` on a dev machine.** Not run here, because it installs packages and writes
   `~/.hera`. Then check that both binaries land in `src/hera/_native/` and that `hera doctor` says `transport: rust`.
6. **macOS and Windows.** Nothing was built or run there. Real public CA trust through `rustls-native-certs` is also
   unverified (every TLS test uses the invented CA via `SSL_CERT_FILE`).
7. **C1 split**: deferred until the work streams converge (D-C1, decision 5 below), and the five guard tests stay as
   they are. Add `cli/__main__.py` with the split. `python -m hera.cli` already runs: B3 (14b9baf) fixed it.
8. **R10**, proxy support in the child (phase 2, D-PROXY).
9. **R9** stays deferred until a real NVIDIA machine exists and a library is chosen.
10. **Default flip** of `HERA_GATEWAY` to `rust`: only after R7's parity suite passes with `rust` on both members'
    machines (D-DEFAULT, decision 2 below).

## Unresolved review findings

- ~~**R7, blocking finding 1 (R7-A).** Not implemented; waits on decision 9.~~ Done 2026-12-03 (`ticket/R7A`).
- **R2, finding 3.** Chunk sizes below -2^63: Python raises `OverflowError`, the child reports the `ValueError`
  code. Documented in `hera-http1` (lib.rs "Known differences") and pinned by a unit test, not fixed. Both
  transports fail; only the reason string differs.
- **R1A, not applied:** strict `peer_cert_sha256` on decode. aa472f3 later applied it to both `response` and
  `opened`. R1A had declined that, because it changes an existing type the brief froze. No architect decision is
  recorded for it.
- **R4, not applied** (each needs more than a cheap fix or a decision):
  - (a) Python 3.13's `urlsplit` strips tab, CR and LF, so native sends to the cleaned path where urllib raises
    `InvalidURL`.
  - (b) `_Child.write` has no timeout; nor does the client lock.
  - (c) `_REFUSED` caches a transient hello failure for the life of the process.
  - (d) Seam guessing in `_choose` and `_most_permissive` can pick the wrong destination when tools share a host and
    port. Needs a protocol or seam fix.
  - (e) The transport field (now R7-A). Done 2026-12-03 (`ticket/R7A`).

## Questions from the builders

None of these are recorded elsewhere in the repo. There is no `CODEX-PROGRESS.md`.

- **R1A**
  - An `exchange` naming an earlier `open` while nothing is held takes the one-shot path. It re-resolves and could
    reach an address other than the one in Python's "sent" row. Should it fail with `invalid_request` at `check`?
  - Should `ExchangeResponse` and `Opened` both be strict on `peer_cert_sha256`? (aa472f3 made them so; confirm.)
- **R2**
  - Add `Http1Error::Overflow` plus a matching `FailureCode` in `hera-ipc` for chunk sizes below -2^63?
- **R3**
  - `resolve` on a model answers `invalid_request` at `check`, but the `Resolve` doc comment lists only
    `unknown_destination` and `resolve_failed`. Confirm, and fix the doc.
  - io `ConnectionAborted` falls back to its stage's code (`connect_failed`, `write_failed`, `read_failed`), per
    section 12.2 item 3, not to `connection_reset` as the brief said. So `ConnectionAbortedError` cannot be
    reproduced.
  - A scoped IPv6 literal (`fe80::1%eth0`) is refused with `address_not_global` for every kind. Python would connect
    for a model.
  - Response heads over 64 KiB, and tool or worker bodies over the 16 MiB frame limit, give `response_too_large` at
    `read`. Python has neither limit.
  - Over TLS, a close without close_notify counts as end of input (like `suppress_ragged_eofs=True`). The TLS
    truncated-body case has no integration test.
- **R4**
  - Some rare `(code, stage)` pairs map to the class Python would raise at any stage (for example
    `connect_refused` at handshake). Confirm this over `NativeGatewayError`.
- **R6**
  - `TensorError::python_exception` returns `Option<&'static str>` (None for Rust-only refusals). OK?
  - `float::fsum` takes `impl IntoIterator<Item = f64>`, not `&[f64]`. OK?
  - `Example::new` checks ranges at construction, so an input with two faults can report a different first error
    than Python. Only inputs the typed struct cannot hold are affected.
  - `select` takes `&[usize]`, so a negative position cannot be passed.
  - Test helpers use `#[cfg(test)]` and `tests/common/mod.rs` allows `dead_code`. Acceptable under section 6 item 3?
- **R7**
  - Possible Python defect: on the tool and worker paths, `gateway.py` accepts a truncated Content-Length body
    (100 announced, 3 sent) as a successful delivery. Both transports agree. Should it go into OPEN-BUGS?
  - `doctor.check_gateway` finds the test-seams hint by substring. A `test_build` key in `native.describe()` would be
    sturdier.
- **R8**
  - `setup-windows.ps1` builds no native `.exe`; it runs `setup-linux.sh` in WSL2. Changing that means changing the
    header contract and `tests/test_setup_windows.py`. Wanted?
  - Acceptance command 1 needs PyYAML, which the venv lacks. Use system python3, or add PyYAML to the dev extra
    (owner decision)?
  - `RUSTUP_AUTO_INSTALL=0` only works on rustup 1.28 and later. Accept the risk on older rustup?
  - Each setup run deletes old `src/hera/_native` binaries before building, so `auto` never runs a stale one.
    Confirm.
  - `setup-mac.sh` builds `hera-gpu`, but `capability.py` never runs it on macOS. Build only `hera-gateway` there?
- **R7-A integration review (2026-12-03)**
  - Older bug, out of R7-A's scope: with `HERA_HTTPS_PROXY` set, a remote model URL that `urlsplit` rejects (for
    example `https://[::1/v1`) gets a "sent" row, and then `ValueError` escapes `Gateway._post` from
    `remote_proxy_for`. Nothing validates the URL earlier (`providers/registry._problem` checks only presence,
    `add_destination` only the `http://` prefix). Fix: catch it in `_post` as a transport error, or reject such
    URLs when a destination is added. `transport_for` no longer raises on it, so the row itself is safe.
  - Cleanup: the docstring of `assert_each_transport_ran` in `tests/test_gateway_native.py` still says "Until the
    row names its transport (OPEN BUG R7-A)". Left alone because R7-A froze those tests.

## Gaps the critic found

The critic checked the branch read-only at aa472f3. Everything listed under "Test baseline" passed. These gaps remain:

- ~~R7-A is not done, its decision is not recorded, and the R7 merge title says otherwise (see above).~~ Done and
  recorded 2026-12-03 (`ticket/R7A`, DR-RUST-2 section 12); the merge title c1d6fda stays wrong in history.
- R7-A is not in `OPEN-BUGS.md`. Under LANES.md rule 7 that file belongs to the integrator, who adds the row from this entry.
- `git diff ccc1b30 -- tests/` is not only new files:
  - `tests/test_open_sandbox.py` lost its SANDBOX-3 xfail (fix/SANDBOX-3, which also changes the protected
    `src/hera/sandbox.py`, +22 lines). This follows the bug-fix rule, but it is not a DR-RUST-2 ticket.
  - `tests/test_capability_native.py` gained 43 lines (R5 review fix). It is R5's own file, so the risk is low.
- aa472f3 crosses ownership: it edits R3's `session.rs`, and makes `peer_cert_sha256` strict, which R1A declined.
- R8 commit 72f45ee edits `.gitignore`, which section 9 does not give R8. Small and sensible, but outside ownership.
- Section 6 item 3 is not met by config. `rust/clippy.toml` still allows panic and indexing in tests, and says so.
  R6's test helpers rely on this. Needs sign-off, or the tests must be rewritten.
- R4's full-suite acceptance and R8's fresh setup run were not done (items 4 and 5 under "Remaining").
- ~~`python -m hera.cli doctor` crashed (item 7 under "Remaining").~~ Fixed by B3 (14b9baf).
- The R7 acceptance text in section 9 and CI disagree on where the seams binary goes (item 3 under "Remaining").
- The builders' questions above were recorded nowhere until this file.

## Test baseline

**Full suite.** Not run this session. The last recorded full run is from before any ticket (37ce94c, Linux, root):
5,489 passed, 5 failed, 43 skipped. `audit/C` (unmerged) records 5,502 passed, 5 failed, 48 skipped at ccc1b30;
the difference is R5's new test file.

**Known failures now.**
- `test_continue.py` is no longer a known failure: WORK-QUEUE A1 is resolved (51fdd44), and the file passes.
- `test_doctor.py` x2: on this machine they come from an ambient `HTTPS_PROXY` WARN.
- `test_open_sandbox.py::test_private_tmp_removed_even_if_child_locks_it` now passes as root, after the SANDBOX-3
  fix. Drop it from the known-failure list.

**Rust** (cargo 1.97.0, at aa472f3), all exit 0:
- `cargo fmt --check`;
- `cargo clippy --workspace --all-targets --locked -- -D warnings`, with and without
  `--features hera-ipc/test-seams,hera-gateway/test-seams`;
- `cargo test --workspace --locked`;
- `cargo test -p hera-gateway --features test-seams --locked` (49 + 36);
- `cargo deny check` (cargo-deny 0.22.2, advisory DB fetched that day): advisories, bans, licenses and sources ok.

**Vectors.** `tests/gen_native_vectors.py --check` and `tests/gen_dacp_vectors.py --check` both report current.

**Python, targeted** (`.venv`, 3.13):
- `tests/test_native_client.py`, real binary and `HERA_REQUIRE_NATIVE=1`: 247 passed. Without the binary: 242 passed,
  5 skipped.
- `tests/test_capability*.py`: 42 passed, 6 skipped without `HERA_GPU_BIN`; 48 passed with it.
- The 7 gateway files with both builds and `HERA_REQUIRE_NATIVE=1`: 262 passed, 10 xfailed, under both
  `HERA_GATEWAY=rust` and `python`. The six existing gateway test files are unchanged since ccc1b30.
- `tests/test_network_isolation.py` and `tests/test_doctor.py`: 117 passed, plus the 2 known `test_doctor` failures.
- `tests/test_open_sandbox.py`: 2 passed, 2 skipped.
- After R7-A (2026-12-03, `ticket/R7A`): CI's `native-parity` lines with both builds and `HERA_REQUIRE_NATIVE=1`,
  567 passed under `HERA_GATEWAY=rust` (with `tests/test_capability*.py`) and 519 passed under `python`; no xfail
  is left.

## Owner decisions

**Taken (Connor, 2026-12-02), recorded in DR-RUST-2 and `OWNER-DECISIONS-2026-12-02.md`:**
- **D-PROXY**: proxied sends use Python under `auto` and are refused under `rust`. Proxy support in the child is R10,
  phase 2.
- **D-REDIRECT**: never follow a redirect; a 3xx goes back as an ordinary response through the scanners and the log.

**Taken (planner as architect, 2026-12-03), recorded in DR-RUST-2 section 12:**
- **Decision 9 (R7-A)**: `transport` goes into `scanner_json` (no schema change), its value comes from
  `native.transport_for(dest)` (else `python`), and R4's whole-row comparisons drop only that key on both sides
  while checking each side's value. Implemented on `ticket/R7A`.

**Still open:**
1. ~~Isa's countersignature on DR-RUST-2, or a written statement that Connor signs alone. Confirm amendment A1
   (section 12) at the same time. A1 changes section 3.5.~~ Taken: D-SIGN in `OWNER-DECISIONS-2026-12-02.md` (both
   owners sign; A1 is confirmed).
2. ~~When `HERA_GATEWAY` defaults to `rust` (proposed: after R7 passes on both members' machines).~~ Taken: D-DEFAULT
   (`auto` until R7's parity suite passes with `rust` on macOS and Linux; then the default flips and the Rust CI job
   becomes required).
3. Signing and notarising prebuilt macOS binaries, and where releases are hosted.
4. Whether to drop the "CI passes without a Rust toolchain" rule once 2 is decided.
5. ~~Whether to update the 5 C1 guard tests (test_worker_cli x2, test_cli_tool, test_toolpack_store, test_report).~~
   Taken: D-C1 (the C1 split waits until the work streams converge; the five guard tests stay as they are).
6. From C2: whether to remove the `Usage` import in `providers/openai_compat.py` (a test pins that file's sha256),
   and 5 unreferenced public constants. Each appears only on its own defining line (rechecked at aa472f3):
   `agent/policy.py` `FINAL_STATUSES`, `agent/prompts.py` `SYSTEM_ARTEFACT_ID_NODE_TOOLS`, `dhca/pairing.py`
   `DEFAULT_PORT`, `experiments/store.py` `EVENT_TYPES`, `modelhost.py` `STATES`. The earlier note said 4. `audit/C`
   also says C2 removed 6 imports, not 7.
7. From C3: whether `dispatch.py` should use the shared `_canonical` (that means moving the call into the `try`).
8. ~~`audit/C`: whether to revert C1's dict dispatch in `cli.py`. C1 said "move code; do not rewrite it".~~ Taken:
   D-DISPATCH (keep the dict dispatch, de7a841; `audit/C`'s revert is not merged).
9. ~~R7-A: (a) adding `transport` to `scanner_json` breaks 21 whole-row comparisons in R4's
   `tests/test_native_client.py`. Drop the key from those comparisons, or put the field elsewhere? (b) Confirm the
   value comes from `native.transport_for(dest)`.~~ Taken 2026-12-03 (see above).
10. The clippy test exemptions for panic and indexing (section 6 item 3).
11. Whether PyYAML goes into the dev extra (R8).

## Working method

What worked this session, on top of Connor's rules:
- Fable decides; Opus builds. Each ticket runs in its own worktree and touches only the files section 9 gives it.
  A ticket may regenerate `rust/Cargo.lock` for its crate. Any other edit to root `Cargo.toml` or `deny.toml`: stop
  and report.
- Each ticket gets a review, then one fix round. Blocking findings are fixed; cheap notes are applied; the rest goes
  into the ticket's questions. A critic then checks the merged branch read-only.
- WIP branches are cherry-picked onto the current base, never merged on their old base.
- No test edits to make code pass. New tests only.
- Two gateway builds. The plain binary serves the six existing gateway test files. The test-seams binary lives in
  `--target-dir target/seams` and serves only `tests/test_gateway_native.py`. There is no runtime override.
- In a worktree, run Python tests with `PYTHONPATH=$PWD/src` so that worktree's `src` is imported. Run targeted
  files, not the full suite. Keep cargo to one build at a time (`-j 2` on 4 CPUs).
- Before merging: fmt, clippy `-D warnings` (both feature sets), test, and `cargo deny`. Never claim a check passed
  that did not run.
- Commit as `Claude <noreply@anthropic.com>`, ticket ID first. Never push; never touch `main`.
- Code must be readable and idiomatic, with doc comments citing the Python function mirrored. Connor: "this can't be
  slop code with hard syntax."
