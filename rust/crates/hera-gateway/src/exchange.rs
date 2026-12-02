//! Writing one request and reading its response (stages `write` and `read`).
//!
//! Mirrors the request and read steps of `_call_tool` and `_post_worker` (`c.request`,
//! `c.getresponse`, `resp.read(n)`) and of `_post` (urllib's `opener.open` and `resp.read()`)
//! in `gateway.py`. Nothing is followed: every status, 3xx included, is returned as a response
//! (owner decision D-REDIRECT), and `Location` is never read.

use std::borrow::Cow;
use std::io::{self, BufWriter};

use hera_http1::{BodyRead, Request, Response, read_response, write_request};
use hera_ipc::{Destination, DestinationKind, Exchange, FailureCode, MAX_BODY_LEN, Stage};

use crate::connect::Connection;
use crate::failure::Failure;
use crate::policy;

/// The largest body a `response` frame can carry.
fn frame_body_limit() -> usize {
    usize::try_from(MAX_BODY_LEN).unwrap_or(usize::MAX)
}

/// A request that passed the check stage, borrowing everything it sends.
///
/// Deliberately has no `Debug`: its header list holds the destination's secret values.
pub(crate) struct PreparedRequest<'a> {
    method: &'static str,
    target: &'a str,
    host: Cow<'a, str>,
    headers: Vec<(&'a str, &'a str)>,
    body: &'a [u8],
    body_read: BodyRead,
}

impl PreparedRequest<'_> {
    /// The request as `hera_http1` writes it.
    fn as_http1(&self) -> Request<'_> {
        Request {
            method: self.method,
            target: self.target,
            host: &self.host,
            headers: &self.headers,
            body: self.body,
        }
    }
}

/// Checks an exchange against its destination and prepares its request, before any network
/// step. Refuses at stage `check`: a target outside the prefix, a refused header or `Host`
/// (see [`policy::check_headers`] and [`policy::request_host`]), and anything
/// `hera_http1::write_request` would refuse, such as a `GET` with a body or a header value
/// holding a line break.
pub(crate) fn prepare<'a>(
    destination: &'a Destination,
    exchange: &'a Exchange,
    body: &'a [u8],
) -> Result<PreparedRequest<'a>, Failure> {
    policy::check_target(destination, &exchange.target)?;
    policy::check_headers(destination, &exchange.headers)?;
    let request = PreparedRequest {
        method: exchange.method.as_str(),
        target: &exchange.target,
        host: policy::request_host(destination, &exchange.headers)?,
        headers: header_list(destination, &exchange.headers),
        body,
        body_read: body_read(destination),
    };
    // `write_request` refuses before writing any byte, so writing into a sink checks the request
    // without sending anything.
    write_request(&mut io::sink(), &request.as_http1())
        .map_err(|error| Failure::from_http1(&error, Stage::Check))?;
    Ok(request)
}

/// Every header after `Host`, in the order written: `Accept-Encoding: identity` unless the
/// exchange or a secret header names it (as `http.client.putrequest` adds it), then the
/// exchange's headers in order, then the destination's secret headers in order (as
/// `headers.update(dest.headers)` puts them last). `Host` is written by `hera_http1`.
///
/// This is the only place a secret value is read: `SecretValue::expose` is called here and
/// nowhere else.
fn header_list<'a>(
    destination: &'a Destination,
    headers: &'a [(String, String)],
) -> Vec<(&'a str, &'a str)> {
    let names_accept_encoding = headers
        .iter()
        .map(|(name, _)| name)
        .chain(destination.secret_headers.iter().map(|(name, _)| name))
        .any(|name| name.eq_ignore_ascii_case("accept-encoding"));
    let mut list = Vec::new();
    if !names_accept_encoding {
        list.push(("Accept-Encoding", "identity"));
    }
    list.extend(
        headers
            .iter()
            .filter(|(name, _)| !name.eq_ignore_ascii_case("host"))
            .map(|(name, value)| (name.as_str(), value.as_str())),
    );
    list.extend(
        destination
            .secret_headers
            .iter()
            .map(|(name, value)| (name.as_str(), value.expose())),
    );
    list
}

/// How much of the body to read for a destination of this kind.
///
/// A tool or worker body is cut at `max_response_bytes` without an error, as `resp.read(n)`
/// does in `_call_tool` and `_post_worker`; a model body over `max_response_bytes` is
/// `response_too_large` (Python's `resp.read()` has no cap). Both are also bounded by what a
/// frame can carry: see [`send`].
fn body_read(destination: &Destination) -> BodyRead {
    let cap = usize::try_from(destination.max_response_bytes).unwrap_or(usize::MAX);
    match destination.kind {
        DestinationKind::Model => BodyRead::All {
            max: cap.min(frame_body_limit()),
        },
        DestinationKind::Tool | DestinationKind::Worker => {
            BodyRead::UpTo(cap.min(frame_body_limit().saturating_add(1)))
        }
    }
}

/// Writes the request on `connection` and reads the response.
///
/// Fails at stage `write` or `read` as [`Failure::from_http1`] classifies the error. A tool or
/// worker body longer than a frame can carry (16 MiB) is `response_too_large` rather than a
/// silent cut, so the parent never mistakes a cut body for a whole one.
pub(crate) fn send(
    connection: &mut Connection,
    request: &PreparedRequest<'_>,
) -> Result<Response, Failure> {
    write_request(&mut BufWriter::new(&mut *connection), &request.as_http1())
        .map_err(|error| Failure::from_http1(&error, Stage::Write))?;
    let response = read_response(connection, request.body_read)
        .map_err(|error| Failure::from_http1(&error, Stage::Read))?;
    if response.body.len() > frame_body_limit() {
        return Err(RESPONSE_TOO_LARGE);
    }
    Ok(response)
}

/// `response_too_large` at stage `read`: also used when the response's headers do not fit in a
/// frame header.
pub(crate) const RESPONSE_TOO_LARGE: Failure =
    Failure::new(FailureCode::ResponseTooLarge, Stage::Read);

#[cfg(test)]
mod tests {
    use hera_http1::BodyRead;
    use hera_ipc::{Destination, Exchange, FailureCode, Stage};
    use serde_json::{Value, json};

    use super::{body_read, prepare};
    use crate::failure::Failure;

    const SECRET: &str = "Bearer invented-unit-secret";

    fn destination(kind: &str, max: u64) -> Destination {
        serde_json::from_value(json!({
            "name": "dest",
            "kind": kind,
            "scheme": "https",
            "host": "tool.hera.test",
            "port": 443,
            "path_prefix": "/v1/",
            "secret_headers": [["Authorization", SECRET]],
            "local": false,
            "timeout_ms": 10_000,
            "max_response_bytes": max,
        }))
        .unwrap()
    }

    fn exchange(method: &str, headers: &Value) -> Exchange {
        serde_json::from_value(json!({
            "id": 1,
            "dest": "dest",
            "method": method,
            "target": "/v1/search",
            "headers": headers,
            "deadline_ms": 1_000,
        }))
        .unwrap()
    }

    #[test]
    fn headers_are_written_in_python_order() {
        let dest = destination("tool", 100);
        let exchange = exchange(
            "POST",
            &json!([
                ["Host", "tool.hera.test"],
                ["User-Agent", "hera-toolpack/1"]
            ]),
        );
        let request = prepare(&dest, &exchange, b"{}").unwrap();
        assert_eq!(request.host, "tool.hera.test");
        assert_eq!(
            request.headers,
            [
                ("Accept-Encoding", "identity"),
                ("User-Agent", "hera-toolpack/1"),
                ("Authorization", SECRET),
            ]
        );
    }

    #[test]
    fn a_given_accept_encoding_replaces_the_default() {
        let dest = destination("tool", 100);
        let exchange = exchange("GET", &json!([["accept-encoding", "gzip"]]));
        let request = prepare(&dest, &exchange, b"").unwrap();
        assert_eq!(request.headers[0], ("accept-encoding", "gzip"));
        assert_eq!(request.headers.len(), 2);
    }

    #[test]
    fn refuses_what_the_writer_would_refuse_at_check() {
        let dest = destination("tool", 100);
        let refused = Some(Failure::new(FailureCode::InvalidRequest, Stage::Check));
        let get = exchange("GET", &json!([]));
        assert_eq!(prepare(&dest, &get, b"body").err(), refused);
        let broken = exchange("POST", &json!([["X-Note", "a\r\nInjected: 1"]]));
        assert_eq!(prepare(&dest, &broken, b"").err(), refused);
    }

    #[test]
    fn the_body_read_depends_on_the_kind() {
        assert_eq!(body_read(&destination("tool", 100)), BodyRead::UpTo(100));
        assert_eq!(body_read(&destination("worker", 7)), BodyRead::UpTo(7));
        assert_eq!(
            body_read(&destination("model", 100)),
            BodyRead::All { max: 100 }
        );
    }

    #[test]
    fn the_body_read_never_exceeds_a_frame() {
        let huge = u64::from(u32::MAX);
        assert_eq!(
            body_read(&destination("tool", huge)),
            BodyRead::UpTo(16_777_217)
        );
        assert_eq!(
            body_read(&destination("model", huge)),
            BodyRead::All { max: 16_777_216 }
        );
    }
}
