//! Integration tests of the `hera-gateway` binary (DR-RUST-2 sections 4.6 item 3 and 9, ticket
//! R3). Each test starts the built binary, speaks frames over its pipes with `hera-ipc`, and
//! checks at the end that the destinations' secret appeared neither on stdout nor on stderr.
//!
//! `protocol` runs in every build: message order, fatal codes, exit codes, a loopback `http`
//! exchange, and a release build refusing the test fields. `scenarios` needs the `test-seams`
//! feature, because it reaches local TLS servers through `test_resolve` and `test_connect`:
//! `cargo test -p hera-gateway --features test-seams`.

#[cfg(test)]
mod protocol;
#[cfg(test)]
mod scenarios;
#[cfg(test)]
mod servers;
#[cfg(test)]
mod support;
