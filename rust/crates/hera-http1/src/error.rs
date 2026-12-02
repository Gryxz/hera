//! The crate's single error type.

/// Why a response could not be read, or a request was not written.
///
/// The first seven variants are one-to-one with the exceptions http.client raises for the same
/// bytes; [`Http1Error::python_name`] gives the class name the Python transport puts in its
/// reason string (`"transport error: " + name`). No variant carries input: a response may echo
/// a request, and a request header may hold a secret.
#[derive(Debug, thiserror::Error)]
pub enum Http1Error {
    /// The connection ended before the first byte of a status line (`RemoteDisconnected`).
    #[error("the server closed the connection without sending a response")]
    RemoteDisconnected,

    /// The status line does not start with `HTTP/` or has no status code from 100 to 999
    /// (`BadStatusLine`).
    #[error("the status line is malformed")]
    BadStatusLine,

    /// The final status line names a version other than HTTP/0.9, HTTP/1.0 or HTTP/1.x
    /// (`UnknownProtocol`).
    #[error("the response uses an unknown protocol version")]
    UnknownProtocol,

    /// A status, header, chunk-size or trailer line is longer than 65536 bytes (`LineTooLong`).
    #[error("a line of the response is longer than 65536 bytes")]
    LineTooLong,

    /// More than 100 header lines in one block, more than 100 trailer lines, or 100 interim
    /// (`100 Continue`) responses in a row (`HTTPException`).
    #[error("the response has more than 100 headers, trailers or interim responses")]
    TooManyHeaders,

    /// The body ended before the length it announced, or a chunk size line is not a hex number
    /// (`IncompleteRead`).
    #[error("the response body ended early or its chunk framing is broken")]
    IncompleteRead,

    /// A chunk size below -1. http.client then asks its buffer for a negative number of bytes,
    /// which raises `ValueError`.
    #[error("a chunk size is negative")]
    NegativeChunkSize,

    /// The body is longer than the `max` of [`BodyRead::All`](crate::BodyRead::All). Python has
    /// no such limit; the gateway refuses such a response as too large.
    #[error("the response body is larger than the limit")]
    BodyTooLarge,

    /// [`write_request`](crate::write_request) refused the request before writing any byte.
    /// The reason is a fixed phrase that never quotes the request.
    #[error("refused to write the request: {0}")]
    InvalidRequest(&'static str),

    /// Reading the response or writing the request failed.
    #[error("I/O failed: {0}")]
    Io(#[from] std::io::Error),
}

impl Http1Error {
    /// The name of the exception class http.client raises for the same bytes, or `None` for
    /// [`BodyTooLarge`](Self::BodyTooLarge), [`InvalidRequest`](Self::InvalidRequest) and
    /// [`Io`](Self::Io), which have no http.client counterpart.
    #[must_use]
    pub fn python_name(&self) -> Option<&'static str> {
        match self {
            Self::RemoteDisconnected => Some("RemoteDisconnected"),
            Self::BadStatusLine => Some("BadStatusLine"),
            Self::UnknownProtocol => Some("UnknownProtocol"),
            Self::LineTooLong => Some("LineTooLong"),
            Self::TooManyHeaders => Some("HTTPException"),
            Self::IncompleteRead => Some("IncompleteRead"),
            Self::NegativeChunkSize => Some("ValueError"),
            Self::BodyTooLarge | Self::InvalidRequest(_) | Self::Io(_) => None,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::Http1Error;

    #[test]
    fn python_name_is_the_http_client_exception_class() {
        let cases = [
            (Http1Error::RemoteDisconnected, Some("RemoteDisconnected")),
            (Http1Error::BadStatusLine, Some("BadStatusLine")),
            (Http1Error::UnknownProtocol, Some("UnknownProtocol")),
            (Http1Error::LineTooLong, Some("LineTooLong")),
            (Http1Error::TooManyHeaders, Some("HTTPException")),
            (Http1Error::IncompleteRead, Some("IncompleteRead")),
            (Http1Error::NegativeChunkSize, Some("ValueError")),
            (Http1Error::BodyTooLarge, None),
            (Http1Error::InvalidRequest("bad method"), None),
            (Http1Error::Io(std::io::Error::other("closed")), None),
        ];
        for (error, expected) in cases {
            assert_eq!(error.python_name(), expected, "{error:?}");
        }
    }
}
