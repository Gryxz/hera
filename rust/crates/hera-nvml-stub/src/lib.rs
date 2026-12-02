//! A test-only shared library that imitates NVML with scripted answers.
//!
//! It will export the NVML functions `hera-gpu` calls and answer from a script chosen by the
//! test: two GPUs, zero GPUs, an init error, a field reported as not available (DR-RUST-2 section
//! 5.1). This crate is a placeholder created by ticket R1; ticket R5 implements it, sets its crate
//! type to a C dynamic library, and replaces the rule below with the narrower one of section 6
//! item 2. Until then no `unsafe` is allowed at all.

#![forbid(unsafe_code)]
