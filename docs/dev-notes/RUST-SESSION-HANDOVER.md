# Rust session handover (2026-12-02, 12:20 EST)

The cloud session that started DR-RUST-2 is handing over to Claude Code on Connor's machine. The cloud session could
not push to GitHub, so everything below arrives as a git bundle (`hera-rust-2026-12.bundle`).

## Branches in the bundle

| Branch | State |
|---|---|
| `rust-2026-12` | Main work branch. DR-RUST-2 plus merged R1, R5, C1 (partial), C2, C3. This is the one to continue from. |
| `r2-netcheck` | WIP: Python vector generator and vectors only (`tests/gen_native_vectors.py`, `tests/vectors/`). Unreviewed. Rust side not started. |
| `r6-tensor` | WIP: Python vector generator and vectors only (`tests/gen_dacp_vectors.py`, `tests/vectors/dacp`). Unreviewed. Rust side not started. |

## Done (merged into `rust-2026-12`)

- **DR-RUST-2** (`docs/dev-notes/DR-RUST-2.md`): Connor's executive order. Rust yes, Go permanently excluded. Includes
  the full design and the ticket list in section 9. Isa's countersignature is pending.
- **R1**: `rust/` cargo workspace and `hera-ipc` (frame codec and message schema). 55 tests. fmt, clippy `-D warnings`
  and `cargo deny` are clean. `deny.toml` is a full allow-list. Notes:
  - `rustls-pemfile` is refused (RUSTSEC-2025-0134), so R3 must use `rustls-pki-types` `pem::PemObject`.
  - `hera-ipc` already holds `SecretValue`, the `FatalCode` list and the `test-seams` configure fields R3 needs.
- **R5**: `hera-gpu` NVML probe (libloading; unsafe only in `nvml::ffi`), `hera-nvml-stub` test library, and
  `capability.py` delegation that falls back to nvidia-smi. Records are identical apart from naming the source.
  Untested on real NVIDIA drivers and on Windows.
- **C2**: 7 unused imports and 2 dead constants removed, plus `__all__` in `experiments/records.py`.
- **C3**: the duplicate `_canonical` in `dhca/pairing.py` now imports from `dhca/protocol.py`. `dispatch.py` was left
  alone, because adding `allow_nan=False` would change behaviour.
- **C1 (partial)**: in `cli.py`, inline parsers became `_x_parser` functions and dispatch is now a dict. `--help` is
  byte-identical for all 77 command paths. The split into a `cli/` package is **blocked**: 5 guard tests pin the
  filename `cli.py` (test_worker_cli x2, test_cli_tool, test_toolpack_store, test_report). This needs Connor's OK to
  update those tests to the `cli/` directory.

## Remaining, in order

1. **R2**: finish `hera-netcheck` and `hera-http1` on top of the WIP vectors (review the generator first).
2. **R6**: finish `hera-tensor` on top of the WIP vectors (review the generator first). Can run alongside R2.
3. **R3**: `hera-gateway` child binary. Can start now; it needs R2 to finish.
4. **R4**: `privacy/native.py` plus transport selection in `Gateway.__init__` (`HERA_GATEWAY=auto|rust|python`). Can
   start now; it needs R3 to finish.
5. **R8**: CI jobs (`rust`, `native-parity`, `no-go`) and installer scripts.
6. **R7**: parity suite and transport visibility (needs R3, R4 and C1 merged).
7. **C1 split**, if Connor approves the guard-test update. While there, fix `python -m hera.cli`, which already
   crashes with `NameError` because the `__main__` guard sits mid-file. Add a `cli/__main__.py`.
8. **R9** stays deferred until a real NVIDIA machine exists.

## Test baseline (Linux, root, 2 CPUs, before any change)

5,489 passed, 5 failed, 43 skipped. The 5 failures were already there:
- `test_continue.py` x2: the known A1 issue.
- `test_doctor.py` x2 and `test_open_sandbox.py::test_private_tmp_removed_even_if_child_locks_it`: these fail because
  the run was as root.

Every ticket must leave this unchanged.

## Owner decisions still open

1. Isa's countersignature on DR-RUST-2, or a written statement that Connor signs alone.
2. When `HERA_GATEWAY` defaults to `rust` (proposed: after R7 passes on both members' machines).
3. Signing and notarising prebuilt macOS binaries, and where releases are hosted.
4. Whether to drop the "CI passes without a Rust toolchain" rule once 2 is decided.
5. Whether to update the 5 C1 guard tests.
6. From C2: whether to remove the `Usage` import in `providers/openai_compat.py` (a test pins that file's sha256),
   and 4 unreferenced public constants (listed in the C2 commit report).
7. From C3: whether `dispatch.py` should use the shared `_canonical` (that means moving the call into the `try`).

## Working method

Connor's rules for these tickets:
- Fable decides; Opus builds.
- Each ticket runs in its own worktree, touching only the files section 9 says it owns.
- No test edits to make code pass.
- Before merging, check fmt, clippy `-D warnings`, test and `cargo deny`.
- Code must be readable and idiomatic. Connor: "this can't be slop code with hard syntax."
