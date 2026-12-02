//! Address and URL classification for the HERA gateway child.
//!
//! Pure functions, no I/O. This crate is a placeholder created by ticket R1; ticket R2 implements
//! it (DR-RUST-2 sections 4.1 and 9). The Python functions in `src/hera/privacy/gateway.py` are the
//! specification, and R2's vector files prove the port matches them.
//!
//! # Planned public interface
//!
//! Ticket R3 codes against these signatures until R2 is merged. Names follow the Python source;
//! address arguments are strings, as in Python, so that unparseable and scoped (`%`) inputs are
//! classified exactly as the reference classifies them.
//!
//! | Rust (planned) | Python specification |
//! |---|---|
//! | `pub fn is_global_address(address: &str) -> bool` | `is_global_address` |
//! | `pub fn is_local_address(address: &str) -> bool` | `is_local_address` |
//! | `pub fn ipv4_form(address: std::net::IpAddr) -> std::net::IpAddr` | `_ipv4_form` |
//! | `pub fn is_loopback_url(url: &str) -> bool` | `is_loopback_url` |
//! | `pub fn tool_url_problem(url: &str) -> Option<UrlProblem>` | `tool_url_problem` |
//! | `pub fn worker_url_problem(url: &str) -> Option<UrlProblem>` | `worker_url_problem` |
//!
//! `UrlProblem` is a closed enum whose `as_str` returns the exact Python reason string (for
//! example `"scheme must be https"`), so Python can compare reasons without a translation table.

#![forbid(unsafe_code)]
#![deny(clippy::arithmetic_side_effects)]
