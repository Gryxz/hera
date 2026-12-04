//! DACP tensor file codec, aggregation and digests.
//!
//! A port of `src/hera/dacp/tensorfile.py`, `aggregate.py` and the hashing rules of
//! `dacp/checkpoints.py` and `dhca/transfer.py` (DR-RUST-2 section 5.1). The Python code stays the
//! reference: the vector files `tests/gen_dacp_vectors.py` writes from it must match byte for
//! byte and, for aggregation, bit for bit as `f32`, keeping Python's order of operations. This
//! crate has no Python binding in phase 1; its consumer is a future Rust trainer.
//!
//! - [`tensorfile`]: `HDT1` tensor files ([`encode`], [`decode`], [`layout`], ...);
//! - [`tokens`]: `HTK1` token files;
//! - [`aggregate`]: the aggregation maths of a round;
//! - [`float`]: the `CPython` float operations the aggregation relies on (`struct.pack("<f")`,
//!   `round`, `math.fsum`, `sorted`, `statistics.median`);
//! - [`digest`]: content hashes, transfer slices and checkpoint bundles.
//!
//! Every refusal is a [`TensorError`] whose message is Python's.
//!
//! Where Python's integers are unbounded, this crate uses fixed types and says so: sizes are
//! `u128`, which holds every size the format admits, and a `to_e6` result beyond `i64` is a
//! Rust-only refusal. Sorting 64 or more floats that include a NaN is refused too (see
//! [`float::sorted_floats`]).

#![forbid(unsafe_code)]
#![deny(clippy::arithmetic_side_effects)]

pub mod aggregate;
pub mod digest;
mod error;
pub mod float;
mod header;
pub mod tensorfile;
pub mod tokens;

pub use error::TensorError;
pub use tensorfile::{
    Layout, Tensor, Tensors, all_finite, decode, encode, encode_clean, expected_size, flat, layout,
    zeros_like,
};
pub use tokens::{Example, TokenSets, decode_tokens, encode_tokens, select};
