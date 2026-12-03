# Platform compatibility

Code: `src/hera/compat.py` (the only place OS differences live outside `sandbox.py` and `modelhost.py`),
`src/hera/doctor.py` (`hera doctor`). Tests: `tests/test_compat.py`, `tests/test_doctor.py`,
`tests/test_windows_simulated.py`.

**Honesty first.** HERA is tested in CI on macOS (Apple Silicon runner) and Linux x86_64 only. Nothing in the
Windows, WSL2, macOS Intel or Linux arm64 rows has been run on that platform: those cells rest on reading the
code, on a fake `msvcrt` module and on a simulated Windows (`sys.platform` patched, `fcntl`/`resource`
unimportable) on a Linux machine. Run `hera doctor` on each machine to see what it finds.

## Support matrix

Cells: `supported` (run in CI), `supported-untested` (same code path, never run there), `refuses-with-message`,
`not supported`. "Offline" = `init`, `status`, `report`, `summary`, `task status`/`judge`, `capability` probe.
"Sandboxed" = `run`, `verify`, `checks freeze` with validation (everything that runs candidate code).

| Platform | Offline commands | Sandboxed run/verify | Node checks | Local model host |
|---|---|---|---|---|
| macOS Apple Silicon | supported | supported (`sandbox-exec`) | supported | handled separately |
| macOS Intel | supported-untested | supported-untested | supported-untested | handled separately |
| Linux x86_64 | supported | supported (`bwrap`, needs user namespaces) | supported | handled separately |
| Linux arm64 | supported-untested | supported-untested | supported-untested | handled separately |
| WSL2 | supported-untested | supported-untested (`bwrap`) | supported-untested | handled separately |
| native Windows | supported-untested (simulated only) | refuses-with-message (use WSL2) | refuses-with-message (runs in the sandbox) | handled separately |

Native Windows: the offline commands import and run in the simulation; `hera run`, `hera verify`, `hera task
continue` and `hera checks freeze` (without `--skip-validation`) stop at once with `SandboxUnavailable` and the
advice to use WSL2, even with `--allow-unsandboxed`; `sandbox.run` refuses on its own too (no `resource`).
`hera checks freeze --skip-validation` creates a bare repository with git and is untested there.
WSL1 is not supported (no bubblewrap); `compat.is_wsl2()` does not report it as WSL2.

## Setup scripts

One command per OS (see `START-HERE.md`). Every row except Ubuntu/Debian was **never run on a real machine**: the
scripts are tested with stand-ins that record what would run, or (Windows) with text checks only.

| Platform | Command | Installs (after one yes, default No) | Tested how |
|---|---|---|---|
| macOS Apple Silicon | `./scripts/setup-mac.sh` | Xcode command line tools; Python 3.12 via existing Homebrew, else opens the python.org page | stubs only, never a real Mac |
| macOS Intel | `./scripts/setup-mac.sh` | refused with a message | stubs only |
| Debian / Ubuntu | `./scripts/setup-linux.sh` | `python3 python3-venv git bubblewrap` via `apt` | stubs, plus a real `--check-only` run on Linux |
| Fedora | `./scripts/setup-linux.sh` | `python3 git bubblewrap` via `dnf` | stubs only, never a real Fedora |
| Other Linux | `./scripts/setup-linux.sh` | nothing: checks and prints the fix | stubs only |
| Windows 10 (19041+) / 11 | double-click `Setup-Windows.cmd` (run twice) | WSL2 + Ubuntu via `wsl.exe --install -d Ubuntu`, then the Linux script inside | text checks only, never a real Windows PC |

All of them accept a dry run (`--check-only`; Windows `-CheckOnly`) and `--no-install` (Windows `-NoInstall`).
Never installed by any script: Homebrew, Ollama, LM Studio, Node.js, Rust, models. Windows model servers are
not at `127.0.0.1` inside WSL2 unless Windows 11 22H2+ mirrored networking is on (`docs/SETUP-WINDOWS.md`).

## Native binaries (Rust)

Two optional programs are built from `rust/` (design: `docs/dev-notes/DR-RUST-2.md`):

- `hera-gateway` is the gateway's transport. It holds the keys, opens every outbound connection, refuses
  redirects and proxies, and never parses a response. Labels, grants, scanners and the transmission log stay in
  Python.
- `hera-gpu` reads each GPU's name, driver and memory through NVML. Without it, or when it fails, the capability
  probe uses `nvidia-smi` as before. macOS does not use it (GPUs come from `system_profiler` there).

Both are optional: without them HERA works as before, on its Python transport. HERA looks in exactly two places:
the path in `HERA_GATEWAY_BIN` or `HERA_GPU_BIN` when set, otherwise `src/hera/_native/hera-gateway` and
`src/hera/_native/hera-gpu` (`.exe` on Windows). `PATH` is never searched, because a binary found there could be
planted.

`HERA_GATEWAY` chooses the gateway's transport:

| Value | Behaviour |
|---|---|
| `auto` (default) | `hera-gateway` when it is there and answers; otherwise the Python transport |
| `rust` | `hera-gateway` only: when it is missing or does not answer, nothing is sent |
| `python` | the Python transport |

`hera doctor` shows the transport in use on its `gateway` line (`transport: rust` or `transport: python`). Each
transmission-log row, sent or blocked, records the transport of its send under the `transport` key of its scanner
detail (`scanner_json`): `rust` or `python`. Under `auto`, a send that `HERA_HTTPS_PROXY` applies to says `python`.
A row whose send reaches no transport (an unknown destination, or a send refused before a transport is chosen) says
`rust` whenever the child's transport is attached, including under `HERA_GATEWAY=rust` with no usable child.

**Building.** When `cargo` is already on `PATH`, `setup-linux.sh` and `setup-mac.sh` run
`cargo build --release --locked -p hera-gateway -p hera-gpu` in `rust/` (toolchain 1.97.0, pinned in
`rust/rust-toolchain.toml`) and copy both binaries into `src/hera/_native/` with mode 755; that folder is in
`.gitignore`. They never install Rust, and they tell rustup not to download the pinned toolchain. Without cargo
they print one line and HERA uses its Python transport; a failed build prints one line naming the file with
cargo's output, and setup goes on. Each run removes the old copies first, so a stale binary is never left
behind. `Setup-Windows.cmd` runs `setup-linux.sh` inside Ubuntu, so on Windows the Linux binaries are built there
(when cargo is installed in Ubuntu); no Windows `.exe` is built. By hand:

```
cd rust
cargo build --release --locked -p hera-gateway -p hera-gpu
mkdir -p ../src/hera/_native && cp target/release/hera-gateway target/release/hera-gpu ../src/hera/_native/
```

**Tested how.** The CI job `rust` (macOS and Linux) runs `cargo fmt`, `cargo clippy`, the Rust tests and
`cargo deny`. `native-parity` (macOS and Linux, Python 3.13) runs the gateway and capability tests against the
built binaries with `HERA_GATEWAY=rust`, and the gateway tests again with `HERA_GATEWAY=python`.
`windows-experimental` only builds the workspace, as information.

**Not tested:**
- Whether `hera-gateway` trusts exactly the same certificate authorities as Python. On macOS the two read
  different stores (`rustls-native-certs` reads the system trust store; Python reads its OpenSSL certificate
  file). The parity tests use private certificates only.
- Windows: no native binary has run there.
- Real NVIDIA drivers: `hera-gpu` is tested against `hera-nvml-stub`, a library that imitates NVML.
- The native step of the setup scripts: their tests have no cargo, and the step was run by hand on Linux only.

## Limits and assumptions

- **Python 3.11 or newer.** `tomllib` is imported by `config.py`, `cli.py`, `oracle/summary.py`,
  `oracle/contract.py` and `privacy/policy.py`; below 3.11 `import hera` fails (`requires-python` blocks the install).
  CI runs 3.11 and 3.13 on macOS and Linux.
- **git**: the code needs 2.13+ (`rev-parse --absolute-git-dir`, `protocol.*.allow`, `worktree add`); the tests need
  2.28+ (`git init -b`, `tests/toyrepo.py:130`). `hera doctor` fails below 2.13 and warns below 2.28.
- **Node.js 22.6+** for node checks (`oracle/nodeenv.py:16`, type stripping needs the flag on older 22.x).
- **Sandbox**: `sandbox-exec` (macOS) or working `bwrap` (Linux/WSL2). Without one, `hera run` refuses.
- **File system**: HERA_HOME and repositories should be on a local POSIX-like file system. Assumed: symlinks work,
  `chmod` is honoured (frozen checks are made read-only, but integrity rests on the hash, not the mode), rename
  of a directory is atomic, SQLite WAL works (`store/db.py:15`; unreliable on network or 9p/drvfs file systems).
  Case-insensitive file systems (macOS default, `/mnt/c`, Windows) are handled by case-folded name checks; the
  probe in `compat.probe_case_sensitive` creates a temp file, it never assumes. Repository paths in the privacy
  policy are matched by file identity, so a different case or Unicode spelling of a listed folder still finds
  that repository.
- **WSL2 `/mnt/c` (Windows drives)**: slow, no real POSIX permissions, case-insensitive. Put repositories and
  HERA_HOME on the Linux file system (under `~`). `hera doctor` warns.
- **Line endings**: see issue 12. Use `.gitattributes` (added) or `core.autocrlf=false`.

## Issues found

F = fixed, G = guarded (already safe or now refused), L = left (reason).

1. **F** `agent/orchestrator.py:119-143` `_task_lock` imported `fcntl`; now `compat.try_lock_exclusive`
   (`flock` on POSIX, `msvcrt.locking` on native Windows, no lock if neither exists, as before). POSIX behaviour
   unchanged (same file, flags, mode, release on close). Windows path tested with a fake `msvcrt` only.
2. **G** `sandbox.py:37` `import resource` was already guarded; `sandbox.py:390` raises `SandboxUnavailable`
   without it. No edit to `sandbox.py` was needed.
3. **G** native Windows refuses sandboxed work with the WSL2 message: `cli.py` (`main`, before any config, store or
   model call), `oracle/verify.py` (`verify`, before the mechanism check), via `compat.require_sandbox_platform`.
4. **L** `sandbox.py:248,261,331,422` `os.getuid`, `/proc`, `/bin/ps`, `os.killpg`, `start_new_session`,
   `preexec_fn`: POSIX-only, unreachable on Windows because of 2 and 3; `sandbox.py` is not to be changed here.
5. **G** `sandbox.py:79` `detect_mechanism` returns `none` on any other platform (no POSIX call).
6. **L** `modelhost.py:197-233,362` `os.uname`, `/proc/meminfo`, `/usr/bin/vm_stat`, `os.killpg`,
   `start_new_session`, `signal.SIGKILL` (absent on Windows): handled separately by another worker; not edited.
   `capability.py` reads `/proc` and `sysctl` through a helper and reports each miss with its reason (no change).
7. **L** `workspace.py:84-85` the git environment is `PATH` plus `HOME` only; git for Windows may need
   `SYSTEMROOT`. Untested, so unchanged. `workspace.py:400` `os.symlink` needs a privilege on Windows (only
   reached by checkouts, which need a sandbox anyway).
8. **G** `workspace.py:355`, `agent/tools.py:159`, `oracle/audit.py:56` reject `.git` names case-folded and
   without trailing dots/spaces (case-insensitive file systems). `os.O_NOFOLLOW`, `O_NONBLOCK` are read with
   `getattr` everywhere; `os.open` files are wrapped with `os.fdopen(..., "wb")`, which is binary on Windows.
9. **L** `oracle/checkstore.py:106-108`, `workspace.py:145-146` `chmod` 0o444/0o555/0o700: only the read-only
   flag on Windows, ignored on `/mnt/c`. The frozen store is verified by hash (`verify_integrity`), not by mode.
   `contract_runner.py:58` already tolerates `NotImplementedError` from `follow_symlinks=False`.
10. **L** `oracle/nodeenv.py:46-48` `install_dir` assumes `<prefix>/bin/node` (Windows has `node.exe` in the
   prefix); only used to bind-mount Node into a sandbox, so unreachable on Windows.
11. **L** `privacy/policy.py:20,43`, `cli.py` `_read_spec`: `Path.resolve()` does not fix case on macOS, so a
   repository named with other letter case than the policy lists it is not matched and is treated as sensitive
   (fails closed). `privacy/` is not edited here. Path checks in `tools.py`/`workspace.py` also fail closed.
12. **L** Line endings. Tested in `tests/test_compat.py`: the summary hash is the same for CRLF and LF
   (`tomllib` normalises; its value is pinned); contract output is compared with CRLF folded (`contract.py:324`);
   the check-set hash covers each check file's exact bytes by design (the oracle runs the bytes it hashed), so a
   CRLF checkout of a check file freezes to another hash. Not changed: rewriting bytes would change POSIX
   hashes. Mitigation: `.gitattributes` (`* text=auto eol=lf`) in this repository; hashes are local to each
   member's store today, so nothing compares them across machines yet. Revisit when workers share check sets.
13. **L** `store/db.py:15` WAL on `/mnt/c`: not tested; `hera doctor` warns about the mount.
14. **F** Added `hera doctor` and the `portable` pytest marker; a `windows-experimental` CI job
   (`continue-on-error`) runs `-m portable`, `python -m hera.capability` and `hera doctor || true`.
15. **L** No helper for owner-only permissions or atomic replace was added: no code outside the two excluded
   modules needs one (state files are written by SQLite; `os.rename` at `checkstore.py:187` targets a path that
   was just checked to be absent).

## Not verified anywhere

The `msvcrt` lock on real Windows, the WSL2 detection on a real WSL2 kernel (fixtures only), `/mnt/c` behaviour,
`hera doctor` on macOS Intel, Linux arm64 and Windows, and a Python run under Rosetta (reported as x86_64).
