//! A test-only shared library that imitates NVML with scripted answers.
//!
//! `hera-gpu` loads this library by path in its tests (`hera-gpu probe --nvml-lib <path>`), so
//! the whole NVML calling code runs without a GPU or an NVIDIA driver (DR-RUST-2 section 5.1).
//! It exports the seven NVML functions `hera-gpu` calls, with NVML's C signatures, and answers
//! from the script named by the environment variable [`SCRIPT_ENV`]:
//!
//! | Value | Answers |
//! |---|---|
//! | `two-gpus` (also when unset) | two GPUs, every field present |
//! | `zero-gpus` | NVML works and reports no GPU |
//! | `init-error` | `nvmlInit_v2` fails with "driver not loaded" |
//! | `field-not-available` | two GPUs; the driver version and the second GPU's memory are "not supported" |
//! | `name-not-available` | one GPU whose name is "not supported" |
//!
//! Any other value makes `nvmlInit_v2` fail with NVML's "unknown error", so a misspelt script
//! name cannot pass for a working one.
//!
//! The stub proves the calling code, not the driver: it says nothing about which NVML versions
//! export these functions on members' machines (section 11).
//!
//! `unsafe` is denied in the crate and allowed only in [`exports`], where the C functions write
//! through the pointers their callers pass (section 6 item 2).

#![deny(unsafe_code)]

#[allow(unsafe_code)]
pub mod exports;
mod script;

pub use script::SCRIPT_ENV;
