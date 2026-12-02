//! HTTP/1.1 request writer and response reader for the HERA gateway child (DR-RUST-2 sections
//! 4.7 and 9).
//!
//! Pure: works on any [`std::io::Read`] or [`std::io::Write`] and never opens a socket.
//!
//! # Scope
//!
//! HTTP/1.1 with `Connection: close`; response bodies framed by chunked encoding, by
//! `Content-Length` or by the end of the connection; size limits on the head and the body. No
//! keep-alive, no compression, no HTTP/2. A 3xx status is returned like any other status, with
//! its headers and body. Neither this crate nor the gateway follows a redirect or reads
//! `Location`: the gateway hands a 3xx to Python as an ordinary response, which goes through
//! the scanners and the transmission log like any other (DR-RUST-2 sections 4.7 and 12, owner
//! decision D-REDIRECT).
//!
//! # The response side follows http.client
//!
//! [`read_response`] reads a response exactly as Python 3.13.18's `http.client` does in the
//! Python transport (`HTTPResponse.begin`, then `read(n)` or `read()`): it accepts the same
//! inputs, returns the same status, headers and body, and fails where http.client raises, with
//! the error whose [`Http1Error::python_name`] is the class of that exception. The vectors in
//! `tests/vectors/http1/responses.json`, written by `tests/gen_native_vectors.py` from
//! http.client itself, are the proof. The `httparse` crate is not used: it refuses inputs
//! http.client accepts.
//!
//! The request side is this crate's own fixed format ([`write_request`]), checked byte for byte
//! by its unit tests.
//!
//! # Known differences from http.client
//!
//! - [`BodyRead::All`] takes a `max` that Python does not have: once more than `max` body bytes
//!   have arrived, the read fails with [`Http1Error::BodyTooLarge`], whatever would follow.
//! - A chunk size of -1 fails with `IncompleteRead`, as in Python, but without first reading
//!   the rest of the input as Python does.
//! - A failed read is [`Http1Error::Io`]; Python raises the socket's own exception.
//! - A chunk size below -2^63 (for example `-8000000000000001`): `_safe_read` passes it to
//!   `fp.read`, which raises `OverflowError` because it does not fit a `Py_ssize_t`. This crate
//!   fails with [`Http1Error::NegativeChunkSize`], whose Python name is `ValueError`, as it is
//!   for every size from -2 down to -2^63. Both fail; only the class name differs. No vector
//!   covers it, and the IPC failure codes have no `OverflowError` counterpart.
//! - Not covered by any vector: this crate does not decode MIME parameters at all, so it
//!   returns a response where the `email` parser that `begin()` runs on a `multipart/*`
//!   `Content-Type` raises. Two known triggers: an RFC 2231 `boundary*` parameter naming a
//!   charset Python's codecs refuse (`undefined`, `idna`, a name holding NUL) raises
//!   `UnicodeError` or `ValueError`; an RFC 2231 continuation index of more than 4300 digits
//!   (`boundary*111...1=x`) raises `ValueError` from `int()`. The response still goes through
//!   the gateway's scanners.

#![forbid(unsafe_code)]
#![deny(clippy::arithmetic_side_effects)]

mod body;
mod error;
mod head;
mod pytext;
mod request;
mod response;

pub use error::Http1Error;
pub use request::{Request, write_request};
pub use response::{BodyRead, MAX_HEAD_BYTES, Response, max_input_bytes, read_response};
