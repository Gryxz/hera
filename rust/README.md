# HERA native code (Rust)

Design and rules: [`docs/dev-notes/DR-RUST-2.md`](../docs/dev-notes/DR-RUST-2.md). Read sections 3
(layout and the Python boundary), 4.7 (allowed crates) and 6 (quality bar) before changing anything.

Nothing here is needed to run HERA today: with no binary built, the Python transport is used.

## Crates

| Crate | What it is | Ticket |
|---|---|---|
| `hera-ipc` | Frame codec and message types of the gateway pipe protocol | R1 |
| `hera-netcheck` | Address and URL classification (pure) | R2 |
| `hera-http1` | HTTP/1.1 request writer and response reader (pure, no sockets) | R2 |
| `hera-gateway` | The gateway child, binary `hera-gateway` | R3 |
| `hera-gpu` | GPU probe through NVML, binary `hera-gpu` | R5 |
| `hera-nvml-stub` | Test-only library that imitates NVML | R5 |
| `hera-tensor` | DACP tensor file codec, aggregation, digests | R6 |

Crate names are fixed. Do not add crates.

## Build and check

The toolchain is pinned in `rust-toolchain.toml` (1.97.0); `rustup` picks it up in this directory.

```
cd rust
cargo fmt --check
cargo clippy --workspace --all-targets --locked -- -D warnings
cargo test --workspace --locked
cargo deny check
```

`cargo deny` is installed once with `cargo install cargo-deny --locked`.

To test the gateway against local servers, build with the test seams (section 4.6 item 4, as
amended by section 12). They add three `configure` fields: `test_resolve` answers host names from
a list, `test_allow_loopback` lets a non-local destination reach loopback, and `test_connect`
sends the TCP connection for one address to a local socket address while that address is still
the one judged and reported. A build without the feature refuses all three like any unknown field.

```
cargo test --workspace --locked --features hera-gateway/test-seams
```

Also run `cargo test --workspace --locked --features hera-ipc/test-seams` to verify that
the production gateway still rejects test fields when Cargo enables them in the IPC library alone.

A build with `test-seams` reports it in `hello_ok.features`, and the Python client refuses such a
binary outside tests. Only `tests/test_gateway_native.py` uses a test-seams build; the six existing
gateway test files run against a plain build.

## Rules in short

- `#![forbid(unsafe_code)]` in every crate except `hera-gpu` (only its `nvml::ffi` module) and
  `hera-nvml-stub`.
- Workspace lints are errors: `clippy::pedantic`, no `unwrap`/`expect`/`panic` outside tests,
  no indexing, documented public items. `hera-ipc`, `hera-http1`, `hera-netcheck` and
  `hera-tensor` also deny `clippy::arithmetic_side_effects`.
- One `thiserror` enum per library crate. No panic on input from a pipe, socket or file.
- Dependencies only from the list in section 4.7; `deny.toml` holds the complete allowed set.
- Secret header values live in `hera_ipc::SecretValue`: no `Debug` content, not `Clone`, not
  serialisable.
