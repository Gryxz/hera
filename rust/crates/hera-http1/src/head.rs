//! The response head as `http.client.HTTPResponse.begin` (Python 3.13.18) reads it: the status
//! line, any `100 Continue` responses before the final one, and the header block, parsed by the
//! `email` package's feed parser under the compat32 policy.

use std::io::{BufRead, Read};

use crate::body::Framing;
use crate::error::Http1Error;
use crate::pytext;

/// The longest line http.client accepts, line break included (`_MAXLINE`).
pub(crate) const MAX_LINE: usize = 65_536;

/// The most bytes one line read takes (`_MAXLINE + 1`); a line that long is refused.
pub(crate) const LINE_READ_LIMIT: u64 = 65_537;

/// The most lines of a header block, its blank line included, and the most trailer lines, its
/// blank line excluded (`_MAXHEADERS`).
pub(crate) const MAX_HEADERS: usize = 100;

/// The most status lines read before the final response (`_MAXINTERIMRESPONSES`).
pub(crate) const MAX_INTERIM_RESPONSES: usize = 100;

/// The status code of an interim response that http.client skips (`CONTINUE`).
const CONTINUE: u16 = 100;

/// One header field: name and value, as bytes of ISO-8859-1 text.
pub(crate) type Field = (Vec<u8>, Vec<u8>);

/// What `begin` leaves behind for the body reader.
#[derive(Debug)]
pub(crate) struct Head {
    /// `status`: the final status code, 100 to 999.
    pub(crate) status: u16,
    /// `getheaders()`: every field of the final response, in order.
    pub(crate) headers: Vec<Field>,
    /// How the body is delimited.
    pub(crate) framing: Framing,
}

/// One status line, as `_read_status` returns it (the reason phrase is not kept).
struct StatusLine {
    version: Vec<u8>,
    status: u16,
}

/// `begin`: the final status line, its version check, its header block, and the framing.
pub(crate) fn read_head(source: &mut impl BufRead) -> Result<Head, Http1Error> {
    let status_line = read_final_status_line(source)?;
    if !is_known_version(&status_line.version) {
        return Err(Http1Error::UnknownProtocol);
    }
    let headers = parse_header_block(&read_header_lines(source)?);
    let framing = Framing::of(status_line.status, &headers);
    Ok(Head {
        status: status_line.status,
        headers,
        framing,
    })
}

/// `fp.readline(_MAXLINE + 1)` and the `len(line) > _MAXLINE` check that every caller makes:
/// one line with its `\n`, or what is left before the end of the input. An empty line means
/// the input has ended.
pub(crate) fn read_line(source: &mut impl BufRead) -> Result<Vec<u8>, Http1Error> {
    let mut line = Vec::new();
    source
        .by_ref()
        .take(LINE_READ_LIMIT)
        .read_until(b'\n', &mut line)?;
    if line.len() > MAX_LINE {
        return Err(Http1Error::LineTooLong);
    }
    Ok(line)
}

/// A line that ends a header block or a trailer: `\r\n`, `\n`, or the end of the input.
pub(crate) fn is_blank_line(line: &[u8]) -> bool {
    matches!(line, b"\r\n" | b"\n" | b"")
}

/// The loop at the start of `begin`: read status lines, skipping each `100` response and its
/// headers, until another status arrives. Refuses a hundredth `100` in a row.
fn read_final_status_line(source: &mut impl BufRead) -> Result<StatusLine, Http1Error> {
    for _ in 0..MAX_INTERIM_RESPONSES {
        let status_line = read_status_line(source)?;
        if status_line.status != CONTINUE {
            return Ok(status_line);
        }
        read_header_lines(source)?;
    }
    Err(Http1Error::TooManyHeaders)
}

/// `_read_status`: the version is the first word and must start with `HTTP/`; the status text
/// (see [`status_line_parts`]), read with `int()`, must be from 100 to 999.
fn read_status_line(source: &mut impl BufRead) -> Result<StatusLine, Http1Error> {
    let line = read_line(source)?;
    if line.is_empty() {
        return Err(Http1Error::RemoteDisconnected);
    }
    let Some((version, status)) = status_line_parts(&line) else {
        return Err(Http1Error::BadStatusLine);
    };
    if !version.starts_with(b"HTTP/") {
        return Err(Http1Error::BadStatusLine);
    }
    let status = pytext::int_from_str(status)
        .and_then(|code| u16::try_from(code).ok())
        .filter(|code| (100..=999).contains(code))
        .ok_or(Http1Error::BadStatusLine)?;
    Ok(StatusLine {
        version: version.to_vec(),
        status,
    })
}

/// The version and the status text of a status line, unpacked as `_read_status` does it:
/// `version, status, reason = line.split(None, 2)`, or, when the line has no third word,
/// `version, status = line.split(None, 1)`.
///
/// In the second case the status text is the rest of the line after the version, so it keeps
/// its trailing whitespace: for `HTTP/1.1 200\x1c\r\n` it is `200\x1c\r\n`, which `int()`
/// refuses, as it does not strip 0x1C to 0x1F. `None` for a line of fewer than two words.
fn status_line_parts(line: &[u8]) -> Option<(&[u8], &[u8])> {
    if let &[version, status, _reason] = pytext::split_whitespace(line, 2).as_slice() {
        return Some((version, status));
    }
    match pytext::split_whitespace(line, 1).as_slice() {
        &[version, status] => Some((version, status)),
        _ => None,
    }
}

/// The version check of `begin`: `HTTP/1.0`, `HTTP/0.9`, or anything starting with `HTTP/1.`.
fn is_known_version(version: &[u8]) -> bool {
    version == b"HTTP/1.0" || version == b"HTTP/0.9" || version.starts_with(b"HTTP/1.")
}

/// `_read_headers`: lines up to and including the blank line (or the end of the input) that
/// ends the block. Refuses a block of more than 100 lines, the blank line included.
fn read_header_lines(source: &mut impl BufRead) -> Result<Vec<Vec<u8>>, Http1Error> {
    let mut lines = Vec::new();
    loop {
        let line = read_line(source)?;
        let ends_block = is_blank_line(&line);
        lines.push(line);
        if lines.len() > MAX_HEADERS {
            return Err(Http1Error::TooManyHeaders);
        }
        if ends_block {
            return Ok(lines);
        }
    }
}

/// `_parse_header_lines`: the fields the `email` parser finds in the block.
///
/// The parser splits the decoded block into lines at `\r\n`, `\r` and `\n`; the first line that
/// is not a header line (`headerRE`) ends the headers, and what follows is the message body,
/// which `getheaders()` never shows.
fn parse_header_block(lines: &[Vec<u8>]) -> Vec<Field> {
    let block = lines.concat();
    let header_lines: Vec<&[u8]> = pytext::lines_with_breaks(&block)
        .into_iter()
        .take_while(|line| is_header_line(line))
        .collect();
    fields_from_lines(&header_lines)
}

/// `headerRE` of `email.feedparser`, `^(From |[\041-\071\073-\176]*:|[\t ])`: an envelope
/// line, a field name of visible ASCII other than `:` (possibly empty) followed by `:`, or a
/// continuation line.
fn is_header_line(line: &[u8]) -> bool {
    let name_len = line
        .iter()
        .take_while(|&&byte| matches!(byte, 0x21..=0x39 | 0x3B..=0x7E))
        .count();
    line.starts_with(b"From ")
        || line.starts_with(b" ")
        || line.starts_with(b"\t")
        || line.get(name_len) == Some(&b':')
}

/// `FeedParser._parse_headers` with compat32's `header_source_parse`.
///
/// A line starting with a space or tab continues the open field, and is dropped when no field
/// is open. Any other line closes the open field. A `From ` line opens none: Python takes it as
/// the envelope line, as the start of the body, or as a misplaced envelope line, and none of
/// these adds a field. A line starting with `:` (empty name) opens none either.
fn fields_from_lines(lines: &[&[u8]]) -> Vec<Field> {
    let mut fields = Vec::new();
    let mut open: Option<OpenField<'_>> = None;
    for &line in lines {
        if line.starts_with(b" ") || line.starts_with(b"\t") {
            if let Some(field) = open.as_mut() {
                field.lines.push(line);
            }
            continue;
        }
        fields.extend(open.take().map(OpenField::finish));
        if !line.starts_with(b"From ") {
            open = OpenField::start(line);
        }
    }
    fields.extend(open.map(OpenField::finish));
    fields
}

/// A field being collected: its name and the lines of its value.
struct OpenField<'a> {
    name: &'a [u8],
    /// The rest of the first line after the colon, then each continuation line, line breaks
    /// included.
    lines: Vec<&'a [u8]>,
}

impl<'a> OpenField<'a> {
    /// The field a line opens: the name is everything before the first `:`, and must not be
    /// empty.
    fn start(line: &'a [u8]) -> Option<Self> {
        let mut halves = line.splitn(2, |&byte| byte == b':');
        let name = halves.next().filter(|name| !name.is_empty())?;
        let rest = halves.next()?;
        Some(Self {
            name,
            lines: vec![rest],
        })
    }

    /// `header_source_parse`: the value lines joined, leading spaces, tabs, CRs and LFs
    /// stripped, and trailing CRs and LFs stripped. Line breaks inside a folded value stay.
    fn finish(self) -> Field {
        let joined = self.lines.concat();
        let value = pytext::lstrip(&joined, |byte| matches!(byte, b' ' | b'\t' | b'\r' | b'\n'));
        let value = pytext::rstrip(value, |byte| matches!(byte, b'\r' | b'\n'));
        (self.name.to_vec(), value.to_vec())
    }
}

/// `HTTPMessage.get(name)`: the value of the first field whose name equals `name` ignoring
/// ASCII case (field names hold only visible ASCII), or `None`.
pub(crate) fn header<'h>(headers: &'h [Field], name: &str) -> Option<&'h [u8]> {
    headers
        .iter()
        .find(|(field, _)| field.eq_ignore_ascii_case(name.as_bytes()))
        .map(|(_, value)| value.as_slice())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn fields(block: &[u8]) -> Vec<(String, String)> {
        let lines: Vec<Vec<u8>> = pytext::lines_with_breaks(block)
            .into_iter()
            .map(<[u8]>::to_vec)
            .collect();
        parse_header_block(&lines)
            .into_iter()
            .map(|(name, value)| {
                (
                    String::from_utf8(name).unwrap(),
                    String::from_utf8(value).unwrap(),
                )
            })
            .collect()
    }

    fn pairs(expected: &[(&str, &str)]) -> Vec<(String, String)> {
        expected
            .iter()
            .map(|&(name, value)| (name.to_owned(), value.to_owned()))
            .collect()
    }

    #[test]
    fn folded_values_keep_their_line_breaks() {
        let got = fields(b"X: a\r\n  b\r\n\tc\r\nY:   d  \r\n\r\n");
        assert_eq!(got, pairs(&[("X", "a\r\n  b\r\n\tc"), ("Y", "d  ")]));
    }

    #[test]
    fn the_first_non_header_line_ends_the_headers() {
        let got = fields(b"X: 1\r\nnot a header\r\nY: 2\r\n\r\n");
        assert_eq!(got, pairs(&[("X", "1")]));
        // A bare CR ends a line for the email parser, so `Y` is a field of its own.
        let got = fields(b"X: a\rY: b\r\n\r\n");
        assert_eq!(got, pairs(&[("X", "a"), ("Y", "b")]));
    }

    #[test]
    fn from_lines_and_empty_names_open_no_field() {
        let got = fields(b"From x\r\n y\r\nX: 1\r\nFrom z\r\n w\r\n: v\r\n u\r\nZ: 3\r\n\r\n");
        assert_eq!(got, pairs(&[("X", "1"), ("Z", "3")]));
    }

    #[test]
    fn a_status_line_of_two_words_keeps_its_trailing_whitespace() {
        let three: (&[u8], &[u8]) = (b"HTTP/1.1", b"200");
        assert_eq!(status_line_parts(b"HTTP/1.1 200\x1c OK\r\n"), Some(three));
        let two: (&[u8], &[u8]) = (b"HTTP/1.1", b"200\x1c\r\n");
        assert_eq!(status_line_parts(b" HTTP/1.1\t200\x1c\r\n"), Some(two));
        assert_eq!(status_line_parts(b"HTTP/1.1\x1f\r\n"), None);
        assert_eq!(status_line_parts(b"\r\n"), None);
    }

    #[test]
    fn header_lookup_ignores_ascii_case_and_takes_the_first() {
        let headers = vec![
            (b"content-LENGTH".to_vec(), b"2".to_vec()),
            (b"Content-Length".to_vec(), b"4".to_vec()),
        ];
        assert_eq!(header(&headers, "content-length"), Some(&b"2"[..]));
        assert_eq!(header(&headers, "transfer-encoding"), None);
    }
}
