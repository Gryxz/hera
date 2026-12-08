//! Frame codec and message types for the pipe between HERA's Python process and the
//! `hera-gateway` child (DR-RUST-2 sections 3.4 and 3.5, protocol version 1).
//!
//! Every message, in both directions, is one frame:
//!
//! ```text
//! u32 big-endian   header_len   1 ..= 65_536
//! header_len bytes              UTF-8 JSON object, the message header
//! u32 big-endian   body_len     0 ..= 16_777_216
//! body_len bytes                opaque bytes
//! ```
//!
//! The crate has three layers:
//!
//! - [`frame`]: raw frames over any [`std::io::Read`] and [`std::io::Write`], with the length
//!   limits enforced before any large allocation;
//! - [`message`]: the typed messages. Headers are parsed strictly: an unknown `type` or an unknown
//!   field is refused, so a misspelt field cannot silently switch a check off;
//! - [`codes`]: the closed lists of `failure.code`, `failure.stage` and `fatal.code` values, and
//!   [`may_have_arrived`], the one rule for a failure's `may_have_arrived` field.
//!
//! [`SecretValue`] holds the value of a secret header. It cannot be printed, cloned or
//! serialised, and no error in this crate ever contains input text, so a key that arrives in a
//! `configure` frame cannot leak through a log line or a reply.

#![forbid(unsafe_code)]
#![deny(clippy::arithmetic_side_effects)]

pub mod codes;
pub mod destination;
mod error;
pub mod frame;
pub mod message;
mod secret;

pub use codes::{FailureCode, FatalCode, Stage, may_have_arrived};
pub use destination::{Destination, DestinationKind, Scheme, WorkerTls};
pub use error::IpcError;
pub use frame::{MAX_BODY_LEN, MAX_HEADER_LEN, RawFrame, read_frame, write_frame};
pub use message::{
    ChildFrame, ChildMessage, Configure, Exchange, ExchangeFailure, ExchangeResponse, Method, Open,
    Opened, PROTOCOL_VERSION, ParentFrame, ParentMessage, Resolve, TEST_SEAMS, read_child_frame,
    read_parent_frame, write_child_frame,
};
pub use secret::SecretValue;
