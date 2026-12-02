//! Property tests: `read_response` never panics and never pulls more than `max_input_bytes`
//! from an input that does not end, and `write_request` never writes a header line holding a
//! CR or LF of its own.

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
        let bound = max_input_bytes(mode);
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
        // Every line of the head, the empty line excluded, ends with CRLF and holds no other
        // CR or LF; then come the empty line and the body.
        let head_len = out.windows(4).position(|w| w == b"\r\n\r\n").unwrap() + 2;
        let lines: Vec<&[u8]> = out[..head_len].split_inclusive(|&b| b == b'\n').collect();
        for line in &lines {
            let text = line.strip_suffix(b"\r\n").unwrap();
            prop_assert!(!text.contains(&b'\r') && !text.contains(&b'\n'));
        }
        let content_length = usize::from(method == "POST" || !body.is_empty());
        prop_assert_eq!(lines.len(), 3 + pairs.len() + content_length);
        prop_assert_eq!(&out[head_len + 2..], &body[..]);
    }
}
