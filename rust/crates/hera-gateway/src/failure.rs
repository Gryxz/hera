//! `Failure`: why one `resolve`, `open` or `exchange` ended without its answer, and the one place
//! that turns an I/O, TLS or HTTP error into a failure code and stage.
//!
//! The codes stand for the Python exception classes named in `hera_ipc::FailureCode`, because
//! Python builds its reason strings from those class names (`f"transport error:
//! {type(e).__name__}"` in `_call_tool`, `_post` and `_post_worker`, `gateway.py`).

use std::io;

use hera_http1::Http1Error;
use hera_ipc::{FailureCode, Stage, may_have_arrived};

/// A failed step: what went wrong and at which stage. Becomes one `failure` frame.
///
/// Carries no text from the input, the network or a secret, so it can be logged as it is.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) struct Failure {
    /// What went wrong.
    pub(crate) code: FailureCode,
    /// The step it went wrong in.
    pub(crate) stage: Stage,
}

impl Failure {
    /// A failure with this code at this stage.
    pub(crate) const fn new(code: FailureCode, stage: Stage) -> Self {
        Self { code, stage }
    }

    /// The `may_have_arrived` field of the `failure` frame: always
    /// `hera_ipc::may_have_arrived(code, stage)`, which mirrors `_may_have_arrived`.
    pub(crate) fn may_have_arrived(self) -> bool {
        may_have_arrived(self.code, self.stage)
    }

    /// Classifies an I/O error raised at `stage`, as Python would see the same `OSError`.
    ///
    /// An error that carries a [`rustls::Error`] (rustls reports TLS errors through `io::Error`)
    /// is classified by [`Failure::from_tls`]. Otherwise: refused, reset, broken pipe and a
    /// timeout each have their own code (`ConnectionRefusedError`, `ConnectionResetError`,
    /// `BrokenPipeError`, `TimeoutError`); the end of input during the handshake is
    /// `connection_closed` (`ssl.SSLEOFError`); anything else falls back to the stage's own
    /// code. `ConnectionAbortedError` has no code of its own (DR-RUST-2 section 12.2 item 3), so
    /// it takes the fallback too.
    pub(crate) fn from_io(error: &io::Error, stage: Stage) -> Self {
        if let Some(tls) = error.get_ref().and_then(|inner| inner.downcast_ref()) {
            return Self::from_tls(tls, stage);
        }
        let code = match error.kind() {
            io::ErrorKind::ConnectionRefused => FailureCode::ConnectRefused,
            io::ErrorKind::ConnectionReset => FailureCode::ConnectionReset,
            io::ErrorKind::BrokenPipe => FailureCode::BrokenPipe,
            io::ErrorKind::TimedOut | io::ErrorKind::WouldBlock => FailureCode::Deadline,
            io::ErrorKind::UnexpectedEof if stage == Stage::Handshake => {
                FailureCode::ConnectionClosed
            }
            _ => fallback_code(stage),
        };
        Self::new(code, stage)
    }

    /// Classifies a TLS error raised at `stage`.
    ///
    /// A certificate that failed verification, or no certificate at all, is
    /// `certificate_invalid` (`ssl.SSLCertVerificationError`); every other TLS error is
    /// `tls_failed` (`ssl.SSLError`).
    pub(crate) fn from_tls(error: &rustls::Error, stage: Stage) -> Self {
        let code = match error {
            rustls::Error::InvalidCertificate(_) | rustls::Error::NoCertificatesPresented => {
                FailureCode::CertificateInvalid
            }
            _ => FailureCode::TlsFailed,
        };
        Self::new(code, stage)
    }

    /// Classifies an error of `hera_http1` raised at `stage` (`write` or `read`).
    ///
    /// Each http.client exception has its own code; a refused request is `invalid_request` at
    /// stage `check`, because `write_request` refuses before writing any byte; an I/O error is
    /// classified by [`Failure::from_io`].
    pub(crate) fn from_http1(error: &Http1Error, stage: Stage) -> Self {
        let code = match error {
            Http1Error::RemoteDisconnected => FailureCode::ConnectionClosed,
            Http1Error::BadStatusLine => FailureCode::MalformedResponse,
            Http1Error::UnknownProtocol => FailureCode::UnknownProtocol,
            Http1Error::LineTooLong => FailureCode::LineTooLong,
            Http1Error::TooManyHeaders => FailureCode::TooManyHeaders,
            Http1Error::IncompleteRead => FailureCode::IncompleteBody,
            Http1Error::NegativeChunkSize => FailureCode::InvalidChunkSize,
            Http1Error::BodyTooLarge => FailureCode::ResponseTooLarge,
            Http1Error::InvalidRequest(_) => {
                return Self::new(FailureCode::InvalidRequest, Stage::Check);
            }
            Http1Error::Io(io_error) => return Self::from_io(io_error, stage),
        };
        Self::new(code, stage)
    }
}

/// The code for an error without a finer one: what Python calls any other `OSError` at that
/// stage.
fn fallback_code(stage: Stage) -> FailureCode {
    match stage {
        Stage::Check => FailureCode::InvalidRequest,
        Stage::Resolve => FailureCode::ResolveFailed,
        Stage::Connect | Stage::Handshake => FailureCode::ConnectFailed,
        Stage::Write => FailureCode::WriteFailed,
        Stage::Read => FailureCode::ReadFailed,
    }
}

#[cfg(test)]
mod tests {
    use std::io;

    use hera_http1::Http1Error;
    use hera_ipc::{FailureCode, Stage};
    use rustls::CertificateError;

    use super::Failure;

    fn io_error(kind: io::ErrorKind) -> io::Error {
        io::Error::new(kind, "test")
    }

    #[test]
    fn io_kinds_with_their_own_code() {
        let cases = [
            (
                io::ErrorKind::ConnectionRefused,
                FailureCode::ConnectRefused,
            ),
            (io::ErrorKind::ConnectionReset, FailureCode::ConnectionReset),
            (io::ErrorKind::BrokenPipe, FailureCode::BrokenPipe),
            (io::ErrorKind::TimedOut, FailureCode::Deadline),
            (io::ErrorKind::WouldBlock, FailureCode::Deadline),
        ];
        for (kind, code) in cases {
            let failure = Failure::from_io(&io_error(kind), Stage::Connect);
            assert_eq!(failure, Failure::new(code, Stage::Connect), "{kind:?}");
        }
    }

    #[test]
    fn other_io_errors_fall_back_by_stage() {
        let cases = [
            (Stage::Connect, FailureCode::ConnectFailed),
            (Stage::Handshake, FailureCode::ConnectFailed),
            (Stage::Write, FailureCode::WriteFailed),
            (Stage::Read, FailureCode::ReadFailed),
        ];
        for (stage, code) in cases {
            let aborted = io_error(io::ErrorKind::ConnectionAborted);
            assert_eq!(Failure::from_io(&aborted, stage).code, code, "{stage:?}");
        }
    }

    #[test]
    fn end_of_input_is_connection_closed_only_in_the_handshake() {
        let eof = io_error(io::ErrorKind::UnexpectedEof);
        assert_eq!(
            Failure::from_io(&eof, Stage::Handshake).code,
            FailureCode::ConnectionClosed
        );
        assert_eq!(
            Failure::from_io(&eof, Stage::Read).code,
            FailureCode::ReadFailed
        );
    }

    #[test]
    fn tls_errors_inside_io_errors() {
        let bad_cert = rustls::Error::InvalidCertificate(CertificateError::UnknownIssuer);
        let wrapped = io::Error::new(io::ErrorKind::InvalidData, bad_cert);
        assert_eq!(
            Failure::from_io(&wrapped, Stage::Handshake),
            Failure::new(FailureCode::CertificateInvalid, Stage::Handshake)
        );
        let other = io::Error::new(io::ErrorKind::InvalidData, rustls::Error::DecryptError);
        assert_eq!(
            Failure::from_io(&other, Stage::Read),
            Failure::new(FailureCode::TlsFailed, Stage::Read)
        );
        let missing = rustls::Error::NoCertificatesPresented;
        assert_eq!(
            Failure::from_tls(&missing, Stage::Handshake).code,
            FailureCode::CertificateInvalid
        );
    }

    #[test]
    fn http1_errors() {
        let cases = [
            (
                Http1Error::RemoteDisconnected,
                FailureCode::ConnectionClosed,
            ),
            (Http1Error::BadStatusLine, FailureCode::MalformedResponse),
            (Http1Error::UnknownProtocol, FailureCode::UnknownProtocol),
            (Http1Error::LineTooLong, FailureCode::LineTooLong),
            (Http1Error::TooManyHeaders, FailureCode::TooManyHeaders),
            (Http1Error::IncompleteRead, FailureCode::IncompleteBody),
            (Http1Error::NegativeChunkSize, FailureCode::InvalidChunkSize),
            (Http1Error::BodyTooLarge, FailureCode::ResponseTooLarge),
        ];
        for (error, code) in cases {
            assert_eq!(
                Failure::from_http1(&error, Stage::Read),
                Failure::new(code, Stage::Read)
            );
        }
        let refused = Http1Error::InvalidRequest("bad");
        assert_eq!(
            Failure::from_http1(&refused, Stage::Write),
            Failure::new(FailureCode::InvalidRequest, Stage::Check)
        );
        let broken = Http1Error::Io(io_error(io::ErrorKind::BrokenPipe));
        assert_eq!(
            Failure::from_http1(&broken, Stage::Write),
            Failure::new(FailureCode::BrokenPipe, Stage::Write)
        );
    }

    #[test]
    fn may_have_arrived_is_the_ipc_rule() {
        let refused = Failure::new(FailureCode::ConnectRefused, Stage::Connect);
        assert!(!refused.may_have_arrived());
        let reset = Failure::new(FailureCode::ConnectionReset, Stage::Write);
        assert!(reset.may_have_arrived());
    }
}
