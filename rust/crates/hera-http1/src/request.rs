//! Writing one request: [`write_request`].
//!
//! The request format is this crate's own, not http.client's: the gateway sends one fixed
//! shape, so there are no request vectors, and the unit tests below check the exact bytes.

use std::fmt;
use std::io::Write;

use crate::error::Http1Error;

/// Header fields the writer sets itself (or, for `Transfer-Encoding`, never sends); a caller's
/// field with one of these names is refused, in any ASCII case.
const RESERVED_HEADERS: [&str; 4] = ["host", "content-length", "connection", "transfer-encoding"];

/// One request to write.
///
/// Header values may be secrets, so `Debug` shows the header names but never their values, nor
/// the query of the target, and the type is not `Clone` (DR-RUST-2 section 6 item 6).
pub struct Request<'a> {
    /// `GET` or `POST`.
    pub method: &'a str,
    /// The request target in origin form: a path, with any query, starting with `/`.
    pub target: &'a str,
    /// The `Host` value: a DNS name or an address, with an optional `:port`.
    pub host: &'a str,
    /// Further header fields, written in this order and exactly as given.
    pub headers: &'a [(&'a str, &'a str)],
    /// The body; must be empty for `GET`.
    pub body: &'a [u8],
}

impl fmt::Debug for Request<'_> {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let header_names: Vec<&str> = self.headers.iter().map(|&(name, _)| name).collect();
        f.debug_struct("Request")
            .field("method", &self.method)
            .field("target", &shown_target(self.target))
            .field("host", &self.host)
            .field("header_names", &header_names)
            .field("body_len", &self.body.len())
            .finish_non_exhaustive()
    }
}

/// The target as `Debug` shows it: the path, with any query replaced by `?…`, since a query
/// may carry a key.
fn shown_target(target: &str) -> String {
    match target.split_once('?') {
        Some((path, _)) => format!("{path}?…"),
        None => target.to_owned(),
    }
}

/// Writes `request` to `out` as HTTP/1.1, then flushes.
///
/// The bytes are exactly: `{method} {target} HTTP/1.1`, `Host: {host}`, the caller's headers in
/// order and as given (`{name}: {value}`), `Content-Length: {n}` when the method is `POST` or
/// the body is not empty, `Connection: close`, an empty line, then the body. Every line ends
/// with CRLF. Nothing else is added.
///
/// # Errors
///
/// [`Http1Error::InvalidRequest`], before any byte is written, for: a method other than `GET`
/// or `POST`; a `GET` with a body; a target that is empty, does not start with `/`, or holds a
/// byte up to 0x20, 0x7F, or from 0x80; a host that is empty or holds a byte outside
/// `A-Z a-z 0-9 . : - [ ]`; a header name that is not an RFC 7230 token; a header value holding
/// CR, LF or NUL; a header named `Host`, `Content-Length`, `Connection` or `Transfer-Encoding`
/// in any case. [`Http1Error::Io`] when writing fails.
pub fn write_request(out: &mut impl Write, request: &Request<'_>) -> Result<(), Http1Error> {
    check(request).map_err(Http1Error::InvalidRequest)?;
    out.write_all(&head_bytes(request))?;
    out.write_all(request.body)?;
    out.flush()?;
    Ok(())
}

/// The reason `request` is refused, as a fixed phrase, or `Ok`.
fn check(request: &Request<'_>) -> Result<(), &'static str> {
    if !matches!(request.method, "GET" | "POST") {
        return Err("the method must be GET or POST");
    }
    if request.method == "GET" && !request.body.is_empty() {
        return Err("a GET request has no body");
    }
    if !is_origin_form(request.target) {
        return Err("the target must be a path of visible ASCII starting with /");
    }
    if request.host.is_empty() || !request.host.bytes().all(is_host_byte) {
        return Err("the host must be a DNS name or an address, with an optional port");
    }
    for &(name, value) in request.headers {
        check_header(name, value)?;
    }
    Ok(())
}

/// One caller header: a token name that the writer does not set itself, and a value without
/// CR, LF or NUL.
fn check_header(name: &str, value: &str) -> Result<(), &'static str> {
    if name.is_empty() || !name.bytes().all(is_token_byte) {
        return Err("a header name must be an RFC 7230 token");
    }
    if RESERVED_HEADERS
        .iter()
        .any(|reserved| name.eq_ignore_ascii_case(reserved))
    {
        return Err("Host, Content-Length, Connection and Transfer-Encoding are set by the writer");
    }
    if value.bytes().any(|byte| matches!(byte, b'\r' | b'\n' | 0)) {
        return Err("a header value must not hold CR, LF or NUL");
    }
    Ok(())
}

/// A non-empty target that starts with `/` and holds only visible ASCII (0x21 to 0x7E).
fn is_origin_form(target: &str) -> bool {
    target.starts_with('/') && target.bytes().all(|byte| byte.is_ascii_graphic())
}

/// A byte of a host name, an IPv4 address, or a bracketed IPv6 address, with a port.
fn is_host_byte(byte: u8) -> bool {
    byte.is_ascii_alphanumeric() || matches!(byte, b'.' | b':' | b'-' | b'[' | b']')
}

/// The `tchar`s of RFC 7230 section 3.2.6 that are not ASCII letters or digits.
const TOKEN_PUNCTUATION: &[u8] = b"!#$%&'*+-.^_`|~";

/// A `tchar` of RFC 7230 section 3.2.6: an ASCII letter or digit, or one of
/// [`TOKEN_PUNCTUATION`].
fn is_token_byte(byte: u8) -> bool {
    byte.is_ascii_alphanumeric() || TOKEN_PUNCTUATION.contains(&byte)
}

/// The request line and header fields, up to and including the empty line.
fn head_bytes(request: &Request<'_>) -> Vec<u8> {
    let mut lines = vec![
        format!("{} {} HTTP/1.1", request.method, request.target),
        format!("Host: {}", request.host),
    ];
    lines.extend(
        request
            .headers
            .iter()
            .map(|&(name, value)| format!("{name}: {value}")),
    );
    if request.method == "POST" || !request.body.is_empty() {
        lines.push(format!("Content-Length: {}", request.body.len()));
    }
    lines.push("Connection: close".to_owned());
    let mut head = String::new();
    for line in lines {
        head.push_str(&line);
        head.push_str("\r\n");
    }
    head.push_str("\r\n");
    head.into_bytes()
}

#[cfg(test)]
mod tests {
    use super::*;

    const SECRET: &str = "sk-live-DO-NOT-LEAK-7f3a";

    fn post<'a>(headers: &'a [(&'a str, &'a str)], body: &'a [u8]) -> Request<'a> {
        Request {
            method: "POST",
            target: "/v1/messages",
            host: "api.example.com",
            headers,
            body,
        }
    }

    fn written(request: &Request<'_>) -> Result<Vec<u8>, Http1Error> {
        let mut out = Vec::new();
        write_request(&mut out, request)?;
        Ok(out)
    }

    fn refusal(request: &Request<'_>) -> &'static str {
        let mut out = Vec::new();
        match write_request(&mut out, request) {
            Err(Http1Error::InvalidRequest(reason)) => {
                assert!(out.is_empty(), "nothing is written before a refusal");
                reason
            }
            other => panic!("expected a refusal, got {other:?}"),
        }
    }

    #[test]
    fn post_bytes_are_exact() {
        let headers = [("content-type", "application/json"), ("x-api-key", SECRET)];
        let bytes = written(&post(&headers, b"{\"a\":1}")).unwrap();
        let expected = format!(
            "POST /v1/messages HTTP/1.1\r\nHost: api.example.com\r\ncontent-type: \
             application/json\r\nx-api-key: {SECRET}\r\nContent-Length: 7\r\nConnection: \
             close\r\n\r\n{{\"a\":1}}"
        );
        assert_eq!(String::from_utf8(bytes).unwrap(), expected);
    }

    #[test]
    fn an_empty_post_still_says_content_length_zero() {
        let bytes = written(&post(&[], b"")).unwrap();
        assert_eq!(
            bytes,
            b"POST /v1/messages HTTP/1.1\r\nHost: api.example.com\r\nContent-Length: 0\r\n\
              Connection: close\r\n\r\n"
        );
    }

    #[test]
    fn get_bytes_have_no_content_length() {
        let request = Request {
            method: "GET",
            target: "/tool?q=a%20b&x=1",
            host: "[2001:db8::1]:8443",
            headers: &[("Accept", " text/plain ")],
            body: b"",
        };
        assert_eq!(
            written(&request).unwrap(),
            b"GET /tool?q=a%20b&x=1 HTTP/1.1\r\nHost: [2001:db8::1]:8443\r\nAccept:  text/plain \
              \r\nConnection: close\r\n\r\n"
        );
    }

    #[test]
    fn refuses_bad_methods_targets_and_hosts() {
        let mut request = post(&[], b"x");
        for method in ["PUT", "get", "HEAD", ""] {
            request.method = method;
            assert_eq!(refusal(&request), "the method must be GET or POST");
        }
        request.method = "GET";
        assert_eq!(refusal(&request), "a GET request has no body");
        request = post(&[], b"");
        for target in ["", "v1", "*", "/a b", "/a\tb", "/\x7f", "/\u{e9}", "/a\r\n"] {
            request.target = target;
            assert!(refusal(&request).starts_with("the target"), "{target:?}");
        }
        request = post(&[], b"");
        for host in ["", "a b", "a/b", "a@b", "a\r\nb", "\u{e9}.example", "a_b"] {
            request.host = host;
            assert!(refusal(&request).starts_with("the host"), "{host:?}");
        }
    }

    #[test]
    fn refuses_bad_and_reserved_headers_without_quoting_them() {
        let bad: [(&str, &str, &str); 9] = [
            ("", "v", "a header name must be an RFC 7230 token"),
            ("x y", "v", "a header name must be an RFC 7230 token"),
            ("x:y", "v", "a header name must be an RFC 7230 token"),
            ("x\u{e9}", "v", "a header name must be an RFC 7230 token"),
            (
                "x-key",
                "a\r\nInjected: 1",
                "a header value must not hold CR, LF or NUL",
            ),
            ("x-key", "a\0", "a header value must not hold CR, LF or NUL"),
            (
                "HOST",
                "evil",
                "Host, Content-Length, Connection and Transfer-Encoding are set by the writer",
            ),
            (
                "content-length",
                "1",
                "Host, Content-Length, Connection and Transfer-Encoding are set by the writer",
            ),
            (
                "Transfer-Encoding",
                "chunked",
                "Host, Content-Length, Connection and Transfer-Encoding are set by the writer",
            ),
        ];
        for (name, value, reason) in bad {
            let headers = [(name, value)];
            assert_eq!(refusal(&post(&headers, b"")), reason, "{name:?}");
        }
        let headers = [("x-api-key", SECRET), ("bad name", SECRET)];
        let error = write_request(&mut Vec::new(), &post(&headers, b"")).unwrap_err();
        assert!(!error.to_string().contains(SECRET));
    }

    #[test]
    fn debug_never_shows_header_values() {
        let headers = [("x-api-key", SECRET)];
        let shown = format!("{:?}", post(&headers, b"body"));
        assert!(
            shown.contains("x-api-key") && !shown.contains(SECRET),
            "{shown}"
        );
    }

    #[test]
    fn debug_never_shows_the_query() {
        let target = format!("/v1/x?key={SECRET}");
        let request = Request {
            target: &target,
            ..post(&[], b"")
        };
        let shown = format!("{request:?}");
        assert!(
            shown.contains("/v1/x?…") && !shown.contains(SECRET),
            "{shown}"
        );
    }
}
