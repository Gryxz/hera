//! `hera-gpu`: a one-shot GPU probe through NVML.
//!
//! `hera-gpu probe` prints one JSON object (schema version 1) on stdout: exit 0 with an empty GPU
//! list when NVML is not installed, exit 3 on an NVML error (DR-RUST-2 section 5.1). This binary
//! is a placeholder created by ticket R1; ticket R5 implements it. Until then it exits at once with
//! status 3, so `capability.py` falls back to `nvidia-smi` as it would for any probe error.
//!
//! When R5 adds the module `nvml::ffi`, the crate root changes to `#![deny(unsafe_code)]` and only
//! that module carries the `allow` (section 6 item 2). Until then no `unsafe` is allowed at all.

#![forbid(unsafe_code)]

use std::process::ExitCode;

fn main() -> ExitCode {
    ExitCode::from(3)
}
