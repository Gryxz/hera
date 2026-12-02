//! Typed messages of protocol version 1 and the functions that read and write them as frames
//! (DR-RUST-2 section 3.5).
//!
//! A header is decoded in four steps, each with its own error, so the `fatal` code says what was
//! wrong: UTF-8 ([`IpcError::InvalidUtf8`]), JSON syntax ([`IpcError::InvalidJson`]), the `type`
//! ([`IpcError::MissingType`], [`IpcError::UnknownType`]), then the schema of that type
//! ([`IpcError::InvalidMessage`]). Unknown fields are refused at every level.

use std::io::{Read, Write};

use serde::de::DeserializeOwned;
use serde::{Deserialize, Serialize};

use crate::codes::{FailureCode, FatalCode, Stage};
use crate::destination::Destination;
use crate::error::IpcError;
use crate::frame::{RawFrame, read_frame, write_frame};

/// The protocol version this crate speaks, sent in `hello` and `hello_ok`.
pub const PROTOCOL_VERSION: u32 = 1;

/// The `type` values the parent may send.
const PARENT_TYPES: [&str; 4] = ["hello", "configure", "exchange", "shutdown"];

/// The `type` values the child may send.
const CHILD_TYPES: [&str; 5] = ["hello_ok", "configured", "response", "failure", "fatal"];

/// A message from the parent (Python) to the gateway child.
///
/// Only decoded, never encoded, by this crate: `configure` carries secret values, which must
/// not be serialisable.
#[derive(Debug, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
pub enum ParentMessage {
    /// Opens the conversation. Body: empty.
    Hello {
        /// The protocol version the parent speaks; the child answers `hello_ok` only for
        /// [`PROTOCOL_VERSION`].
        proto: u32,
    },
    /// Replaces the whole set of destinations. Body: empty.
    Configure(Configure),
    /// Sends one request. Body: the request bytes.
    Exchange(Exchange),
    /// Asks the child to exit cleanly. Body: empty.
    ///
    /// Written `Shutdown {}` rather than `Shutdown` on purpose: serde ignores extra fields on a
    /// unit variant of an internally tagged enum, and an empty struct variant refuses them.
    Shutdown {},
}

impl ParentMessage {
    /// The message's `type` as it appears on the wire.
    #[must_use]
    pub fn type_name(&self) -> &'static str {
        match self {
            Self::Hello { .. } => "hello",
            Self::Configure(_) => "configure",
            Self::Exchange(_) => "exchange",
            Self::Shutdown {} => "shutdown",
        }
    }

    /// Whether this message type carries a body. Only `exchange` does.
    fn takes_body(&self) -> bool {
        matches!(self, Self::Exchange(_))
    }
}

/// The header of a `configure` message.
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Configure {
    /// The complete new set of destinations. Names are unique.
    pub destinations: Vec<Destination>,

    /// Test builds only: host names answered from this list instead of the system resolver,
    /// as `[host, address]` pairs; a host may appear more than once (section 4.6 item 4).
    #[cfg(feature = "test-seams")]
    #[serde(default)]
    pub test_resolve: Vec<(String, std::net::IpAddr)>,

    /// Test builds only: allows non-`local` destinations to reach loopback addresses, so local
    /// test servers can stand in for remote ones (section 4.6 item 4).
    #[cfg(feature = "test-seams")]
    #[serde(default)]
    pub test_allow_loopback: bool,
}

impl Configure {
    /// Checks every destination with [`Destination::problem`], and that no name is used twice.
    ///
    /// # Errors
    ///
    /// [`IpcError::InvalidDestination`] for the first destination that fails, with its index
    /// and a fixed reason.
    pub fn check(&self) -> Result<(), IpcError> {
        for (index, destination) in self.destinations.iter().enumerate() {
            if let Some(reason) = destination.problem() {
                return Err(IpcError::InvalidDestination { index, reason });
            }
            let mut earlier = self.destinations.iter().take(index);
            if earlier.any(|other| other.name == destination.name) {
                return Err(IpcError::InvalidDestination {
                    index,
                    reason: "name is used twice",
                });
            }
        }
        Ok(())
    }
}

/// The HTTP method of an exchange.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize)]
pub enum Method {
    /// `GET`.
    #[serde(rename = "GET")]
    Get,
    /// `POST`.
    #[serde(rename = "POST")]
    Post,
}

impl Method {
    /// The method as written in a request line.
    #[must_use]
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Get => "GET",
            Self::Post => "POST",
        }
    }
}

/// The header of an `exchange` message: one request to one configured destination.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Exchange {
    /// Chosen by the parent; echoed in the `response` or `failure` that ends this exchange.
    pub id: u64,
    /// The `name` of a configured destination.
    pub dest: String,
    /// `GET` or `POST`.
    pub method: Method,
    /// Path and query; must start with the destination's `path_prefix`.
    pub target: String,
    /// Header name and value pairs to send. Never secrets: the child adds those itself.
    pub headers: Vec<(String, String)>,
    /// Deadline for the whole exchange, in milliseconds. The destination's `timeout_ms` caps it.
    pub deadline_ms: u32,
}

/// A message from the gateway child to the parent.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
pub enum ChildMessage {
    /// Answers `hello`. Body: empty.
    HelloOk {
        /// The protocol version the child speaks.
        proto: u32,
        /// The child's version, for `hera doctor`.
        version: String,
        /// Build features, for example `test-seams`; Python refuses a test build unless a test
        /// allows it.
        features: Vec<String>,
    },
    /// Answers `configure` with the names now configured. Body: empty.
    Configured {
        /// The destination names, in the order they were given.
        names: Vec<String>,
    },
    /// An exchange ended with an HTTP response. Body: the response bytes.
    Response(ExchangeResponse),
    /// An exchange ended without a usable response. Body: empty.
    Failure(ExchangeFailure),
    /// The child is about to exit with status 2. Body: empty. Always the last frame.
    Fatal {
        /// Why.
        code: FatalCode,
    },
}

impl ChildMessage {
    /// The message's `type` as it appears on the wire.
    #[must_use]
    pub fn type_name(&self) -> &'static str {
        match self {
            Self::HelloOk { .. } => "hello_ok",
            Self::Configured { .. } => "configured",
            Self::Response(_) => "response",
            Self::Failure(_) => "failure",
            Self::Fatal { .. } => "fatal",
        }
    }

    /// Whether this message type carries a body. Only `response` does.
    fn takes_body(&self) -> bool {
        matches!(self, Self::Response(_))
    }
}

/// The header of a `response` message.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ExchangeResponse {
    /// The `id` of the exchange this answers.
    pub id: u64,
    /// The HTTP status code. Never 3xx: those become a `redirect_refused` failure.
    pub status: u16,
    /// Response header name and value pairs, in the order received.
    pub headers: Vec<(String, String)>,
    /// The address actually connected to, for the transmission log.
    pub address: String,
    /// SHA-256 of the peer's certificate (DER) as 64 lower-case hex digits; `null` for `http`.
    pub peer_cert_sha256: Option<String>,
}

/// The header of a `failure` message.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ExchangeFailure {
    /// The `id` of the exchange this answers.
    pub id: u64,
    /// What went wrong.
    pub code: FailureCode,
    /// The step it went wrong in.
    pub stage: Stage,
    /// True once any request byte may have left the machine, as `_may_have_arrived` in
    /// `gateway.py`: the request may have been received, and billed, anyway.
    pub may_have_arrived: bool,
}

/// A decoded frame from the parent: its message and its body.
#[derive(Debug)]
pub struct ParentFrame {
    /// The decoded header.
    pub message: ParentMessage,
    /// The body; empty unless `message` is an `exchange`.
    pub body: Vec<u8>,
}

impl ParentFrame {
    /// Decodes a raw frame from the parent.
    ///
    /// Refuses everything section 3.4 refuses: invalid UTF-8, invalid JSON, an unknown `type`,
    /// an unknown or missing field, a body on a message that takes none, and a `configure` that
    /// fails [`Configure::check`]. The `proto` of `hello` is not checked here; the gateway
    /// answers a wrong version itself.
    ///
    /// # Errors
    ///
    /// The [`IpcError`] variant that names the first problem found.
    pub fn decode(frame: RawFrame) -> Result<Self, IpcError> {
        let message: ParentMessage = decode_header(&frame.header, &PARENT_TYPES)?;
        if !message.takes_body() && !frame.body.is_empty() {
            return Err(IpcError::UnexpectedBody {
                message_type: message.type_name(),
            });
        }
        if let ParentMessage::Configure(configure) = &message {
            configure.check()?;
        }
        Ok(Self {
            message,
            body: frame.body,
        })
    }
}

/// A decoded frame from the child: its message and its body.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ChildFrame {
    /// The decoded header.
    pub message: ChildMessage,
    /// The body; empty unless `message` is a `response`.
    pub body: Vec<u8>,
}

impl ChildFrame {
    /// Decodes a raw frame from the child, with the same strictness as [`ParentFrame::decode`].
    ///
    /// # Errors
    ///
    /// The [`IpcError`] variant that names the first problem found.
    pub fn decode(frame: RawFrame) -> Result<Self, IpcError> {
        let message: ChildMessage = decode_header(&frame.header, &CHILD_TYPES)?;
        if !message.takes_body() && !frame.body.is_empty() {
            return Err(IpcError::UnexpectedBody {
                message_type: message.type_name(),
            });
        }
        Ok(Self {
            message,
            body: frame.body,
        })
    }
}

/// Reads and decodes one frame from the parent. `Ok(None)` at a clean end of input.
///
/// # Errors
///
/// Any error of [`read_frame`] or [`ParentFrame::decode`].
pub fn read_parent_frame(reader: &mut impl Read) -> Result<Option<ParentFrame>, IpcError> {
    read_frame(reader)?.map(ParentFrame::decode).transpose()
}

/// Reads and decodes one frame from the child. `Ok(None)` at a clean end of input.
///
/// The gateway itself never calls this; tests and tools that drive the child do.
///
/// # Errors
///
/// Any error of [`read_frame`] or [`ChildFrame::decode`].
pub fn read_child_frame(reader: &mut impl Read) -> Result<Option<ChildFrame>, IpcError> {
    read_frame(reader)?.map(ChildFrame::decode).transpose()
}

/// Encodes one child message with its body and writes it as one frame, then flushes.
///
/// Refuses a body on a message that takes none, before writing anything.
///
/// # Errors
///
/// [`IpcError::UnexpectedBody`], [`IpcError::Encode`], or any error of [`write_frame`].
pub fn write_child_frame(
    writer: &mut impl Write,
    message: &ChildMessage,
    body: &[u8],
) -> Result<(), IpcError> {
    if !message.takes_body() && !body.is_empty() {
        return Err(IpcError::UnexpectedBody {
            message_type: message.type_name(),
        });
    }
    let header = serde_json::to_vec(message).map_err(|_| IpcError::Encode)?;
    write_frame(writer, &header, body)
}

/// Decodes a header in the four steps described in the module documentation.
///
/// `known_types` lists the `type` values this side accepts; anything else is
/// [`IpcError::UnknownType`] even if the other side may send it.
fn decode_header<T: DeserializeOwned>(header: &[u8], known_types: &[&str]) -> Result<T, IpcError> {
    let text = std::str::from_utf8(header).map_err(|_| IpcError::InvalidUtf8)?;

    let value: serde_json::Value =
        serde_json::from_str(text).map_err(|err| IpcError::InvalidJson {
            line: err.line(),
            column: err.column(),
        })?;

    let message_type = value
        .as_object()
        .and_then(|object| object.get("type"))
        .and_then(serde_json::Value::as_str)
        .ok_or(IpcError::MissingType)?;
    if !known_types.contains(&message_type) {
        return Err(IpcError::UnknownType);
    }

    // Parsed again from the text, not from `value`, so a schema error keeps its position.
    serde_json::from_str(text).map_err(|err| IpcError::InvalidMessage {
        line: err.line(),
        column: err.column(),
    })
}
