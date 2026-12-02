//! HTTP/1.1 request writer and response reader for the HERA gateway child (DR-RUST-2 sections
//! 4.7 and 9).
//!
//! Pure: works on any [`std::io::Read`] or [`std::io::Write`] and never opens a socket.
//!
//! # Scope
//!
//! HTTP/1.1 with `Connection: close`; response bodies framed by chunked encoding, by
//! `Content-Length` or by the end of the connection; size limits on the head and the body. No
//! keep-alive, no compression, no HTTP/2. A 3xx status is returned like any other status; the
//! gateway crate turns it into `redirect_refused`.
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
