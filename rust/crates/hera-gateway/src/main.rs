//! `hera-gateway`: the child process that holds the keys and opens every outbound connection.
//!
//! Python starts it with three pipes and speaks the frame protocol of `hera-ipc` on stdin and
//! stdout (DR-RUST-2 sections 3.4 and 3.5). This binary is a placeholder created by ticket R1;
//! ticket R3 implements it (sections 4.1, 4.6 and 9). Until then it exits at once with status 2,
//! the status the protocol reserves for a fatal error, so no caller can mistake it for a working
//! gateway.

#![forbid(unsafe_code)]

use std::process::ExitCode;

fn main() -> ExitCode {
    ExitCode::from(2)
}
