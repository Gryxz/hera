//! The response body as `HTTPResponse.read(amt)` and `HTTPResponse.read()` (Python 3.13.18)
//! read it: framed by chunked encoding, by `Content-Length`, or by the end of the connection.

use std::io::{self, BufRead, Read};

use crate::error::Http1Error;
use crate::head::{self, Field, MAX_HEADERS};
use crate::pytext;
use crate::response::BodyRead;

/// How the body of a response is delimited, as `begin` decides it.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum Framing {
    /// `Transfer-Encoding: chunked`.
    Chunked,
    /// A known length: `Content-Length`, or 0 for a status that has no body. Lengths beyond
    /// `u64` saturate; no input is that long.
    Length(u64),
    /// Neither: the body runs to the end of the connection.
    UntilClose,
}

impl Framing {
    /// The framing part of `begin`. The first `Transfer-Encoding` field decides chunked
    /// (`chunked` in any ASCII case, nothing else around it), and chunked wins over everything.
    /// Otherwise 1xx, 204 and 304 have no body, and else the first `Content-Length` field gives
    /// the length if `int()` reads it as a number of at least 0.
    pub(crate) fn of(status: u16, headers: &[Field]) -> Self {
        let transfer_encoding = head::header(headers, "transfer-encoding");
        if transfer_encoding.is_some_and(|value| value.eq_ignore_ascii_case(b"chunked")) {
            return Self::Chunked;
        }
        if matches!(status, 100..=199 | 204 | 304) {
            return Self::Length(0);
        }
        let length = head::header(headers, "content-length")
            .and_then(pytext::int_from_str)
            .and_then(|length| u64::try_from(length).ok());
        length.map_or(Self::UntilClose, Self::Length)
    }
}

/// Reads the body after `begin`, as `read(n)` for [`BodyRead::UpTo`] or `read()` for
/// [`BodyRead::All`].
pub(crate) fn read_body(
    source: &mut impl BufRead,
    framing: Framing,
    mode: BodyRead,
) -> Result<Vec<u8>, Http1Error> {
    match (framing, mode) {
        (Framing::Chunked, _) => read_chunked(source, mode),
        (Framing::Length(length), BodyRead::UpTo(amount)) => {
            read_up_to(source, length.min(as_u64(amount)))
        }
        (Framing::UntilClose, BodyRead::UpTo(amount)) => read_up_to(source, as_u64(amount)),
        (Framing::Length(length), BodyRead::All { max }) => {
            let mut body = Vec::new();
            safe_read(source, length, as_u64(max), &mut body)?;
            Ok(body)
        }
        (Framing::UntilClose, BodyRead::All { max }) => read_to_close(source, as_u64(max)),
    }
}

/// `read(amt)` without chunking: `fp.read(amount)`, up to `amount` bytes or the end of the
/// input. A short body is not an error here (http.client: "it might break compatibility").
fn read_up_to(source: &mut impl BufRead, amount: u64) -> Result<Vec<u8>, Http1Error> {
    let mut body = Vec::new();
    source.by_ref().take(amount).read_to_end(&mut body)?;
    Ok(body)
}

/// `read()` without chunking or length: `fp.read()`, to the end of the input, refused once
/// it passes `max` bytes.
fn read_to_close(source: &mut impl BufRead, max: u64) -> Result<Vec<u8>, Http1Error> {
    let mut body = Vec::new();
    source
        .by_ref()
        .take(max.saturating_add(1))
        .read_to_end(&mut body)?;
    if as_u64(body.len()) > max {
        return Err(Http1Error::BodyTooLarge);
    }
    Ok(body)
}

/// `_read_chunked(amt)`. With [`BodyRead::UpTo`], `amt` is the number given: the read stops
/// inside a chunk once it has that many bytes, without reading the CRLF or the next size line.
/// With [`BodyRead::All`], every chunk and the trailer are read, and more than `max` bytes are
/// refused.
fn read_chunked(source: &mut impl BufRead, mode: BodyRead) -> Result<Vec<u8>, Http1Error> {
    let (mut wanted, max) = match mode {
        BodyRead::UpTo(amount) => (Some(as_u64(amount)), u64::MAX),
        BodyRead::All { max } => (None, as_u64(max)),
    };
    let mut body = Vec::new();
    let mut first_chunk = true;
    loop {
        if !first_chunk {
            toss(source, 2)?; // the CRLF after the previous chunk's data, whatever its bytes
        }
        first_chunk = false;
        let size = match read_chunk_size(source)? {
            0 => {
                discard_trailer(source)?;
                return Ok(body);
            }
            // Python reads to the end of the input (`fp.read(-1)`) and then fails to read the
            // CRLF after it. The outcome is the same without pulling the rest of the input.
            -1 => return Err(Http1Error::IncompleteRead),
            // Below -2^63 Python raises `OverflowError` instead: a known difference (lib.rs).
            size => u64::try_from(size).map_err(|_| Http1Error::NegativeChunkSize)?,
        };
        if let Some(amount) = wanted
            && amount <= size
        {
            safe_read(source, amount, max, &mut body)?;
            return Ok(body);
        }
        safe_read(source, size, max, &mut body)?;
        wanted = wanted.map(|amount| amount.saturating_sub(size));
    }
}

/// `_read_next_chunk_size`: one line, cut at the first `;` (chunk extensions), read with
/// `int(line, 16)`. A line that is not a number ends the body with `IncompleteRead`, as
/// `_get_chunk_left` turns the `ValueError` into one.
fn read_chunk_size(source: &mut impl BufRead) -> Result<i64, Http1Error> {
    let line = head::read_line(source)?;
    let size_text = line.split(|&byte| byte == b';').next().unwrap_or_default();
    pytext::int_from_hex_bytes(size_text).ok_or(Http1Error::IncompleteRead)
}

/// `_read_and_discard_trailer`: lines up to a blank line or the end of the input. Refuses more
/// than 100 trailer lines.
fn discard_trailer(source: &mut impl BufRead) -> Result<(), Http1Error> {
    let mut trailers: usize = 0;
    loop {
        let line = head::read_line(source)?;
        if head::is_blank_line(&line) {
            return Ok(());
        }
        trailers = trailers.saturating_add(1);
        if trailers > MAX_HEADERS {
            return Err(Http1Error::TooManyHeaders);
        }
    }
}

/// `_safe_read(amount)`, appended to `body`: exactly `amount` bytes, or `IncompleteRead` if the
/// input ends first. `body` never grows past `max + 1` bytes; reaching that is `BodyTooLarge`.
fn safe_read(
    source: &mut impl BufRead,
    amount: u64,
    max: u64,
    body: &mut Vec<u8>,
) -> Result<(), Http1Error> {
    let room = max.saturating_add(1).saturating_sub(as_u64(body.len()));
    let wanted = amount.min(room);
    let got = source.by_ref().take(wanted).read_to_end(body)?;
    if as_u64(got) < wanted {
        return Err(Http1Error::IncompleteRead);
    }
    if as_u64(body.len()) > max {
        return Err(Http1Error::BodyTooLarge);
    }
    Ok(())
}

/// `_safe_read(amount)` whose bytes are thrown away.
fn toss(source: &mut impl BufRead, amount: u64) -> Result<(), Http1Error> {
    let tossed = io::copy(&mut source.by_ref().take(amount), &mut io::sink())?;
    if tossed < amount {
        return Err(Http1Error::IncompleteRead);
    }
    Ok(())
}

/// A byte count as `u64`. On every supported target `usize` fits; beyond `u64` it saturates.
pub(crate) fn as_u64(count: usize) -> u64 {
    u64::try_from(count).unwrap_or(u64::MAX)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn field(name: &str, value: &str) -> Field {
        (name.as_bytes().to_vec(), value.as_bytes().to_vec())
    }

    #[test]
    fn chunked_wins_and_no_body_statuses_have_length_zero() {
        let chunked = [
            field("Content-Length", "4"),
            field("Transfer-Encoding", "Chunked"),
        ];
        assert_eq!(Framing::of(204, &chunked), Framing::Chunked);
        let length = [field("Content-Length", "4")];
        assert_eq!(Framing::of(204, &length), Framing::Length(0));
        assert_eq!(Framing::of(101, &length), Framing::Length(0));
        assert_eq!(Framing::of(200, &length), Framing::Length(4));
        let negative = [field("Content-Length", "-4")];
        assert_eq!(Framing::of(200, &negative), Framing::UntilClose);
        let spaced = [field("Transfer-Encoding", "chunked ")];
        assert_eq!(Framing::of(200, &spaced), Framing::UntilClose);
    }

    fn chunked(input: &[u8], mode: BodyRead) -> Result<Vec<u8>, Http1Error> {
        read_body(&mut &input[..], Framing::Chunked, mode)
    }

    #[test]
    fn up_to_stops_inside_a_chunk_without_reading_further() {
        let input = b"4\r\n1234\r\n4\r\n5678\r\nzz\r\n";
        assert_eq!(chunked(input, BodyRead::UpTo(6)).unwrap(), b"123456");
        assert_eq!(chunked(input, BodyRead::UpTo(8)).unwrap(), b"12345678");
        assert!(matches!(
            chunked(input, BodyRead::UpTo(9)),
            Err(Http1Error::IncompleteRead)
        ));
    }

    #[test]
    fn negative_chunk_sizes_fail_as_python_fails() {
        let all = BodyRead::All { max: usize::MAX };
        assert!(matches!(
            chunked(b"-1\r\nrest", all),
            Err(Http1Error::IncompleteRead)
        ));
        assert!(matches!(
            chunked(b"-2\r\nrest", all),
            Err(Http1Error::NegativeChunkSize)
        ));
    }

    /// The documented difference: Python raises `OverflowError` below -2^63, this crate keeps
    /// failing with `NegativeChunkSize`.
    #[test]
    fn chunk_sizes_below_i64_min_fail_as_negative_sizes() {
        for size in [
            "-8000000000000000",
            "-8000000000000001",
            "-ffffffffffffffffffffffff",
        ] {
            let input = format!("{size}\r\nrest");
            for mode in [BodyRead::UpTo(1), BodyRead::All { max: usize::MAX }] {
                assert!(
                    matches!(
                        chunked(input.as_bytes(), mode),
                        Err(Http1Error::NegativeChunkSize)
                    ),
                    "{size}"
                );
            }
        }
    }

    #[test]
    fn all_refuses_a_body_over_max() {
        let input = b"5\r\nhello\r\n0\r\n\r\n";
        assert_eq!(chunked(input, BodyRead::All { max: 5 }).unwrap(), b"hello");
        assert!(matches!(
            chunked(input, BodyRead::All { max: 4 }),
            Err(Http1Error::BodyTooLarge)
        ));
        let until_close = read_body(
            &mut &b"hello"[..],
            Framing::UntilClose,
            BodyRead::All { max: 4 },
        );
        assert!(matches!(until_close, Err(Http1Error::BodyTooLarge)));
        let length = read_body(
            &mut &b"hello"[..],
            Framing::Length(5),
            BodyRead::All { max: 4 },
        );
        assert!(matches!(length, Err(Http1Error::BodyTooLarge)));
    }
}
