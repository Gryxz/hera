//! The closed lists of codes the child reports: `failure.code`, `failure.stage` and `fatal.code`.
//!
//! Python maps each `(code, stage)` pair of a `failure` to its existing reason strings, which stay
//! in Python, in one place (DR-RUST-2 section 3.5). A code missing from these lists cannot be sent.
//!
//! Python builds most transport reason strings from an exception's class name
//! (`f"transport error: {type(e).__name__}"` in `gateway.py`), so the transport codes are as fine
//! as those classes (amendment A1, DR-RUST-2 section 12). Each names the Python exception it
//! stands for; `connect_failed`, `tls_failed`, `write_failed` and `read_failed` cover every other
//! exception of their kind. [`may_have_arrived`] is the one rule for a failure's
//! `may_have_arrived` field.

use serde::{Deserialize, Serialize};

/// Why one exchange failed. Sent in a `failure` frame; the exchange is over, the child goes on.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum FailureCode {
    /// `dest` names no configured destination.
    UnknownDestination,
    /// `target` does not start with the destination's `path_prefix`.
    TargetOutsidePrefix,
    /// The request is refused before any network step: a header name or value that cannot be
    /// sent, a header the gateway sets itself, a malformed `target`, or a destination marked
    /// `local` whose host is not loopback.
    InvalidRequest,
    /// Cleartext `http` to a host that is not loopback by the rule of `is_loopback_url` in
    /// `gateway.py` (`localhost`, `127.0.0.0/8`, or an IPv6 address that Python's `ipaddress`
    /// calls loopback: on Python 3.13 `::1` and the IPv4-mapped `::ffff:127.0.0.0/104`),
    /// whatever the destination's `local` says. A destination marked `local` whose host is not
    /// loopback is [`FailureCode::InvalidRequest`] instead, as `Gateway.add_destination` checks
    /// that first.
    CleartextRefused,
    /// Name resolution failed or returned no address.
    ResolveFailed,
    /// A resolved address is not a global unicast address (or, for a worker, is a local one).
    AddressNotGlobal,
    /// The TCP connection could not be opened, for any reason without a finer code below: any
    /// other `OSError` while connecting.
    ConnectFailed,
    /// The TLS handshake failed for any reason without a finer code below: any other
    /// `ssl.SSLError`.
    TlsFailed,
    /// A worker's certificate does not match its configured SHA-256 pin.
    PinMismatch,
    /// Writing the request failed with an I/O error that has no finer code below.
    WriteFailed,
    /// Reading the response failed with an I/O error that has no finer code below.
    ReadFailed,
    /// Reserved; not sent in protocol 1.
    ///
    /// The child never follows a redirect, but it returns a 3xx like any other status in a
    /// `response`, because Python does too (amendment A1). The code stays so that the list of
    /// codes does not change.
    RedirectRefused,
    /// The exchange's total deadline passed.
    Deadline,
    /// A `model` destination's response body is longer than its `max_response_bytes`. For a
    /// `tool` or `worker` destination the body is cut at the cap instead, without a failure.
    ResponseTooLarge,
    /// The status line cannot be parsed (no `HTTP/` version, or a status that is not a number
    /// from 100 to 999): `http.client.BadStatusLine`.
    MalformedResponse,
    /// The peer refused the TCP connection: `ConnectionRefusedError`.
    ConnectRefused,
    /// The peer reset the connection: `ConnectionResetError`.
    ConnectionReset,
    /// The peer closed the connection early: `http.client.RemoteDisconnected` (closed before the
    /// status line) at stage `read`, or `ssl.SSLEOFError` at stage `handshake`.
    ConnectionClosed,
    /// Writing to a connection the peer had closed: `BrokenPipeError`.
    BrokenPipe,
    /// The server's certificate failed verification: `ssl.SSLCertVerificationError`.
    CertificateInvalid,
    /// The response body ended before its announced length or before its last chunk:
    /// `http.client.IncompleteRead`.
    IncompleteBody,
    /// The response head has more than 100 header lines: the `http.client.HTTPException` "got
    /// more than 100 headers".
    TooManyHeaders,
    /// The status line, a header line or a chunk-size line is longer than `http.client` accepts
    /// (65,536 bytes): `http.client.LineTooLong`.
    LineTooLong,
    /// The status line names an HTTP version `http.client` does not speak, such as `HTTP/2.0`:
    /// `http.client.UnknownProtocol`.
    UnknownProtocol,
    /// A chunk size below -1: the `ValueError` `http.client` lets through for a negative size.
    ///
    /// `http.client` reads a chunk size with `int(line, 16)`, so `0x5` and `1_0` are sizes too.
    /// It turns a line that `int` refuses, and a size of -1, into `IncompleteRead`, so those are
    /// [`FailureCode::IncompleteBody`].
    InvalidChunkSize,
}

impl FailureCode {
    /// Every code, in declaration order. Lets tests and the Python client check the list.
    pub const ALL: [Self; 25] = [
        Self::UnknownDestination,
        Self::TargetOutsidePrefix,
        Self::InvalidRequest,
        Self::CleartextRefused,
        Self::ResolveFailed,
        Self::AddressNotGlobal,
        Self::ConnectFailed,
        Self::TlsFailed,
        Self::PinMismatch,
        Self::WriteFailed,
        Self::ReadFailed,
        Self::RedirectRefused,
        Self::Deadline,
        Self::ResponseTooLarge,
        Self::MalformedResponse,
        Self::ConnectRefused,
        Self::ConnectionReset,
        Self::ConnectionClosed,
        Self::BrokenPipe,
        Self::CertificateInvalid,
        Self::IncompleteBody,
        Self::TooManyHeaders,
        Self::LineTooLong,
        Self::UnknownProtocol,
        Self::InvalidChunkSize,
    ];

    /// The code as it appears on the wire, for example `"unknown_destination"`.
    #[must_use]
    pub fn as_str(self) -> &'static str {
        match self {
            Self::UnknownDestination => "unknown_destination",
            Self::TargetOutsidePrefix => "target_outside_prefix",
            Self::InvalidRequest => "invalid_request",
            Self::CleartextRefused => "cleartext_refused",
            Self::ResolveFailed => "resolve_failed",
            Self::AddressNotGlobal => "address_not_global",
            Self::ConnectFailed => "connect_failed",
            Self::TlsFailed => "tls_failed",
            Self::PinMismatch => "pin_mismatch",
            Self::WriteFailed => "write_failed",
            Self::ReadFailed => "read_failed",
            Self::RedirectRefused => "redirect_refused",
            Self::Deadline => "deadline",
            Self::ResponseTooLarge => "response_too_large",
            Self::MalformedResponse => "malformed_response",
            Self::ConnectRefused => "connect_refused",
            Self::ConnectionReset => "connection_reset",
            Self::ConnectionClosed => "connection_closed",
            Self::BrokenPipe => "broken_pipe",
            Self::CertificateInvalid => "certificate_invalid",
            Self::IncompleteBody => "incomplete_body",
            Self::TooManyHeaders => "too_many_headers",
            Self::LineTooLong => "line_too_long",
            Self::UnknownProtocol => "unknown_protocol",
            Self::InvalidChunkSize => "invalid_chunk_size",
        }
    }
}

/// The step of an exchange at which a failure happened, in the order the steps run.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Stage {
    /// Checks on the request and destination, before any network activity.
    Check,
    /// Name resolution and the check of every resolved address.
    Resolve,
    /// Opening the TCP connection.
    Connect,
    /// The TLS handshake, the certificate check and, for a worker, the pin check.
    Handshake,
    /// Writing the request. From here on request bytes may have left the machine.
    Write,
    /// Reading the response.
    Read,
}

impl Stage {
    /// Every stage, in the order the steps run.
    pub const ALL: [Self; 6] = [
        Self::Check,
        Self::Resolve,
        Self::Connect,
        Self::Handshake,
        Self::Write,
        Self::Read,
    ];

    /// The stage as it appears on the wire, for example `"handshake"`.
    #[must_use]
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Check => "check",
            Self::Resolve => "resolve",
            Self::Connect => "connect",
            Self::Handshake => "handshake",
            Self::Write => "write",
            Self::Read => "read",
        }
    }
}

/// Whether request bytes may have reached the destination before a failure with this `code` at
/// this `stage`: the value of [`ExchangeFailure::may_have_arrived`].
///
/// Mirrors `_may_have_arrived` in `gateway.py` as Python applies it on the model path, where
/// urllib wraps in `URLError` every `OSError` raised while connecting and writing (`h.request`),
/// TLS errors included, and nothing raised while reading. The rule, in order:
///
/// 1. stage `read`: true. The whole request had been written.
/// 2. code `deadline`: true. Every timeout counts as possibly arrived, as in Python, where a
///    connect timeout and a read timeout look alike.
/// 3. stage `check` or `resolve`: false. No connection existed.
/// 4. stage `connect`, `handshake` or `write`: false for `connect_refused`, `tls_failed`,
///    `certificate_invalid` and `pin_mismatch`, and for `connection_closed` at `handshake`: the
///    cases Python answers false for, a refused connection and a TLS error raised before the
///    request was complete. True for every other code, because unrecorded spend is the unsafe
///    side. The false cases hold at `write` too, although request bytes may have left by then:
///    Python cannot tell where inside `h.request` a wrapped error was raised.
///
/// On the tool and worker paths Python ignores this field and decides by where the call stood
/// when it failed (before or after the "sent" row), so this rule matters only for model
/// destinations. The child sets the field with this function, and the Python fake child of
/// ticket R4 must copy the same rule.
///
/// [`ExchangeFailure::may_have_arrived`]: crate::ExchangeFailure::may_have_arrived
#[must_use]
pub fn may_have_arrived(code: FailureCode, stage: Stage) -> bool {
    if stage == Stage::Read || code == FailureCode::Deadline {
        return true;
    }
    if matches!(stage, Stage::Check | Stage::Resolve) {
        return false;
    }
    // Stage connect, handshake or write: only these failures certainly came before any request
    // byte left the machine.
    let refused_or_tls_error = matches!(
        code,
        FailureCode::ConnectRefused
            | FailureCode::TlsFailed
            | FailureCode::CertificateInvalid
            | FailureCode::PinMismatch
    );
    let closed_in_handshake = code == FailureCode::ConnectionClosed && stage == Stage::Handshake;
    !(refused_or_tls_error || closed_in_handshake)
}

/// Why the child is about to exit with status 2. Sent once, in a `fatal` frame, as its last frame.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum FatalCode {
    /// A header length outside `1..=65_536` or a body length over `16_777_216`.
    FrameLength,
    /// The input ended inside a frame.
    TruncatedFrame,
    /// The header is not valid UTF-8.
    InvalidUtf8,
    /// The header is not valid JSON.
    InvalidJson,
    /// The header's `type` is not a message the child accepts.
    UnknownType,
    /// The header does not match its type's schema (unknown, missing or mistyped field), a body
    /// came with a message that takes none, or a destination is inconsistent.
    InvalidMessage,
    /// `hello` asked for a protocol version the child does not speak.
    UnsupportedProto,
    /// A valid message arrived when it is not allowed, for example `exchange` before `hello`.
    UnexpectedMessage,
    /// Reading the input pipe failed.
    IoError,
    /// The child hit a state it cannot continue from; the cause is on stderr.
    InternalError,
}

impl FatalCode {
    /// Every code, in declaration order.
    pub const ALL: [Self; 10] = [
        Self::FrameLength,
        Self::TruncatedFrame,
        Self::InvalidUtf8,
        Self::InvalidJson,
        Self::UnknownType,
        Self::InvalidMessage,
        Self::UnsupportedProto,
        Self::UnexpectedMessage,
        Self::IoError,
        Self::InternalError,
    ];

    /// The code as it appears on the wire, for example `"invalid_json"`.
    #[must_use]
    pub fn as_str(self) -> &'static str {
        match self {
            Self::FrameLength => "frame_length",
            Self::TruncatedFrame => "truncated_frame",
            Self::InvalidUtf8 => "invalid_utf8",
            Self::InvalidJson => "invalid_json",
            Self::UnknownType => "unknown_type",
            Self::InvalidMessage => "invalid_message",
            Self::UnsupportedProto => "unsupported_proto",
            Self::UnexpectedMessage => "unexpected_message",
            Self::IoError => "io_error",
            Self::InternalError => "internal_error",
        }
    }
}

#[cfg(test)]
mod tests {
    use super::{FailureCode, FatalCode, Stage, may_have_arrived};

    /// `as_str` and the serde name must be the same string, or Python would see two spellings.
    fn wire_name<T: serde::Serialize>(value: T) -> String {
        serde_json::to_value(value)
            .unwrap()
            .as_str()
            .unwrap()
            .to_owned()
    }

    #[test]
    fn failure_code_names_match_serde() {
        for code in FailureCode::ALL {
            assert_eq!(code.as_str(), wire_name(code));
            let back: FailureCode =
                serde_json::from_str(&format!("\"{}\"", code.as_str())).unwrap();
            assert_eq!(back, code);
        }
    }

    #[test]
    fn every_failure_code_is_listed_once() {
        let names: std::collections::HashSet<&str> =
            FailureCode::ALL.iter().map(|code| code.as_str()).collect();
        assert_eq!(names.len(), FailureCode::ALL.len());
    }

    #[test]
    fn stage_names_match_serde() {
        for stage in Stage::ALL {
            assert_eq!(stage.as_str(), wire_name(stage));
        }
    }

    #[test]
    fn fatal_code_names_match_serde() {
        for code in FatalCode::ALL {
            assert_eq!(code.as_str(), wire_name(code));
        }
    }

    #[test]
    fn the_codes_named_in_the_design_exist() {
        let names: Vec<&str> = FailureCode::ALL.iter().map(|code| code.as_str()).collect();
        for required in [
            "unknown_destination",
            "target_outside_prefix",
            "resolve_failed",
            "address_not_global",
            "connect_failed",
            "tls_failed",
            "pin_mismatch",
            "redirect_refused",
            "deadline",
            "response_too_large",
            "malformed_response",
        ] {
            assert!(names.contains(&required), "missing failure code {required}");
        }
    }

    /// The expected `may_have_arrived` for every code at every stage. The columns follow
    /// [`Stage::ALL`]: check, resolve, connect, handshake, write, read. Written out by hand from
    /// the rule in DR-RUST-2 section 12, not computed, so a change to the function has to be made
    /// here too.
    #[rustfmt::skip] // One row per code with aligned columns, so that it reads as a table.
    const MAY_HAVE_ARRIVED: [(FailureCode, [bool; 6]); 25] = [
        (FailureCode::UnknownDestination,  [false, false, true,  true,  true,  true]),
        (FailureCode::TargetOutsidePrefix, [false, false, true,  true,  true,  true]),
        (FailureCode::InvalidRequest,      [false, false, true,  true,  true,  true]),
        (FailureCode::CleartextRefused,    [false, false, true,  true,  true,  true]),
        (FailureCode::ResolveFailed,       [false, false, true,  true,  true,  true]),
        (FailureCode::AddressNotGlobal,    [false, false, true,  true,  true,  true]),
        (FailureCode::ConnectFailed,       [false, false, true,  true,  true,  true]),
        (FailureCode::TlsFailed,           [false, false, false, false, false, true]),
        (FailureCode::PinMismatch,         [false, false, false, false, false, true]),
        (FailureCode::WriteFailed,         [false, false, true,  true,  true,  true]),
        (FailureCode::ReadFailed,          [false, false, true,  true,  true,  true]),
        (FailureCode::RedirectRefused,     [false, false, true,  true,  true,  true]),
        (FailureCode::Deadline,            [true,  true,  true,  true,  true,  true]),
        (FailureCode::ResponseTooLarge,    [false, false, true,  true,  true,  true]),
        (FailureCode::MalformedResponse,   [false, false, true,  true,  true,  true]),
        (FailureCode::ConnectRefused,      [false, false, false, false, false, true]),
        (FailureCode::ConnectionReset,     [false, false, true,  true,  true,  true]),
        (FailureCode::ConnectionClosed,    [false, false, true,  false, true,  true]),
        (FailureCode::BrokenPipe,          [false, false, true,  true,  true,  true]),
        (FailureCode::CertificateInvalid,  [false, false, false, false, false, true]),
        (FailureCode::IncompleteBody,      [false, false, true,  true,  true,  true]),
        (FailureCode::TooManyHeaders,      [false, false, true,  true,  true,  true]),
        (FailureCode::LineTooLong,         [false, false, true,  true,  true,  true]),
        (FailureCode::UnknownProtocol,     [false, false, true,  true,  true,  true]),
        (FailureCode::InvalidChunkSize,    [false, false, true,  true,  true,  true]),
    ];

    #[test]
    fn may_have_arrived_follows_the_table_for_every_code_and_stage() {
        let codes: Vec<FailureCode> = MAY_HAVE_ARRIVED.iter().map(|(code, _)| *code).collect();
        assert_eq!(
            codes,
            FailureCode::ALL,
            "the table must list every code, in order"
        );
        for (code, expected) in MAY_HAVE_ARRIVED {
            for (stage, expected) in Stage::ALL.into_iter().zip(expected) {
                assert_eq!(
                    may_have_arrived(code, stage),
                    expected,
                    "{} at {}",
                    code.as_str(),
                    stage.as_str()
                );
            }
        }
    }

    #[test]
    fn unknown_codes_are_refused() {
        assert!(serde_json::from_str::<FailureCode>("\"timeout\"").is_err());
        assert!(serde_json::from_str::<Stage>("\"send\"").is_err());
        assert!(serde_json::from_str::<FatalCode>("\"oops\"").is_err());
    }
}
