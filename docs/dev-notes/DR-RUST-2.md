# DR-RUST-2: Rust executive order and design

Date: 2026-12-02. Branch: `rust-2026-12`. Audience: the Opus agents who implement the tickets in section 9, and
the owners. This file is a decision record (section 1) and a design (sections 2 to 9). It contains no code.

Short refs: UXR = `docs/dev-notes/HERA-UX-RUST-DECISIONS.md`; GW = `src/hera/privacy/gateway.py`.

---

## 1. Decision record

**Decision.** Rust is adopted. The gateway is ported to Rust, and the GPU ("CUDA") path is owned by Rust.
Go is not used in HERA, now or later.

**Owner decision: Connor, executive order, 2026-12-02. Countersigned: Isa approves (recorded 2026-12-02, see
`docs/dev-notes/OWNER-DECISIONS-2026-12-02.md`).** Amendment A1 (section 12, ticket R1A) is confirmed.

Source: Connor, 2026-12-02 11:26 EST: Rust for the CUDA work is high return; the gateway must also be in Rust; the
code must not be careless code hidden behind hard syntax; the Rust decision becomes a yes; Rust, not Go.

**What this supersedes.**

| Earlier text | Status after this order |
|---|---|
| DR-RUST recommendation "write no Rust now" (UXR:146-147) | Superseded for the gateway and the GPU path. |
| DR-RUST bar, items 1 to 5 (UXR:134-144) | No longer gates the gateway or the GPU path. It still gates every *other* component (manifests, scanners, codecs used by the Python verdict path, sandbox launcher). |
| DR-RUST rule "Rust only as an optional accelerator; Python reference is the default" (UXR:119-120) | Superseded for the gateway: Rust becomes the gateway. Python stays as a fallback during phase 1 only (section 4.5). |
| Strategy D6, row "Gateway as a separate process in Rust or Go": rejected, plan a Python gateway process | Superseded. The process boundary D6 asked for is kept (inherited pipe, no new listener); the language is Rust. |
| Strategy D6, rows on Go (verifier, sandbox runner) | Go is permanently excluded. The verifier and sandbox runner stay Python; this order does not move them. |
| Tickets "BLOCKED-ON: DR-RUST" (UXR:279, 350) | Unblocked only where they concern the gateway or GPU path. `hera bench` is still wanted, as a measurement. |

**Recorded facts (not objections).**

1. Isa's countersignature is pending. Strategy I7 notes that owner decisions are signed by Connor while the
   strategy prompt names Isa as owner. This record carries the same open point.
2. HERA has no CUDA compute code today. CUDA work is delegated to vLLM, llama.cpp, ollama and torch. HERA's own
   GPU-related code is detection (`capability.py`, parses `nvidia-smi`), runtime selection, sandbox binds,
   scheduling, and the DACP numeric files. Section 5 therefore defines what "Rust owns the GPU path" means.
3. No GPU and no `nvcc` exist in the build environment. Everything in phase 1 is testable without a GPU.
4. Hashing was measured at 775 MB/s in Python (already C). Rust hashing is not a speed gain; it appears in section
   5 only because a Rust trainer needs it.

**Go exclusion.** No `.go` file, `go.mod`, or Go toolchain step may enter the repository or CI. Ticket R8 adds a CI
check that fails if one appears.

---

## 2. Principles

1. Two native programs, not a Python extension. Section 3 gives the reasons.
2. The gateway child holds the keys, opens every outbound connection, and treats response bodies as opaque bytes.
   It never parses model output. Policy (labels, grants, scanners, transmission log) stays in Python in phase 1.
3. The Python source is the specification for anything ported. A port is correct when the same vectors and the
   same tests pass against both.
4. Readable before clever. A reviewer who knows Python and little Rust must be able to follow each function.

---

## 3. Workspace layout and the Python boundary

### 3.1 Layout

```
rust/
  Cargo.toml              workspace; shared lints, edition, version, dependency versions
  Cargo.lock              committed
  rust-toolchain.toml     pinned toolchain
  rustfmt.toml, clippy.toml, deny.toml
  crates/
    hera-ipc/             frame codec and message types (library)
    hera-netcheck/        address and URL classification (library, pure)
    hera-http1/           HTTP/1.1 request writer and response reader (library, pure, no sockets)
    hera-gateway/         the gateway child (binary `hera-gateway`)
    hera-gpu/             GPU probe (binary `hera-gpu`), the only crate with an FFI module
    hera-nvml-stub/       test-only shared library that imitates NVML
    hera-tensor/          DACP tensor file codec, aggregation, digests (library)
```

Crate names are fixed. Tickets must not add crates.

### 3.2 Boundary choice: separate processes, no PyO3 in phase 1

| Option | Decision | Reason |
|---|---|---|
| PyO3/maturin extension module | Not used in phase 1 | An extension lives in the Python process, so keys would share memory with the code that parses model output. It also changes the build backend (`setuptools` today) and ends "core is standard library only" (`pyproject.toml:10`). |
| Child process over an inherited pipe | Chosen for the gateway | Gives the isolation the order asks for. No listener, no port, no socket file. |
| One-shot command, JSON on stdout | Chosen for the GPU probe | `capability.py` already runs `nvidia-smi` through a command runner; the probe fits the same seam. |

`hera-tensor` is a library with no Python binding in phase 1. Its consumer is the future Rust trainer (section 5).
A PyO3 binding for it would fall under the remaining DR-RUST bar and is not proposed here.

### 3.3 Finding the binaries

Python looks for a binary in this order and nowhere else:

1. the path in `HERA_GATEWAY_BIN` (or `HERA_GPU_BIN`), if set;
2. `<hera package directory>/_native/<name>` (`.exe` on Windows).

`PATH` is never searched. A binary found on `PATH` could be planted, and this one holds keys.

### 3.4 Gateway IPC framing

Python starts `hera-gateway` with three pipes: stdin (requests), stdout (replies), stderr (log lines; never a key,
a header value or a body byte). Environment proxy variables are removed from the child's environment.

One frame, both directions:

```
u32 big-endian  header_len      1 .. 65_536
header_len bytes                UTF-8 JSON object, the message header
u32 big-endian  body_len        0 .. 16_777_216
body_len bytes                  opaque bytes
```

Rules: a frame over a limit, invalid UTF-8, invalid JSON, an unknown `type`, or an unknown field ends the child
with exit code 2 after one `fatal` frame. Unknown fields are refused (`deny_unknown_fields`), so a typo cannot
silently disable a check. End of stdin is a clean shutdown. Phase 1 handles one exchange at a time, in order;
the Python client holds a lock. `id` is still carried so that phase 2 can run exchanges concurrently.

### 3.5 Message schema, protocol version 1

Parent to child:

| `type` | Header fields | Body |
|---|---|---|
| `hello` | `proto: 1` | empty |
| `configure` | `destinations: [Destination]` (replaces the whole set) | empty |
| `exchange` | `id: u64`, `dest: string`, `method: "GET" or "POST"`, `target: string` (path and query), `headers: [[name, value]]` (no secrets), `deadline_ms: u32` | request bytes |
| `shutdown` | none | empty |

Child to parent:

| `type` | Header fields | Body |
|---|---|---|
| `hello_ok` | `proto: 1`, `version: string`, `features: [string]` | empty |
| `configured` | `names: [string]` | empty |
| `response` | `id`, `status: u16`, `headers: [[name, value]]`, `address: string`, `peer_cert_sha256: string or null` | response bytes |
| `failure` | `id`, `code: string`, `stage: string`, `may_have_arrived: bool` | empty |
| `fatal` | `code: string` | empty |

`Destination`:

| Field | Meaning |
|---|---|
| `name` | The key used by Python (`tool:<pack>`, worker name, model destination name). |
| `kind` | `model`, `tool` or `worker`. |
| `scheme`, `host`, `port`, `path_prefix` | An `exchange` target must start with `path_prefix`. |
| `secret_headers` | `[[name, value]]`. Added by the child to every request. Never echoed in any reply or log. |
| `local` | `true` only for a loopback destination; the only case where `http` is accepted. |
| `timeout_ms` | Upper bound; the smaller of this and `deadline_ms` applies. |
| `max_response_bytes` | Cap on the response body. |
| `worker` | For `kind: worker` only: `client_cert_path`, `client_key_path`, `pin_sha256` (64 hex). |

`failure.code` is a closed list defined in `hera-ipc` (for example `unknown_destination`, `target_outside_prefix`,
`resolve_failed`, `address_not_global`, `connect_failed`, `tls_failed`, `pin_mismatch`, `redirect_refused`,
`deadline`, `response_too_large`, `malformed_response`). `stage` is one of `check`, `resolve`, `connect`,
`handshake`, `write`, `read`. Python maps `(code, stage)` to the existing reason strings. The strings stay in
Python, in one place, so the transmission log text does not change. `may_have_arrived` must reproduce
`_may_have_arrived` (GW:547): true once any request byte may have left the machine.

---

## 4. Gateway port

### 4.1 What moves in phase 1 (this session)

The transport: everything between "Python has decided to send these bytes" and "bytes came back".

| Moves to Rust | Python source that is the specification |
|---|---|
| Resolve once, check every address, connect to the checked address | `_checked_address` (GW:799), `_checked_worker_address` (GW:1146), `is_global_address` (GW:335), `is_local_address` (GW:180), `_ipv4_form` (GW:321) |
| URL rules for tools and workers | `tool_url_problem` (GW:134), `worker_url_problem` (GW:197), `is_loopback_url` (GW:108) |
| TLS with the server name pinned to the configured host | `_PinnedHTTPSConnection` (GW:414) |
| Worker mutual TLS: TLS 1.3 only, client certificate, no CA check, pin compared after the handshake and before any request byte | `worker_tls_context` (GW:226), `_post_worker` (GW:1164) |
| One total deadline per exchange | `_DeadlineSocket` (GW:358) |
| No redirect, no proxy | `_NoRedirect` (GW:576), `_post` (GW:1104) |
| Adding the secret headers | `Destination.headers` (GW:72) |

Resolution, checking and connecting happen inside one process and one call, so the checked address is the one
connected to.

### 4.2 What stays in Python in phase 1

`Gateway.send`, `Gateway.send_tool`, `_decide`, labels, grants, scanners, `translog.py`, `pair_scan_copy`, envelope
handling, and all reason strings. `Gateway.send` and `send_tool` remain the only entry points.

Honest limit of phase 1: `config.py` still reads the key and passes it to the child once in `configure`. The key
therefore still passes through Python memory at start-up. Phase 2 removes that.

### 4.3 Later phases (not this session)

| Phase | Content |
|---|---|
| 2 | The child reads keys itself from a reference (`key_ref`); Python never sees them. The child appends the transmission log row and refuses bytes whose SHA-256 does not match an approved decision. Concurrent exchanges. |
| 2 | Proxy support in the child (ticket R10): `HERA_HTTPS_PROXY` for remote `https` model destinations, with the same acceptance rule as `remote_proxy_for` and the same CONNECT tunnel, and the pinned server name kept inside the tunnel. Added by owner decision D-PROXY (section 4.5). |
| 3 | Scanners and `_decide` move. `gateway.py` shrinks to a client. The Python transport is deleted. |

### 4.4 How Python delegates

One new module, `src/hera/privacy/native.py`, owns the child: start, `hello`, `configure`, framing, lock, restart
after a crash (once per call, never a resend of an exchange with `may_have_arrived` true), and shutdown.

It exposes objects that satisfy the existing seams, so `Gateway` changes very little:

- a `Connector` and a `WorkerConnector` (GW:480-511) whose connection objects forward one request as one `exchange`;
- a replacement for the body of `_post` for model destinations.

`gateway.py` gets one selection point in `Gateway.__init__`: when the caller passed no explicit `connector`,
`worker_connector` or `resolver`, choose the transport from section 4.5. A caller that injects a seam (every
existing test does) keeps exactly today's behaviour. `cli.py` is not edited by the port.

### 4.5 Fallback flag

`HERA_GATEWAY` = `auto` (default in phase 1), `rust`, or `python`.

| Value | Behaviour |
|---|---|
| `python` | Today's transport. |
| `rust` | Use the child. If the binary is missing, fails `hello`, or reports a different `proto`, refuse to send. Never fall back. |
| `auto` | Use the child if the binary is present and `hello` succeeds; otherwise the Python transport. |

The transport used is visible: `hera doctor` prints it, and each transmission row's detail carries
`transport: rust` or `transport: python`. A fallback that nobody can see is not acceptable in the privacy path.
Flipping the default to `rust` is an owner decision (section 10).

**Owner decision D-PROXY (Connor, 2026-12-02).** Phase 1's protocol cannot carry `HERA_HTTPS_PROXY`, which
Python's `_post` honours for remote `https` model sends. Until R10 lands:

| Value | A send that `HERA_HTTPS_PROXY` applies to |
|---|---|
| `auto` | Goes through the Python transport. The transmission row carries `transport: python` and `hera doctor` reports it. |
| `rust` | Is refused before any byte is sent, with an error that names the fix: set `HERA_GATEWAY=auto` or `HERA_GATEWAY=python`. |
| `python` | Unchanged. |

Sends the proxy does not apply to (local destinations, tools, workers) are unaffected.

**Note (2026-12-02, DR-CLI-PROVIDERS OD-9).** The subscription-CLI transport of `DR-CLI-PROVIDERS.md` is Python-only in
phase 1 and is refused under `HERA_GATEWAY=rust`. The fallback is therefore unavailable after the D-DEFAULT flip
until ticket P11 ports its relay into `hera-gateway`. The owners accepted this gap.

### 4.6 Parity strategy

1. **Existing tests, unchanged.** `tests/test_gateway.py`, `test_gateway_tool.py`, `test_gateway_worker.py`,
   `test_open_gateway.py`, `test_privacy_gate.py`, `test_translog.py` pass with `HERA_GATEWAY=python` and with
   `HERA_GATEWAY=rust`. No test file in that list is edited.
2. **Vectors for the pure parts.** A Python generator writes JSON vector files from the reference functions
   (addresses, URLs, HTTP responses). The Rust crates load the same files. The files are committed.
3. **A new parity suite**, `tests/test_gateway_native.py`: one table of scenarios (success, redirect, slow server,
   oversized body, wrong pin, non-global address, TLS 1.2 worker, truncated response, cleartext to a non-local
   host), each run through both transports against local test servers; the `SendResult` and the transmission row
   must be equal apart from the `transport` field.
4. **Test seams are a build feature, not a runtime switch.** Local test servers need a resolver override and
   permission to reach loopback. Cargo feature `test-seams` adds two `configure` fields for that. A release build
   does not contain them and rejects the fields. `hello_ok.features` lists `test-seams`; the Python client refuses
   such a binary unless the test passes `allow_test_binary=True`.
5. When the binary is absent, the native tests skip. With `HERA_REQUIRE_NATIVE=1` (set in the Rust CI job) a skip
   is a failure.

### 4.7 Allowed crates

Gateway and its libraries may depend on these and nothing else without an owner decision:

| Crate | Use | Why |
|---|---|---|
| `rustls` (with `ring`) | TLS | Memory-safe TLS. `ring` builds with a C compiler only; `aws-lc-rs` needs more tooling on members' machines. |
| `rustls-pki-types`, `rustls-pemfile` | Certificates and keys | Required by `rustls`. |
| `rustls-native-certs` | System trust store | Matches Python's default context, so the same servers are trusted. |
| `httparse` | Response head parsing | Small, widely reviewed, no I/O. |
| `serde`, `serde_json` | Frames and vectors | Standard. |
| `sha2` | Pins, digests | Standard. |
| `thiserror` | Error types | Section 6. |
| `proptest` (dev only) | Property tests | Section 6. |

Forbidden: OpenSSL and `native-tls` (C code in the key-holding process, and a system library that differs per
member), any async runtime (`tokio`, `async-std`: one exchange at a time needs none, and blocking code is easier
to read), `reqwest`, `hyper`, `ureq` (they follow their own redirect, proxy and resolver rules; HERA's rules must
be the only ones), `anyhow` in libraries, any crate that reads proxy settings from the environment.
`hera-gpu` may additionally use `libloading`. `cargo deny` enforces the list (`deny.toml`).

HTTP scope of `hera-http1`: HTTP/1.1, `Connection: close`, `Content-Length` and chunked bodies, body until close,
size caps on head and body. No keep-alive, no compression, no HTTP/2.

Redirects (amended 2026-12-02, owner decision D-REDIRECT by Connor; this replaces the earlier sentence that turned
a 3xx into `redirect_refused`): the child never follows a redirect and never acts on `Location`. A 3xx is returned
to Python as an ordinary `response`, with its status, headers and body, exactly as the Python transport returns it
(GW:1132-1138 for models; `http.client` on the tool and worker paths). The response then goes through the same
scanners and the same transmission log row as any other response. `redirect_refused` stays in the code list,
reserved and never sent. Section 12 (amendment A1) records the same change for the message schema.

---

## 5. Scope of "the CUDA stuff"

### 5.1 Rust owns now (all testable without a GPU)

| Item | Crate | How it is tested here |
|---|---|---|
| GPU probe through NVML: name, driver version, total and free memory per GPU; same fields as today's `nvidia-smi` parse (`capability.py:359`, `:611`) | `hera-gpu` | `hera-nvml-stub` is a shared library that exports the same NVML functions with scripted answers (two GPUs, zero GPUs, init error, a field reported as not available). Tests load the stub by path. A second test covers "library not found". |
| Tensor file codec: `encode`, `decode`, `layout`, `expected_size`, `encode_clean`, token sets (`dacp/tensorfile.py`) | `hera-tensor` | Vectors written by the Python reference; byte-exact both ways; property test `decode(encode(x)) == x`; every malformed input the Python tests refuse is refused. |
| Aggregation: `sub`, `norm`, `cosine`, `clip_factors`, `scale`, `mean`, `median`, `outer_step`, `aggregate_round` (`dacp/aggregate.py`) | `hera-tensor` | Vectors from Python, compared bit for bit as `f32`. The port must keep Python's order of operations and its `f32` rounding points (`fl32`, `to_e6`). No fused multiply-add, no fast-math, no SIMD reordering. |
| Digests of tensor files, checkpoints and transfer chunks (the hashing rules of `dacp/checkpoints.py` and `dhca/transfer.py`) | `hera-tensor` | Vectors from Python. Ported for the trainer's use, not for speed (section 1, fact 4). |

`capability.py` delegation: try `hera-gpu probe` first; if the binary is absent or exits non-zero, use the
existing `nvidia-smi` path. The record says which source was used. Output: one JSON object on stdout, schema
version 1, exit 0 with an empty GPU list when NVML is not installed, exit 3 on an NVML error.

Python remains the reference for DACP numerics in the verdict path. `hera-tensor` is not called from Python in
phase 1.

### 5.2 Deferred until a real GPU exists

| Item | Why deferred | Reopen when |
|---|---|---|
| Rust trainer backend for `torch-cuda` (candidate: `cudarc`, or `candle`) behind the backend interface of `dacp/trainer/core.py` | Cannot be compiled (no `nvcc`) or run here. An untested trainer in the verdict path would be the careless code the order forbids. | A member machine with an NVIDIA GPU is available to CI or to a ticket owner, and R6 is merged. |
| Rust `fake` backend proving the trainer interface | Fits no ticket in one day beside the gateway. | First ticket of the next Rust session. |
| Probing through real NVML, ROCm, Metal | Needs hardware. | Live-device loop. |

Backends in `dacp/records.py` (`mlx`, `torch-cuda`, `torch-cpu`, `fake`) are unchanged in phase 1.

---

## 6. Quality bar

Every Rust ticket is rejected at review if any item fails.

1. Edition 2024. One pinned toolchain in `rust-toolchain.toml` (1.97.0, the version verified here); that version is
   also the MSRV (`rust-version`). No nightly features.
2. `#![forbid(unsafe_code)]` at the top of every crate except `hera-gpu` and `hera-nvml-stub`. In `hera-gpu`,
   `unsafe` is allowed only in the module `nvml::ffi`; the crate root uses `#![deny(unsafe_code)]` and that module
   alone carries the `allow`. Every `unsafe` block has a `// SAFETY:` comment stating the invariant. The safe
   wrapper around `nvml::ffi` is the only caller.
3. Workspace lints, all as errors in CI: `clippy::all`, `clippy::pedantic`, plus `clippy::unwrap_used`,
   `expect_used`, `panic`, `todo`, `unimplemented`, `dbg_macro`, `print_stdout`, `print_stderr`,
   `indexing_slicing`, `arithmetic_side_effects` (in `hera-ipc`, `hera-http1`, `hera-netcheck`, `hera-tensor`),
   `missing_docs`, `missing_debug_implementations`, `unreachable_pub`. A pedantic lint may be allowed only at one
   item, with a one-line reason. No crate-wide `allow`. Tests may use `unwrap` and `expect`.
4. `rustfmt` with the default style; `max_width = 100`.
5. Errors: one `thiserror` enum per library crate; binaries convert to exit codes and frames in one function.
   No `Box<dyn Error>` in a public signature. No panic on any input from a pipe, a socket or a file.
6. Secrets: the type that holds a header value or key has no `Debug` output of its content, is not `Clone`, and
   is not serialisable. A test asserts that a known secret never appears in any frame or on stderr.
7. Readability: functions under about 50 lines; no macros of our own; generics only where two real callers
   exist; no trait with one implementation except the seams named in this file; names follow the Python source
   where a port exists, and the doc comment cites the Python function it mirrors.
8. Every public item has a doc comment that says what it does and when it refuses.
9. Tests: unit tests per module; vector tests for every ported function; `proptest` for the frame codec, the
   HTTP reader (never panics, never reads past caps), address classification, and the tensor codec round trip.
10. `cargo deny check` passes (licences, advisories, the allowed-crate list). `Cargo.lock` is committed and
    builds use `--locked`.

---

## 7. CI and shipping

Additions to `.github/workflows/ci.yml`:

| Job | Runs on | Steps |
|---|---|---|
| `rust` | macOS and Ubuntu | pinned toolchain; `cargo fmt --check`; `cargo clippy --workspace --all-targets --locked -- -D warnings`; `cargo test --workspace --locked`; `cargo deny check` |
| `native-parity` | macOS and Ubuntu, Python 3.13 | build with `--features test-seams`; `HERA_REQUIRE_NATIVE=1 HERA_GATEWAY=rust python -m pytest -q` on the gateway and capability test files |
| `no-go` | Ubuntu | fail if `git ls-files` lists `*.go`, `go.mod` or `go.sum` |
| Windows (existing, experimental) | unchanged, plus `cargo build --workspace --locked` as an informational step |

The four existing Python jobs install no Rust toolchain and still pass (`auto` falls back; native tests skip).

No maturin: nothing is a Python extension in phase 1.

Shipping in phase 1: `scripts/setup-linux.sh`, `setup-mac.sh` and `setup-windows.ps1` build from source with
`cargo build --release --locked` when `cargo` is present, and copy the two binaries to `<package>/_native/`.
When `cargo` is absent they print one line saying the Python transport will be used. Prebuilt, checksummed
binaries from a release job are a later step and need an owner decision on macOS signing (section 10).

---

## 8. Cleanup rules for this session

Allowed:

- removing dead code, with evidence in the commit message: zero references in `src/`, `tests/`, `docs/`,
  `scripts/` and `examples/`, and not an entry point or a documented name;
- merging duplicated private helpers into one;
- splitting `cli.py` (2911 lines) into a package with no behaviour change;
- renaming private names (leading underscore) for clarity;
- items already listed in `docs/dev-notes/CLEANUP-LATER.md` that meet the rules here.

Forbidden:

- any behaviour change, including output text, exit codes, log text, argument names and error messages;
- touching protected paths: `src/hera/privacy/**`, `src/hera/oracle/**`, `src/hera/sandbox.py`,
  `src/hera/dacp/{tensorfile,aggregate,checkpoints,verify}.py`, `src/hera/dhca/transfer.py`. The only exceptions
  are the gateway port's edits named in R4 and the probe edit named in R5;
- editing, deleting, skipping or loosening any existing test. A cleanup that needs a test change is not a
  cleanup; stop and report it;
- changing public names, or names that tests import or patch (`hera.cli:main` and every `hera.cli.<name>` that
  tests reference must keep working);
- adding dependencies; reformatting files not otherwise changed.

Evidence for every cleanup ticket: the pass, skip and fail counts of `python -m pytest -q -rs` are identical
before and after; `git diff --stat <base> -- tests/` is empty; the `--help` text of `hera` and of every
subcommand is byte-identical before and after.

---

## 9. Tickets

Each ticket runs in its own git worktree. A ticket edits only the files it owns. A ticket that finds it needs
another ticket's file stops and reports.

| Id | Title | Depends on | Group |
|---|---|---|---|
| R1 | Workspace scaffold and `hera-ipc` | none | A (first, alone) |
| R2 | `hera-netcheck` and `hera-http1` | R1 | B |
| R3 | `hera-gateway` child | R1 to start; R2 to finish | B |
| R4 | Python client and transport selection | R1 to start; R3 to finish | B |
| R5 | `hera-gpu`, NVML stub, `capability.py` delegation | R1 | B |
| R6 | `hera-tensor` | R1 | B |
| R7 | Parity suite and transport visibility | R3, R4 | C |
| R8 | CI jobs and installer scripts | R1 to start; R7 to finish | B, finishes in C |
| C1 | Split `cli.py` into a package | none | A (parallel with R1) |
| C2 | Dead code removal outside protected paths | none | A (parallel with R1 and C1) |
| C3 | Merge duplicated helpers | C2 | B |
| R9 | Rust trainer backend on a real GPU | R6 and hardware | deferred |

Groups: A can start now. B starts when R1 is merged. C starts when R3 and R4 are merged.

### R1. Workspace scaffold and `hera-ipc`

Owns: `rust/Cargo.toml`, `rust/Cargo.lock`, `rust/rust-toolchain.toml`, `rust/rustfmt.toml`, `rust/clippy.toml`,
`rust/deny.toml`, `rust/README.md`, `rust/crates/hera-ipc/**`, and an empty documented `lib.rs` or `main.rs` plus
`Cargo.toml` for each other crate in section 3.1 (after R1 those belong to their tickets). `.gitignore` line for
`rust/target/`.

Content: workspace lints from section 6; the frame codec of section 3.4 over any `Read` and `Write`; the message
and `Destination` types of section 3.5; the closed `failure.code` and `stage` lists; property tests.

Accept: `cd rust && cargo fmt --check && cargo clippy --workspace --all-targets --locked -- -D warnings &&
cargo test --workspace --locked && cargo deny check`.

### R2. `hera-netcheck` and `hera-http1`

Owns: `rust/crates/hera-netcheck/**`, `rust/crates/hera-http1/**`, `tests/vectors/netcheck/**`,
`tests/vectors/http1/**`, `tests/gen_native_vectors.py` (new; writes the vector files from the Python reference
functions named in section 4.1).

Accept: the R1 commands; `python tests/gen_native_vectors.py --check` reports the committed vectors are current;
every vector passes in Rust.

### R3. `hera-gateway` child

Owns: `rust/crates/hera-gateway/**`.

Content: section 4.1, the `test-seams` feature of section 4.6, the secret type of section 6 item 6. Until R2 is
merged, code against the signatures R1 documented in the two library crates.

Accept: the R1 commands; `cargo test -p hera-gateway --features test-seams --locked` including tests that start
the binary, speak frames over its pipes, and cover each scenario of section 4.6 item 3 against a local server;
the no-secret-leak test.

### R4. Python client and transport selection

Owns: `src/hera/privacy/native.py` (new), `tests/test_native_client.py` (new),
`tests/fixtures/fake_gateway_child.py` (new), and in `src/hera/privacy/gateway.py` only: the selection point in
`Gateway.__init__` and the call from `_post` into the client (section 4.4). No other line of `gateway.py`.

Content: develop against the fake child (a Python script speaking protocol 1), then against R3's binary.

Accept: `HERA_GATEWAY=python python -m pytest -q` has the same counts as the base commit;
`python -m pytest -q tests/test_native_client.py`; `git diff --stat <base> -- tests/` lists only the new files.

### R5. `hera-gpu`, NVML stub, `capability.py` delegation

Owns: `rust/crates/hera-gpu/**`, `rust/crates/hera-nvml-stub/**`, `tests/test_capability_native.py` (new), and in
`src/hera/capability.py` only the GPU detection block around lines 359 and 605 to 625.

Accept: the R1 commands; `cargo test -p hera-gpu --locked` (stub scenarios of section 5.1);
`python -m pytest -q tests/test_capability*.py` with and without `HERA_GPU_BIN` set; `python -m hera.capability`
output is unchanged on a machine with no binary.

### R6. `hera-tensor`

Owns: `rust/crates/hera-tensor/**`, `tests/vectors/dacp/**`, `tests/gen_dacp_vectors.py` (new).

Accept: the R1 commands; `python tests/gen_dacp_vectors.py --check`; every vector byte-exact in Rust; no file
under `src/hera/dacp/` changed.

### R7. Parity suite and transport visibility

Owns: `tests/test_gateway_native.py` (new), `tests/fixtures/native_servers.py` (new), and the `transport` field:
the one place in `gateway.py` that builds the transmission row detail, and the `hera doctor` line (in whatever
module C1 left the doctor command; coordinate by running after C1 is merged).

Accept: `cd rust && cargo build --locked -p hera-gateway` (the plain build, `rust/target/debug/hera-gateway`) and
`cd rust && cargo build --locked --features test-seams --target-dir target/seams` (the test-seams build, at
`rust/target/seams/debug/hera-gateway`; its own target directory keeps it from replacing the plain binary); then,
with `HERA_GATEWAY_BIN` naming the plain build,
`HERA_REQUIRE_NATIVE=1 HERA_GATEWAY=rust python -m pytest -q tests/test_gateway.py tests/test_gateway_tool.py
tests/test_gateway_worker.py tests/test_open_gateway.py tests/test_privacy_gate.py tests/test_translog.py
tests/test_gateway_native.py` passes with no skip; the same line with `HERA_GATEWAY=python` passes;
`git diff <base> -- <the six existing test files>` is empty. The six existing files run against the plain build,
and only `tests/test_gateway_native.py` runs against the seams build (`$HERA_GATEWAY_SEAMS_BIN`, whose default is
that path; the file also reads the plain build for its plain-build and doctor checks). CI's `native-parity` job
builds and runs it this way.

### R8. CI jobs and installer scripts

Owns: `.github/workflows/ci.yml`, `scripts/setup-linux.sh`, `scripts/setup-mac.sh`, `scripts/setup-windows.ps1`,
`pyproject.toml` (package data for `_native/` only), `docs/COMPATIBILITY.md`.

Accept: the workflow file parses; each `run:` line of the `rust` and `no-go` jobs succeeds locally on Linux;
`bash -n` on the two shell scripts; a fresh `scripts/setup-linux.sh` run leaves both binaries in `_native/` and
`hera doctor` reports `transport: rust`.

### C1. Split `cli.py` into a package

Owns: `src/hera/cli.py`, which becomes `src/hera/cli/` (`__init__.py` re-exports every name tests or docs use;
one module per command group). Move code; do not rewrite it.

Accept: section 8 evidence; `python -c "from hera.cli import main"`; no module in the package over 800 lines.

### C2. Dead code removal outside protected paths

Owns: every file under `src/hera/` that is not protected (section 8), not `cli.py`, not `capability.py`, and not
owned by an R ticket. Record the exact list at the start with `git ls-files`.

Accept: section 8 evidence; each removal's commit message names the symbol and the search that found no use.

### C3. Merge duplicated helpers

Owns: the same file list as C2, after C2 is merged.

Accept: section 8 evidence; each merge names the copies it replaced; no helper moves into or out of a protected
path.

### R10. Proxy support in the Rust gateway (phase 2)

Added by owner decision D-PROXY (section 4.5). Owns: `rust/crates/hera-gateway/**`, the proxy part of
`src/hera/privacy/native.py`, and a protocol amendment for the proxy setting. Content: the child honours
`HERA_HTTPS_PROXY` for remote `https` model destinations with Python's acceptance rule (`remote_proxy_for`), a
CONNECT tunnel, and TLS to the pinned server name inside it. Accept: the R7 parity scenarios plus proxy scenarios
pass with both transports; then `auto` and `rust` stop routing proxied sends to Python. Not in phase 1.

### R9. Rust trainer backend on a real GPU (deferred)

Blocked on hardware and on R6. Not to be started in this session.

---

## 10. Owner decisions still needed

1. ~~Isa's countersignature on this record.~~ Decided 2026-12-02: Isa approves; A1 confirmed.
2. Decided 2026-12-02 (D-DEFAULT): the default flips to `rust` after R7 passes on both members' machines. Original text: when `HERA_GATEWAY` changes from `auto` to `rust` by default, which makes the Rust toolchain or a prebuilt
   binary a requirement for every member. Proposed: after R7 has passed on both members' machines.
3. Prebuilt binaries: who signs and notarises the macOS build, and where releases are hosted. Until decided,
   members build from source.
4. Whether DR-RUST's rule "the normal CI jobs pass with no Rust toolchain" may be dropped when decision 2 is taken.
5. The first real GPU machine for R9, and the library (`cudarc` or `candle`) to evaluate on it.

## 11. Unverified

- Whether `rustls-native-certs` trusts exactly the same roots as Python's default context on each member's
  machine. R7's scenarios use private certificates and do not test this.
- That the Python transport's reason strings can all be reproduced from `(code, stage)`. R4 must list any that
  cannot, and stop rather than change a string.
- That NVML exports are stable across the driver versions members run. The stub proves the calling code, not
  the driver.
- Line numbers above were read on `rust-2026-12` at commit `37ce94c`.

---

## 12. Amendment A1 (2026-12-02)

**Status: architect amendment; Connor to confirm.** Sections 1 to 11 are left as written. Where this section
disagrees with them, this section applies. Ticket R1A implements it in `hera-ipc`; the doc comments in
`rust/crates/hera-ipc/src/message.rs` and `codes.rs` carry the full rules. Line numbers were read at commit
`ccc1b30`; `gateway.py` is unchanged since `37ce94c`.

### 12.1 What is added

Everything is added to protocol version 1. No existing message, field, wire name or code changes.

1. **Three parent messages**, each with an empty body.
   - `resolve` (`id: u64`, `dest: string`) asks for every address the destination's host resolves to, in resolver
     order and unjudged. A host that is an address literal answers itself.
   - `open` (`id: u64`, `dest: string`, `address: string`, `deadline_ms: u32`) asks the child to check the
     destination and the address by the destination's kind, connect to exactly that address, complete TLS and,
     for a worker, the pin check, and then hold the connection. No request byte is written. `address` stays a
     string: the child judges it, and one that does not parse is a `failure`, not a `fatal`. A `model`
     destination is refused with `invalid_request` at stage `check`. A worker whose certificate does not match
     its pin is answered by a `failure` with `pin_mismatch` at stage `handshake`. Python writes a "blocked" row
     for that case after a successful connect (GW:1210-1217), so R4's connection object must report it from
     `peer_certificate()`, not raise it from `connect()`.
   - `close` (`id: u64`) drops the held connection.
2. **Three child messages.** `resolved` (`id`, `addresses: [string]`) and `closed` (`id`) have an empty body.
   `opened` (`id`, `address: string`, `peer_cert_sha256: string or null`) carries the peer's leaf certificate in
   DER as its body, which the Python client's `peer_certificate()` returns (GW:1211).
3. **The held connection.** The child holds at most one connection. An `exchange` whose `id` and `dest` equal those
   of the held `open` uses it. `close` drops it and always answers `closed`, also when nothing is held. Any other
   `open`, a `configure`, or an `exchange` with another `id` or `dest` drops the held connection first. A
   `resolve`, answered or failed, leaves it as it is. After a `failure` that answers an `open` or an `exchange`,
   nothing is held. An `exchange` with no held connection is the one-shot path of section 3.5 (check, resolve,
   judge, connect, handshake, write, read), and model destinations always use it. It follows that the Python
   client's lock (section 3.4) covers a call's whole sequence of messages, not one message.
4. **Ten failure codes**, after the existing fifteen: `connect_refused`, `connection_reset`, `connection_closed`,
   `broken_pipe`, `certificate_invalid`, `incomplete_body`, `too_many_headers`, `line_too_long`,
   `unknown_protocol` and `invalid_chunk_size`. Each stands for one Python exception class, named in its doc
   comment. The older codes now cover what is left: `connect_failed` is any other error while connecting
   (`OSError`), `tls_failed` any other TLS error (`SSLError`), `malformed_response` is `BadStatusLine`,
   `response_too_large` is a model body over the cap, and `write_failed` and `read_failed` are other I/O errors.
5. **One rule for `may_have_arrived`**, as the pure function `hera_ipc::may_have_arrived(code, stage)`. Stage `read`
   gives true. Otherwise code `deadline` gives true, because every timeout counts as possibly arrived. Otherwise
   stage `check` or `resolve` gives false. Otherwise, at stage `connect`, `handshake` or `write`, the answer is
   false for `connect_refused`, `tls_failed`, `certificate_invalid` and `pin_mismatch`, and for
   `connection_closed` at `handshake`; it is true for every other code. This reproduces `_may_have_arrived`
   (GW:547) as Python applies it on the model path. On the tool and worker paths Python ignores the field and
   decides by where the call stood when it failed (GW:1073-1074 and GW:1088-1089; GW:1209 and GW:1231). The
   Python fake child of R4 must copy the same rule.
6. **A third `test-seams` field of `configure`**: `test_connect`, a list of `[address, socket address]` pairs, for
   example `[["203.0.113.10", "127.0.0.1:45123"]]`. A TCP connection to the first address goes to the second
   socket address instead, while the address is still judged and reported as the first. A release build refuses
   the field like any unknown field. The example's `203.0.113.10` is a documentation address: a worker accepts
   it, but the `tool` check refuses it as not global, so a tool test needs a global address.

The same ticket corrects doc comments without changing any type. `response.status` may be any status, 3xx
included, because the child never follows a redirect. `redirect_refused` is reserved and not sent in protocol 1;
the code stays so the list does not change. For a `tool` or `worker` destination, `max_response_bytes` cuts the body
the way `http.client`'s `read(n)` does, without an error; for a `model` destination a longer body is
`response_too_large`. `http` is accepted exactly when the host is loopback by the `is_loopback_url` rule, whatever
`local` says, and `local: true` with a host that is not loopback is `invalid_request`, which is checked first, as in
`add_destination` (GW:621-626). The rule follows Python's `ipaddress`, which on Python 3.13 also counts the
IPv4-mapped `::ffff:127.0.0.0/104` as loopback.

### 12.2 Why

1. **Row order.** Python writes the transmission row between connecting and sending. On the tool path, a failed
   connect gives a "sent" row whose reason ends in `NOT_DELIVERED`, and a successful connect gives the "sent" row
   before any request byte leaves (GW:1058-1079). On the worker path, the pin is checked and the row is written
   after the handshake and before the request (GW:1194-1222). A one-shot `exchange` connects and sends in one
   step, so Python could not keep that order. `resolve`, `open` and the held connection let it keep it.
2. **Python returns a 3xx.** The model path returns a 3xx as a `SendResult` with that status and body
   (GW:1132-1138), and `http.client` on the tool and worker paths does not follow redirects either. Turning a 3xx
   into `redirect_refused` would change what callers see.
3. **Reason strings are exception class names.** Python writes `transport error: ` followed by the class name of
   the exception (GW:1056, GW:1136, GW:1142, GW:1192). R4 can produce the same strings from `(code, stage)` only
   if the codes are as fine as those classes. Section 11 left this unverified. On the model path, urllib wraps
   an error raised while connecting, in the handshake or while writing, and the reason names the wrapper,
   `URLError` (GW:1140-1142). There the string depends on the stage, and the finer codes change it only at stage
   `read`. An exception without a code of its own, such as `ConnectionAbortedError`, falls under
   `connect_failed`, `tls_failed`, `write_failed` or `read_failed`, so R4 cannot reproduce its class name. That
   gap is known and rare.
4. **http to loopback, and body cuts.** Python accepts `http` exactly for a loopback URL, not by the `local` flag
   (GW:108, GW:621-626). The tool and worker paths read at most `max_response_bytes + 1` bytes and cut the rest
   (GW:1084, GW:1227), while the model path reads the whole body (GW:1131). The earlier doc comments in `hera-ipc`
   said otherwise.
5. **Local test servers and Python's own address judge.** Python judges resolved addresses itself
   (`_checked_address`, GW:799; `_checked_worker_address`, GW:1146), so it refuses a test server on loopback
   before the child is asked. `test_connect` lets the judged and reported address look remote while the connection
   reaches the local server.

### 12.3 What this supersedes

- **Section 3.5**, where `redirect_refused` is listed among the failure codes as the answer to a 3xx. The code stays
  in the list but is not sent; a 3xx is a `response`. The message tables of section 3.5 gain the messages of 12.1.
- **Section 3.5, the `local` and `max_response_bytes` rows of the `Destination` table.** `http` is accepted by the
  loopback rule of 12.1, not by `local`. The body cap cuts the body for `tool` and `worker` and fails a `model`
  exchange with `response_too_large`.
- **Section 4.4**, "connection objects forward one request as one `exchange`". A tool or worker connection object
  sends `open` when it connects, then the request as an `exchange` with the same `id`, or `close` if it is closed
  unused.
- **Section 4.6 item 4**, "Cargo feature `test-seams` adds two `configure` fields". It adds three.
- **Section 4.7, last paragraph.** Its last sentence ("A 3xx status is returned to the gateway crate, which turns
  it into `redirect_refused`") is replaced: the gateway crate returns the 3xx as a `response`. Its body cap works
  as 12.1 says: a cut for `tool` and `worker`, `response_too_large` for `model`.
- **The test-binary handling** in section 7 (the `native-parity` job) and in R7's acceptance line, which build once
  with `--features test-seams` and run every gateway test file against that build. The six existing test files of
  section 4.6 item 1 run against a plain build, because they cannot pass `allow_test_binary=True` and may not be
  edited. Only `tests/test_gateway_native.py` uses a `test-seams` build.

**Note (2026-12-03, decision 9 (R7-A)).** Taken by the planner as architect; D-PROXY already requires the row to
show the transport (section 4.5).

- (a) The transport goes into the `scanner` dict that `Gateway._log` and `Gateway._log_seq` pass to
  `translog.append`, so it lands in `scanner_json` under the key `transport`, with the value `python` or `rust`.
  Every row carries it, sent and blocked alike. No schema change and no new column; the row is still written
  before any request byte.
- (b) The value is `native.transport_for(dest)` when the gateway has a native transport attached, and `python`
  otherwise. It never comes from `self.native is not None` alone, so a send that `HERA_HTTPS_PROXY` applies to
  under `auto` says `python`. A row for an unknown destination, which reaches no transport, says `rust` when the
  native transport is attached.
- (c) R4's 21 whole-row comparisons in `tests/test_native_client.py` compare the rows of the two transports with
  only the `transport` key removed from `scanner_json` on both sides. Each comparison also checks the transport
  value on each side, and that each side's hash chain verifies as written; `prev_hash` and `this_hash` are then
  recomputed without the key, so every other field, hashes included, is still compared. The tests are stricter,
  not looser.
- (d) The ten strict xfails `TRANSPORT_FIELD_PENDING` in `tests/test_gateway_native.py` are removed; those tests
  pass.
- (e) Rows that reach no transport name the child's when a native transport is attached: a send to an unknown
  destination (`carries({})`, so `rust`), an `https://` `HERA_HTTPS_PROXY` under `auto` (`ProxyUnsupported`, which
  `_post` refuses before either transport is chosen; no byte is sent), and a remote URL that `urlsplit` rejects
  while `HERA_HTTPS_PROXY` is set. `transport_for` treats each of these as "no proxy" and never raises, so the row
  is always written (integration review of R7-A). Under `HERA_GATEWAY=rust` with no usable child, and under an
  unknown `HERA_GATEWAY` value, the unavailable `NativeTransport(None)` is attached and rows say `rust`: nothing
  falls back to Python. "When a native client exists" in (b) means "when a native transport is attached".
