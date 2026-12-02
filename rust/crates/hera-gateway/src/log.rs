//! Log lines on stderr (DR-RUST-2 section 3.4).
//!
//! Each line is a fixed phrase filled in only with codes, message types, ids and destination
//! names. No function here takes a header value, a target, a body or an error from the network,
//! so nothing secret can reach stderr through this module (section 6 item 6). A line that cannot
//! be written is dropped: logging never stops the gateway.

use std::io::{self, Write};

use hera_ipc::{FatalCode, IpcError};

use crate::failure::Failure;

/// Writes one line, prefixed with the program name.
fn line(text: std::fmt::Arguments<'_>) {
    let _ = writeln!(io::stderr().lock(), "hera-gateway: {text}");
}

/// A `resolve`, `open` or `exchange` ended with a `failure`.
///
/// `destination` is the configured destination's name, or `None` when the message named none
/// that is configured (the unknown name is not logged).
pub(crate) fn failed(
    message_type: &'static str,
    id: u64,
    destination: Option<&str>,
    failure: Failure,
) {
    let code = failure.code.as_str();
    let stage = failure.stage.as_str();
    match destination {
        Some(name) => line(format_args!(
            "{message_type} {id} to {name} failed: {code} at {stage}"
        )),
        None => line(format_args!(
            "{message_type} {id} failed: {code} at {stage}"
        )),
    }
}

/// The child is about to send `fatal` and exit with status 2. `cause` is the frame error that
/// led there, if any; `IpcError` never holds input text.
pub(crate) fn fatal(code: FatalCode, cause: Option<&IpcError>) {
    let code = code.as_str();
    match cause {
        Some(cause) => line(format_args!("fatal {code}: {cause}")),
        None => line(format_args!("fatal {code}")),
    }
}
