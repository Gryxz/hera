//! The crate's single error type.

use crate::codes::FatalCode;
use crate::frame::{MAX_BODY_LEN, MAX_HEADER_LEN};

/// Why a frame could not be read, written or decoded.
///
/// No variant carries text taken from the input: a header may hold a secret header value, and
/// these errors are written to stderr and turned into `fatal` frames. Positions (line and column
/// in the header JSON) are kept because they help debugging and reveal nothing.
#[derive(Debug, thiserror::Error)]
pub enum IpcError {
    /// Reading from or writing to the pipe failed.
    #[error("pipe I/O failed: {0}")]
    Io(#[from] std::io::Error),

    /// The stream ended after the start of a frame and before its end.
    #[error("the stream ended inside a frame")]
    Truncated,

    /// The header length is zero or over [`MAX_HEADER_LEN`].
    #[error("header length {len} is outside 1..={MAX_HEADER_LEN}")]
    HeaderLength {
        /// The length that was announced or requested.
        len: u64,
    },

    /// The body length is over [`MAX_BODY_LEN`].
    #[error("body length {len} is over {MAX_BODY_LEN}")]
    BodyTooLarge {
        /// The length that was announced or requested.
        len: u64,
    },

    /// The header bytes are not valid UTF-8.
    #[error("the message header is not valid UTF-8")]
    InvalidUtf8,

    /// The header is not one valid JSON value.
    #[error("the message header is not valid JSON (line {line}, column {column})")]
    InvalidJson {
        /// Line of the error in the header, counted from 1.
        line: usize,
        /// Column of the error in the header, counted from 1.
        column: usize,
    },

    /// The header is valid JSON but not an object with a string field `type`.
    #[error("the message header is not a JSON object with a string field `type`")]
    MissingType,

    /// The `type` is not one this side of the pipe accepts.
    #[error("the message type is not one this side of the pipe accepts")]
    UnknownType,

    /// The header does not match the schema of its `type`: an unknown, missing, duplicated or
    /// mistyped field.
    ///
    /// Both positions are 0 for every protocol 1 message: the messages are internally tagged
    /// enums, which serde buffers before it checks the schema, so `serde_json` reports none.
    #[error("the message header does not match its type's schema (line {line}, column {column})")]
    InvalidMessage {
        /// Line of the error in the header, counted from 1; 0 when the decoder reports no
        /// position.
        line: usize,
        /// Column of the error in the header, counted from 1; 0 when the decoder reports no
        /// position.
        column: usize,
    },

    /// A message whose body must be empty came with body bytes.
    #[error("a `{message_type}` message must have an empty body")]
    UnexpectedBody {
        /// The `type` of the message.
        message_type: &'static str,
    },

    /// A destination in a `configure` message is well-formed JSON but inconsistent.
    #[error("destination {index} in `configure` is invalid: {reason}")]
    InvalidDestination {
        /// Position of the destination in the `destinations` list, counted from 0.
        index: usize,
        /// What is wrong, in a fixed phrase that never quotes the input.
        reason: &'static str,
    },

    /// A message header could not be encoded as JSON.
    #[error("the message header could not be encoded as JSON")]
    Encode,
}

impl IpcError {
    /// The `fatal.code` the gateway child reports before it exits because of this error.
    #[must_use]
    pub fn fatal_code(&self) -> FatalCode {
        match self {
            Self::Io(_) => FatalCode::IoError,
            Self::Truncated => FatalCode::TruncatedFrame,
            Self::HeaderLength { .. } | Self::BodyTooLarge { .. } => FatalCode::FrameLength,
            Self::InvalidUtf8 => FatalCode::InvalidUtf8,
            Self::InvalidJson { .. } => FatalCode::InvalidJson,
            Self::UnknownType => FatalCode::UnknownType,
            Self::MissingType
            | Self::InvalidMessage { .. }
            | Self::UnexpectedBody { .. }
            | Self::InvalidDestination { .. } => FatalCode::InvalidMessage,
            Self::Encode => FatalCode::InternalError,
        }
    }
}
