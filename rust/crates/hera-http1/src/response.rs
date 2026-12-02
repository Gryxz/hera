//! Reading one response: [`read_response`] and what it returns.

use std::io::{BufReader, Read};

use crate::body::{self, as_u64};
use crate::error::Http1Error;
use crate::head::{self, LINE_READ_LIMIT, MAX_HEADERS, MAX_INTERIM_RESPONSES};

/// The size of the buffer between the input and the parser. It may hold bytes past the end of
/// the response; they are dropped with it.
const BUFFER_BYTES: usize = 8192;

/// The most bytes the response head can take: up to 100 status lines, each followed by a
/// header block of up to 101 lines (the line that goes over the limit is read), every line at
/// most 65,537 bytes. That is 668,477,400 bytes, http.client's own bound; only the exchange
/// deadline keeps a hostile server from sending that much.
pub const MAX_HEAD_BYTES: u64 = {
    let lines_per_response = 1 + (MAX_HEADERS as u64 + 1);
    MAX_INTERIM_RESPONSES as u64 * lines_per_response * LINE_READ_LIMIT
};

/// The most bytes a trailer can take: 101 lines of at most `LINE_READ_LIMIT` bytes.
const MAX_TRAILER_BYTES: u64 = (MAX_HEADERS as u64 + 1) * LINE_READ_LIMIT;

/// The most framing bytes one chunk adds to its data: its size line and the two bytes after
/// its data.
const CHUNK_FRAMING_BYTES: u64 = LINE_READ_LIMIT + 2;

/// How much of the body to read.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum BodyRead {
    /// http.client's `read(n)`, which the Python transport calls with `max_response_bytes + 1`
    /// for tool and worker calls: stop after `n` body bytes without reading further. A body
    /// shorter than its `Content-Length` is not an error here, as in Python.
    UpTo(usize),
    /// http.client's `read()`, which model calls get through urllib: the whole body, failing
    /// with [`Http1Error::BodyTooLarge`] once it passes `max` bytes (Python has no such limit).
    All {
        /// The largest body accepted, in bytes.
        max: usize,
    },
}

/// One response, as http.client's `HTTPResponse` shows it after `begin()` and one read.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Response {
    /// `status`: the status code of the final response, 100 to 999. Interim `100 Continue`
    /// responses are skipped; any other status, 3xx included, is returned as it is.
    pub status: u16,
    /// `getheaders()`: every header field of the final response, in order, duplicates kept.
    /// Each byte is one ISO-8859-1 character. A folded value keeps its CRLF and the indentation
    /// that follows it, as the `email` parser leaves it.
    pub headers: Vec<(String, String)>,
    /// The body bytes the read returned (for [`BodyRead::UpTo`], at most `n`).
    pub body: Vec<u8>,
}

/// Reads one response from `input`: the head as `HTTPResponse.begin()` reads it, then the body
/// as `read(n)` or `read()` does, according to `body`.
///
/// It accepts and refuses the inputs http.client does (see the vectors in
/// `tests/vectors/http1/`), apart from the cases listed under "Known differences from
/// http.client" in the crate documentation, and each refusal is the [`Http1Error`] variant whose
/// [`python_name`](Http1Error::python_name) is the exception class http.client raises. It never
/// pulls more than [`max_input_bytes`]`(body)` bytes from `input`.
///
/// # Errors
///
/// The http.client errors, [`Http1Error::BodyTooLarge`] for a body over the `max` of
/// [`BodyRead::All`], and [`Http1Error::Io`] when reading fails.
pub fn read_response(input: &mut impl Read, body: BodyRead) -> Result<Response, Http1Error> {
    let mut source = BufReader::with_capacity(BUFFER_BYTES, input);
    let head = head::read_head(&mut source)?;
    let body = body::read_body(&mut source, head.framing, body)?;
    let headers = head
        .headers
        .iter()
        .map(|(name, value)| (latin1(name), latin1(value)))
        .collect();
    Ok(Response {
        status: head.status,
        headers,
        body,
    })
}

/// The most bytes [`read_response`] pulls from its input for `body`, whatever the input holds.
///
/// The sum of [`MAX_HEAD_BYTES`]; the body budget (`n` for [`BodyRead::UpTo`], `max + 1` for
/// [`BodyRead::All`]); the framing of at most budget + 1 chunks; the largest trailer; and one
/// read buffer of 8 KiB. Saturates at `u64::MAX`.
#[must_use]
pub fn max_input_bytes(body: BodyRead) -> u64 {
    let budget = match body {
        BodyRead::UpTo(amount) => as_u64(amount),
        BodyRead::All { max } => as_u64(max).saturating_add(1),
    };
    let chunk_framing = budget.saturating_add(1).saturating_mul(CHUNK_FRAMING_BYTES);
    MAX_HEAD_BYTES
        .saturating_add(budget)
        .saturating_add(chunk_framing)
        .saturating_add(MAX_TRAILER_BYTES)
        .saturating_add(as_u64(BUFFER_BYTES))
}

/// Bytes decoded as ISO-8859-1, one character per byte, as http.client decodes the head.
fn latin1(bytes: &[u8]) -> String {
    bytes.iter().map(|&byte| char::from(byte)).collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_bounds_add_up() {
        assert_eq!(MAX_HEAD_BYTES, 668_477_400);
        let trailer_and_buffer = 101 * 65_537 + 8192;
        // `read(0)`: the head, one chunk size line and its CRLF, a trailer, the buffer.
        let up_to_zero = MAX_HEAD_BYTES + 65_539 + trailer_and_buffer;
        assert_eq!(max_input_bytes(BodyRead::UpTo(0)), up_to_zero);
        // `read()` with `max = 9`: ten body bytes, and up to eleven chunks to carry them.
        let all_nine = MAX_HEAD_BYTES + 10 + 11 * 65_539 + trailer_and_buffer;
        assert_eq!(max_input_bytes(BodyRead::All { max: 9 }), all_nine);
        assert_eq!(max_input_bytes(BodyRead::UpTo(usize::MAX)), u64::MAX);
    }

    #[test]
    fn header_bytes_become_latin1_characters() {
        let input = b"HTTP/1.1 200 OK\r\nX: caf\xe9\xff\r\n\r\n";
        let response = read_response(&mut &input[..], BodyRead::UpTo(0)).unwrap();
        let headers = [("X".to_owned(), "caf\u{e9}\u{ff}".to_owned())];
        assert_eq!(response.headers, headers);
    }
}
