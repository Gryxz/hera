//! Address and URL classification for the HERA gateway child (DR-RUST-2 sections 4.1 and 9).
//!
//! Pure functions, no I/O. The Python functions in `src/hera/privacy/gateway.py` are the
//! specification, together with what they call in Python 3.13: `ipaddress.ip_address` and its
//! properties, and `urllib.parse.urlsplit`. The vector files under `tests/vectors/netcheck/`,
//! written by `tests/gen_native_vectors.py` from the Python code, prove that this crate decides
//! every case they hold exactly as Python does.
//!
//! | Rust | Python specification |
//! |---|---|
//! | [`is_global_address`] | `is_global_address` |
//! | [`is_local_address`] | `is_local_address` |
//! | [`ipv4_form`] | `_ipv4_form` |
//! | [`parse_address`] | `ipaddress.ip_address`, with scoped addresses refused |
//! | [`is_loopback_host`] | the host half of `is_loopback_url` |
//! | [`is_loopback_url`] | `is_loopback_url` |
//! | [`tool_url_problem`] | `tool_url_problem` |
//! | [`worker_url_problem`] | `worker_url_problem` |
//!
//! Address arguments are strings, as in Python, so that unparseable and scoped (`%zone`) inputs
//! are classified exactly as the reference classifies them. [`UrlProblem::as_str`] returns the
//! exact Python reason string.
//!
//! `std::net`'s parser is not used for classification: it differs from `ipaddress` (it refuses
//! `%zone` suffixes, for example). This crate has its own parser, checked against the vectors.

#![forbid(unsafe_code)]
#![deny(clippy::arithmetic_side_effects)]

mod address;
mod error;
mod networks;
mod rules;
mod url;

pub use address::{ipv4_form, is_global_address, is_local_address, parse_address};
pub use error::NetcheckError;
pub use rules::{
    UrlProblem, is_loopback_host, is_loopback_url, tool_url_problem, worker_url_problem,
};
