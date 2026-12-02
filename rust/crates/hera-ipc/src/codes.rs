//! The closed lists of codes the child reports: `failure.code`, `failure.stage` and `fatal.code`.
//!
//! Python maps each `(code, stage)` pair of a `failure` to its existing reason strings, which stay
//! in Python, in one place (DR-RUST-2 section 3.5). A code missing from these lists cannot be sent.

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
    /// sent, a header the gateway sets itself, or a malformed `target`.
    InvalidRequest,
    /// Cleartext `http` to a destination that is not `local`.
    CleartextRefused,
    /// Name resolution failed or returned no address.
    ResolveFailed,
    /// A resolved address is not a global unicast address (or, for a worker, is a local one).
    AddressNotGlobal,
    /// The TCP connection could not be opened.
    ConnectFailed,
    /// The TLS handshake or certificate check failed.
    TlsFailed,
    /// A worker's certificate does not match its configured SHA-256 pin.
    PinMismatch,
    /// Writing the request failed after the connection was open.
    WriteFailed,
    /// Reading the response failed (reset, early close) before it was complete.
    ReadFailed,
    /// The response has a 3xx status; redirects are never followed.
    RedirectRefused,
    /// The exchange's total deadline passed.
    Deadline,
    /// The response body is longer than the destination's `max_response_bytes`.
    ResponseTooLarge,
    /// The response is not valid HTTP/1.1.
    MalformedResponse,
}

impl FailureCode {
    /// Every code, in declaration order. Lets tests and the Python client check the list.
    pub const ALL: [Self; 15] = [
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
    use super::{FailureCode, FatalCode, Stage};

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

    #[test]
    fn unknown_codes_are_refused() {
        assert!(serde_json::from_str::<FailureCode>("\"timeout\"").is_err());
        assert!(serde_json::from_str::<Stage>("\"send\"").is_err());
        assert!(serde_json::from_str::<FatalCode>("\"oops\"").is_err());
    }
}
