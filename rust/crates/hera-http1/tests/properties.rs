//! Property tests: `read_response` never panics, never pulls more than `max_input_bytes` from
//! an input that does not end, and pulls no more of a body than the read needs, whatever the
//! framing; `write_request` never writes a header line holding a CR or LF of its own.

use std::io::{self, Read};

use hera_http1::{BodyRead, Http1Error, Request, max_input_bytes, read_response, write_request};
use proptest::prelude::*;

/// The size of `read_response`'s read buffer (`BUFFER_BYTES` in `response.rs`).
const READ_BUFFER_BYTES: u64 = 8192;

/// An input that never ends: `prefix`, then `filler` repeated forever (or the end of the
/// input, if `filler` is empty). Counts the bytes handed out, and fails a read once the count
/// passes `limit`, so that a reader that does not stop fails the test instead of hanging it.
struct Endless<'a> {
    bytes: Box<dyn Iterator<Item = u8> + 'a>,
    pulled: u64,
    limit: u64,
}

impl<'a> Endless<'a> {
    fn new(prefix: &'a [u8], filler: &'a [u8], limit: u64) -> Self {
        Self {
            bytes: Box::new(prefix.iter().chain(filler.iter().cycle()).copied()),
            pulled: 0,
            limit,
        }
    }
}

impl Read for Endless<'_> {
    fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
        if self.pulled > self.limit {
            return Err(io::Error::other("read past the bound"));
        }
        let mut written = 0;
        for (slot, byte) in buf.iter_mut().zip(&mut self.bytes) {
            *slot = byte;
            written += 1;
            self.pulled += 1;
        }
        Ok(written)
    }
}

/// `count` as a `u64`; a `usize` always fits on the platforms this crate builds for.
fn to_u64(count: usize) -> u64 {
    u64::try_from(count).unwrap_or(u64::MAX)
}

/// Pieces that responses are made of, so that random inputs reach deep into the parser.
const PIECES: [&[u8]; 24] = [
    b"HTTP/1.1 ",
    b"HTTP/1.0 ",
    b"HTTP/2 ",
    b"200",
    b"100",
    b"204",
    b" OK",
    b"\r\n",
    b"\r",
    b"\n",
    b"Transfer-Encoding: chunked",
    b"Content-Length: ",
    b"5",
    b"-1",
    b"0x",
    b";",
    b":",
    b" ",
    b"\t",
    b"From ",
    b"hello",
    b"0\r\n",
    b"\x85",
    b"\xff",
];

fn response_like() -> impl Strategy<Value = Vec<u8>> {
    prop::collection::vec(prop::sample::select(PIECES.to_vec()), 0..40)
        .prop_map(|pieces| pieces.concat())
}

fn body_read() -> impl Strategy<Value = BodyRead> {
    prop_oneof![
        (0_usize..100_000).prop_map(BodyRead::UpTo),
        (0_usize..100_000).prop_map(|max| BodyRead::All { max }),
    ]
}

/// The most head and trailer bytes a read takes from the inputs of `endless_response` and
/// `response_like`: their heads are under 2 KiB, and each filler ends a head or trailer within
/// one line of at most 65537 bytes, 101 short lines, or 100 short interim responses.
///
/// [`hera_http1::MAX_HEAD_BYTES`] (about 668 MB) allows for any input, and is so large that a body read
/// that does not stop would take minutes to reach it.
const KNOWN_HEAD_BYTES: u64 = 1 << 20;

/// The most input any filler of `endless_response` spends per body byte: `1\r\nx\r\n`, one
/// chunk of one byte. [`max_input_bytes`] allows a 64 KiB chunk size line per chunk instead.
const KNOWN_BYTES_PER_BODY_BYTE: u64 = 6;

/// The most bytes a read in `mode` pulls from the inputs of this test: the head, the body
/// budget (`n`, or `max + 1`) and one more chunk at the known framing, and the read buffer.
fn known_input_bytes(mode: BodyRead) -> u64 {
    let budget = match mode {
        BodyRead::UpTo(amount) => amount,
        BodyRead::All { max } => max + 1,
    };
    let body = (to_u64(budget) + 1) * KNOWN_BYTES_PER_BODY_BYTE;
    KNOWN_HEAD_BYTES + body + READ_BUFFER_BYTES
}

/// Heads followed by a body that never ends, as `(head, filler)`.
fn endless_response() -> impl Strategy<Value = (Vec<u8>, Vec<u8>)> {
    let heads = prop::sample::select(vec![
        &b"HTTP/1.1 200 OK\r\n\r\n"[..],
        b"HTTP/1.1 200 OK\r\nContent-Length: 50000\r\n\r\n",
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n",
        b"HTTP/1.1 200 OK\r\n",
        b"",
    ]);
    let fillers = prop::sample::select(vec![
        &b"x"[..],
        b"\r\n",
        b"1\r\nx\r\n",
        b"0\r\n",
        b"T: x\r\n",
        b"HTTP/1.1 100 Continue\r\n\r\n",
        b"HTTP/1.1 100 Continue\r\nX: y\r\n",
    ]);
    (heads, fillers).prop_map(|(head, filler)| (head.to_vec(), filler.to_vec()))
}

/// A response whose body never ends: `head`, then `filler` repeated forever, each repetition
/// carrying `carried` body bytes.
#[derive(Debug, Clone)]
struct EndlessBody {
    head: Vec<u8>,
    filler: Vec<u8>,
    carried: usize,
    /// The `Content-Length` the head announces, if any.
    length: Option<usize>,
}

impl EndlessBody {
    /// The body bytes a read in `mode` takes before it stops: `n` for `UpTo(n)`, and for
    /// `All { max }` one byte over `max`, which is how it sees the body is too large; never
    /// more than the `Content-Length`.
    fn body_bytes(&self, mode: BodyRead) -> usize {
        let wanted = match mode {
            BodyRead::UpTo(amount) => amount,
            BodyRead::All { max } => max + 1,
        };
        self.length.map_or(wanted, |length| wanted.min(length))
    }

    /// The most input a read needs to take `body_bytes` body bytes: the head; enough fillers to
    /// carry them, plus one (a chunked read of zero bytes still reads a size line); and the
    /// read buffer, which may hold bytes past them.
    fn bound(&self, body_bytes: usize) -> u64 {
        let fillers = body_bytes / self.carried + 1;
        to_u64(self.head.len() + fillers * self.filler.len()) + READ_BUFFER_BYTES
    }
}

/// One chunk of `size` bytes, framed: its size line in hex, the data, and the CRLF after it.
fn chunk(size: usize) -> Vec<u8> {
    let mut chunk = format!("{size:x}\r\n").into_bytes();
    chunk.resize(chunk.len() + size, b'x');
    chunk.extend_from_slice(b"\r\n");
    chunk
}

/// Endless bodies of each framing: until close, `Content-Length`, and chunked.
fn endless_body() -> impl Strategy<Value = EndlessBody> {
    let until_close = Just(EndlessBody {
        head: b"HTTP/1.1 200 OK\r\n\r\n".to_vec(),
        filler: b"x".to_vec(),
        carried: 1,
        length: None,
    });
    let content_length = (0_usize..200_000).prop_map(|length| EndlessBody {
        head: format!("HTTP/1.1 200 OK\r\nContent-Length: {length}\r\n\r\n").into_bytes(),
        filler: b"x".to_vec(),
        carried: 1,
        length: Some(length),
    });
    let chunked = (1_usize..64).prop_map(|size| EndlessBody {
        head: b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n".to_vec(),
        filler: chunk(size),
        carried: size,
        length: None,
    });
    prop_oneof![until_close, content_length, chunked]
}

/// Header fields from names and values that are often invalid.
fn header_pairs() -> impl Strategy<Value = Vec<(String, String)>> {
    let name = "[a-zA-Z0-9!#:\r\n -]{0,8}";
    let value = "[ -~\r\n\0\u{e9}]{0,12}";
    prop::collection::vec((name, value), 0..4)
}

proptest! {
    #[test]
    fn read_response_never_panics(
        input in prop::collection::vec(any::<u8>(), 0..2048),
        mode in body_read(),
    ) {
        let _ = read_response(&mut &input[..], mode);
    }

    #[test]
    fn read_response_never_panics_on_response_like_input(
        input in response_like(),
        mode in body_read(),
    ) {
        let _ = read_response(&mut &input[..], mode);
    }

    #[test]
    fn an_endless_input_is_read_within_the_bound(
        (head, filler) in endless_response(),
        prefix in response_like(),
        mode in body_read(),
    ) {
        let bound = known_input_bytes(mode);
        prop_assert!(bound <= max_input_bytes(mode));
        for start in [head, prefix] {
            let mut input = Endless::new(&start, &filler, bound);
            let result = read_response(&mut input, mode);
            prop_assert!(input.pulled <= bound, "pulled {} > {bound}", input.pulled);
            prop_assert!(!matches!(result, Err(Http1Error::Io(_))));
        }
    }

    #[test]
    fn a_framed_body_is_read_no_further_than_needed(
        length in prop::option::of(0_u64..200_000),
        amount in 0_usize..100_000,
    ) {
        let head = match length {
            Some(length) => format!("HTTP/1.1 200 OK\r\nContent-Length: {length}\r\n\r\n"),
            None => "HTTP/1.1 200 OK\r\n\r\n".to_owned(),
        };
        let bound = u64::try_from(head.len() + amount).unwrap() + READ_BUFFER_BYTES;
        let mut input = Endless::new(head.as_bytes(), b"x", bound);
        let response = read_response(&mut input, BodyRead::UpTo(amount)).unwrap();
        let wanted = length.map_or(amount, |length| amount.min(usize::try_from(length).unwrap()));
        prop_assert_eq!(response.body.len(), wanted);
        prop_assert!(input.pulled <= bound, "pulled {} > {bound}", input.pulled);
    }

    /// The tight form of the bound, for every framing and both reads: `max_input_bytes` must
    /// allow for 64 KiB chunk size lines, so it cannot see a read that takes a few chunks too
    /// many. Here the framing of every chunk is known, and so is the input the read needs.
    #[test]
    fn a_body_is_read_no_further_than_needed_in_every_framing(
        body in endless_body(),
        mode in body_read(),
    ) {
        let body_bytes = body.body_bytes(mode);
        let bound = body.bound(body_bytes);
        let mut input = Endless::new(&body.head, &body.filler, bound);
        let outcome = read_response(&mut input, mode)
            .map(|response| response.body.len())
            .map_err(|error| format!("{error:?}"));
        prop_assert!(input.pulled <= bound, "pulled {} > {bound}", input.pulled);
        let too_large = matches!(mode, BodyRead::All { max } if body_bytes > max);
        let expected = if too_large { Err("BodyTooLarge".to_owned()) } else { Ok(body_bytes) };
        prop_assert_eq!(outcome, expected);
    }

    #[test]
    fn written_header_lines_hold_no_cr_or_lf(
        method in prop::sample::select(vec!["GET", "POST", "PUT"]),
        target in "/[ -~\r\n]{0,12}",
        host in "[a-z0-9.:\\[\\]\r\n -]{0,12}",
        headers in header_pairs(),
        body in prop::collection::vec(any::<u8>(), 0..8),
    ) {
        let pairs: Vec<(&str, &str)> =
            headers.iter().map(|(name, value)| (name.as_str(), value.as_str())).collect();
        let (target, host) = (target.as_str(), host.as_str());
        let request = Request { method, target, host, headers: &pairs, body: &body };
        let mut out = Vec::new();
        if write_request(&mut out, &request).is_err() {
            prop_assert!(out.is_empty());
            return Ok(());
        }
        check_written(&out, &request)?;
    }

    /// The same check where only the header values vary, so that most requests are written and
    /// a value holding CR, LF or NUL is the only reason to refuse one.
    #[test]
    fn a_header_value_is_refused_exactly_when_it_could_break_a_line(
        method in prop::sample::select(vec!["GET", "POST"]),
        headers in valid_named_header_pairs(),
        body in prop::collection::vec(any::<u8>(), 0..8),
    ) {
        let pairs: Vec<(&str, &str)> =
            headers.iter().map(|(name, value)| (name.as_str(), value.as_str())).collect();
        let body: &[u8] = if method == "GET" { &[] } else { &body };
        let request = Request { method, target: "/v1/x", host: "example.org", headers: &pairs, body };
        let breaks_a_line = pairs.iter().any(|(_, value)| value.contains(['\r', '\n', '\0']));
        let mut out = Vec::new();
        let written = write_request(&mut out, &request);
        prop_assert_eq!(written.is_ok(), !breaks_a_line);
        if breaks_a_line {
            prop_assert!(out.is_empty());
            return Ok(());
        }
        check_written(&out, &request)?;
    }
}

/// Header fields with valid names that are not reserved, and values that are often invalid.
fn valid_named_header_pairs() -> impl Strategy<Value = Vec<(String, String)>> {
    let name = "x-[a-zA-Z0-9!#$%&'*+.^_`|~-]{0,8}";
    let value = "[ -~\t\r\n\0\u{e9}]{0,12}";
    prop::collection::vec((name, value), 0..4)
}

/// Checks the bytes `write_request` wrote for `request`: every line of the head, the empty
/// line excluded, ends with CRLF and holds no other CR or LF; there is one line per field the
/// writer promises; then come the empty line and the body.
fn check_written(out: &[u8], request: &Request<'_>) -> Result<(), TestCaseError> {
    let empty_line = out.windows(4).position(|w| w == b"\r\n\r\n");
    let split = empty_line.and_then(|at| out.split_at_checked(at + 2));
    let Some((head, rest)) = split else {
        return Err(TestCaseError::fail("no empty line after the head"));
    };
    let lines: Vec<&[u8]> = head.split_inclusive(|&b| b == b'\n').collect();
    for line in &lines {
        let text = line.strip_suffix(b"\r\n");
        prop_assert!(text.is_some_and(|text| !text.contains(&b'\r') && !text.contains(&b'\n')));
    }
    let content_length = usize::from(request.method == "POST" || !request.body.is_empty());
    prop_assert_eq!(lines.len(), 3 + request.headers.len() + content_length);
    prop_assert_eq!(rest.strip_prefix(b"\r\n"), Some(request.body));
    Ok(())
}
