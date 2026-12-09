//! Typed messages of protocol version 1 and the functions that read and write them as frames
//! (DR-RUST-2 section 3.5).
//!
//! A header is decoded in four steps, each with its own error, so the `fatal` code says what was
//! wrong: UTF-8 ([`IpcError::InvalidUtf8`]), JSON syntax ([`IpcError::InvalidJson`]), the `type`
//! ([`IpcError::MissingType`], [`IpcError::UnknownType`]), then the schema of that type
//! ([`IpcError::InvalidMessage`]). Unknown fields are refused at every level.
//!
//! # Two-step exchanges (amendment A1)
//!
//! Python writes a call's transmission row after the connection is open (TCP, TLS and, for a
//! worker, the pin check) and before any request byte leaves (`_call_tool` and `_post_worker` in
//! `gateway.py`). Besides the one-shot `exchange`, the parent can therefore split a call into
//! steps, each answered by its own message or by a `failure` with the same `id`:
//!
//! 1. `resolve`, answered by `resolved`: the addresses of the destination's host, which Python
//!    judges itself;
//! 2. `open`, answered by `opened`: a connection to one of them, which the child holds;
//! 3. `exchange` with the `id` of that `open`, answered by `response`: the request is written on
//!    the held connection. Or `close`, answered by `closed`, to drop it unused.
//!
//! [`Open`] states the rules for the held connection.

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
const PARENT_TYPES: [&str; 7] = [
    "hello",
    "configure",
    "exchange",
    "shutdown",
    "resolve",
    "open",
    "close",
];

/// The `type` values the child may send.
const CHILD_TYPES: [&str; 8] = [
    "hello_ok",
    "configured",
    "response",
    "failure",
    "fatal",
    "resolved",
    "opened",
    "closed",
];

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
    /// Asks for the addresses of a destination's host. Body: empty.
    Resolve(Resolve),
    /// Opens and holds a connection to one address of a destination. Body: empty.
    Open(Open),
    /// Drops the held connection, whatever its `id`, without writing to it. Body: empty.
    ///
    /// Always answered by `closed` with this `id`, also when nothing is held.
    Close {
        /// Chosen by the parent; echoed in `closed`.
        id: u64,
    },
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
            Self::Resolve(_) => "resolve",
            Self::Open(_) => "open",
            Self::Close { .. } => "close",
        }
    }

    /// Whether this message type carries a body. Only `exchange` does.
    fn takes_body(&self) -> bool {
        matches!(self, Self::Exchange(_))
    }
}

/// Whether this build accepts the test-seam fields of `configure` (`test_resolve`,
/// `test_allow_loopback` and `test_connect`), that is, whether this crate was built with its
/// `test-seams` feature.
///
/// The gateway lists `test-seams` in `hello_ok.features` exactly when this is `true` (section 4.6
/// item 4). It reads this constant rather than a feature of its own: Cargo can turn the feature
/// on in this crate alone (`--features hera-ipc/test-seams`, or feature unification), and the
/// fields are accepted whenever it is on here.
pub const TEST_SEAMS: bool = cfg!(feature = "test-seams");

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

    /// Test builds only: a TCP connection to the first address goes to the second socket
    /// address instead; the address is still judged and reported as the first. Wire form
    /// `[["203.0.113.10", "127.0.0.1:45123"]]` (amendment A1).
    ///
    /// Python judges resolved addresses with its own functions, so a local test server has to
    /// look like a remote address to Python and to the child's checks alike. The example's
    /// `203.0.113.10` is a documentation address: it passes a worker's check, but the `tool`
    /// check refuses it as not global, so a tool test needs an address that is global.
    #[cfg(feature = "test-seams")]
    #[serde(default)]
    pub test_connect: Vec<(std::net::IpAddr, std::net::SocketAddr)>,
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
///
/// If the child holds a connection whose `open` had this `id` and this `dest`, the request is
/// checked and then written on that connection, with no new resolution, connect or handshake.
/// Otherwise this is the one-shot path: check, resolve, judge every address, connect,
/// handshake, write, read. Model destinations always use the one-shot path. Either way the
/// connection is closed when the exchange ends (see [`Open`]).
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

/// The header of a `resolve` message: the addresses of one destination's host, unjudged.
///
/// Answered by `resolved` with every address the host resolves to, in resolver order. The child
/// does not judge them: Python does, with its own functions (`_checked_address` and
/// `_checked_worker_address` in `gateway.py`), so its reason strings stay its own. A host that
/// is an address literal answers itself, without a resolver call.
///
/// Answered by a `failure` instead when `dest` names no configured destination
/// (`unknown_destination` at stage `check`), when the destination itself is refused
/// (`invalid_request` or `cleartext_refused` at stage `check`, as for an [`Open`]), or when
/// resolution fails or finds no address (`resolve_failed` at stage `resolve`). A `model`
/// destination is refused with `invalid_request` at stage `check`, because model destinations
/// always take the one-shot path of [`Exchange`]. A `resolve`, answered or failed, leaves a held
/// connection as it is.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Resolve {
    /// Chosen by the parent; echoed in the `resolved` or `failure` that answers.
    pub id: u64,
    /// The `name` of a configured destination.
    pub dest: String,
}

/// The header of an `open` message: connect to one address of a destination and hold the
/// connection for the `exchange` that follows.
///
/// The child checks the destination and `address` by the destination's kind, as for an
/// `exchange`, connects to exactly that address, completes the TLS handshake and, for a worker,
/// the pin check, then answers `opened` and holds the connection. No request byte is written.
/// `address` stays text because the child judges it: one that does not parse is refused like
/// any address that fails the check, with a `failure`, not a `fatal`.
///
/// The child holds at most one connection:
///
/// - an `exchange` with the same `id` and `dest` uses it, and closes it when it ends;
/// - `close` drops it;
/// - any other `open`, a `configure`, or an `exchange` with another `id` or `dest` drops it
///   before doing anything else;
/// - a `resolve`, answered or failed, leaves it as it is;
/// - after a `failure` that answers an `open` or an `exchange`, nothing is held.
///
/// Answered by `opened`, or by a `failure` at stage `check`, `resolve` (the check of `address`),
/// `connect` or `handshake`. A `model` destination is refused with `invalid_request` at stage
/// `check`, because model destinations always take the one-shot path of [`Exchange`]. A worker
/// whose certificate does not match its pin is `pin_mismatch` at stage `handshake`, although the
/// connection itself succeeded: Python records that case as a "blocked" row, not as a failed
/// connect (`_post_worker` in `gateway.py`).
#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Open {
    /// Chosen by the parent; echoed in the `opened` or `failure` that answers. The `exchange`
    /// that uses the connection carries the same `id`.
    pub id: u64,
    /// The `name` of a configured destination.
    pub dest: String,
    /// The address to connect to, as text; usually one that a `resolve` answered. The port is
    /// the destination's.
    pub address: String,
    /// Deadline for this step (connect, handshake and pin check), in milliseconds. The
    /// destination's `timeout_ms` caps it.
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
    /// Answers `resolve`. Body: empty.
    Resolved {
        /// The `id` of the `resolve` this answers.
        id: u64,
        /// Every address the host resolved to, in resolver order, unjudged. Never empty, because
        /// the child answers `resolve_failed` instead; decoding does not check this, so the
        /// parent must.
        addresses: Vec<String>,
    },
    /// Answers `open`: the connection is open and held. Body: the peer's leaf certificate in
    /// DER; empty for `http`.
    Opened(Opened),
    /// Answers `close`. Body: empty.
    Closed {
        /// The `id` of the `close` this answers.
        id: u64,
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
            Self::Resolved { .. } => "resolved",
            Self::Opened(_) => "opened",
            Self::Closed { .. } => "closed",
        }
    }

    /// Whether this message type carries a body. Only `response` and `opened` do.
    fn takes_body(&self) -> bool {
        matches!(self, Self::Response(_) | Self::Opened(_))
    }
}

/// The header of a `response` message.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ExchangeResponse {
    /// The `id` of the exchange this answers.
    pub id: u64,
    /// The HTTP status code, 3xx included: the child never follows a redirect, and Python
    /// returns a 3xx as its status and body (`_post` in `gateway.py`; amendment A1).
    pub status: u16,
    /// Response header name and value pairs, in the order received.
    pub headers: Vec<(String, String)>,
    /// The address actually connected to, for the transmission log.
    pub address: String,
    /// SHA-256 of the peer's certificate (DER) as 64 lower-case hex digits; `null` for `http`.
    ///
    /// The key is required: decoding refuses a `response` without it, like any missing field.
    #[serde(deserialize_with = "Option::deserialize")]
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
    ///
    /// Always [`may_have_arrived`](crate::codes::may_have_arrived)`(code, stage)`, which applies
    /// this rule in order:
    ///
    /// - stage `read`: true;
    /// - code `deadline`: true (every timeout counts as possibly arrived);
    /// - stage `check` or `resolve`: false;
    /// - stage `connect`, `handshake` or `write`: false for `connect_refused`, `tls_failed`,
    ///   `certificate_invalid` and `pin_mismatch`, and for `connection_closed` at `handshake`;
    ///   true for every other code.
    ///
    /// This reproduces `_may_have_arrived` as Python applies it on the model path. On the tool
    /// and worker paths Python ignores this field and decides by where the call stood when it
    /// failed (`_call_tool` and `_post_worker` in `gateway.py`).
    pub may_have_arrived: bool,
}

/// The header of an `opened` message: an `open` succeeded and the child holds the connection.
///
/// The body is the peer's leaf certificate in DER, so that the Python client's
/// `peer_certificate()` can return it and Python can compare it with a worker's pin itself, as
/// `_post_worker` in `gateway.py` does.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Opened {
    /// The `id` of the `open` this answers.
    pub id: u64,
    /// The address actually connected to, for the transmission log.
    pub address: String,
    /// SHA-256 of the peer's certificate (DER) as 64 lower-case hex digits; `null` for `http`.
    ///
    /// The key is required: decoding refuses an `opened` without it, like any missing field.
    #[serde(deserialize_with = "Option::deserialize")]
    pub peer_cert_sha256: Option<String>,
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
    /// The body; empty unless `message` is a `response` or an `opened`.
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

    // Parsed again from the text, not with `serde_json::from_value(value)`: `Value` keeps only
    // the last of a duplicated key, so `"local":false,"local":true` would decode as `true`, while
    // typed parsing of the text refuses every duplicated field. The schema error has no position
    // either way (see `IpcError::InvalidMessage`).
    serde_json::from_str(text).map_err(|err| IpcError::InvalidMessage {
        line: err.line(),
        column: err.column(),
    })
}
