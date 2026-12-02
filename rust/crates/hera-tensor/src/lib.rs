//! DACP tensor file codec, aggregation and digests.
//!
//! A port of `src/hera/dacp/tensorfile.py`, `aggregate.py` and the hashing rules of
//! `dacp/checkpoints.py` and `dhca/transfer.py` (DR-RUST-2 section 5.1). The Python code stays the
//! reference; vectors it writes must match byte for byte and, for aggregation, bit for bit as
//! `f32`, keeping Python's order of operations. This crate is a placeholder created by ticket R1;
//! ticket R6 implements it. It has no Python binding in phase 1.

#![forbid(unsafe_code)]
#![deny(clippy::arithmetic_side_effects)]
