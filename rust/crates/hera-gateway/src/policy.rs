//! The check stage: everything decided before any network step. Every refusal here is a failure
//! at stage `check`, so `may_have_arrived` is false.

use std::borrow::Cow;

use hera_ipc::{Destination, DestinationKind, FailureCode, Scheme, Stage};
use hera_netcheck::is_loopback_host;

use crate::failure::Failure;

/// Header names an `exchange` may not carry, compared ignoring ASCII case: framing and
/// connection headers the child sets itself or never sends. Names starting with `proxy-` are
/// refused too (see [`check_headers`]).
const REFUSED_HEADERS: [&str; 5] = [
    "content-length",
    "transfer-encoding",
    "connection",
    "te",
    "upgrade",
];

/// Names a secret header may not have: the child or the HTTP writer sets these itself.
const REFUSED_SECRET_HEADERS: [&str; 4] =
    ["host", "content-length", "transfer-encoding", "connection"];

/// Which message asks for the check.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum Purpose {
    /// A `resolve`.
    Resolve,
    /// An `open`.
    Open,
    /// An `exchange`, one-shot or on a held connection.
    Exchange,
}

/// The configured destination called `name`, or `unknown_destination`.
pub(crate) fn find<'a>(
    destinations: &'a [Destination],
    name: &str,
) -> Result<&'a Destination, Failure> {
    destinations
        .iter()
        .find(|destination| destination.name == name)
        .ok_or(refused(FailureCode::UnknownDestination))
}

/// The rules about the destination itself, in this order:
///
/// 1. `resolve` and `open` are refused for a model destination (`invalid_request`): models
///    always take the one-shot path;
/// 2. `local: true` with a host that is not loopback is `invalid_request`, and then `http` to a
///    host that is not loopback is `cleartext_refused`, both as `Gateway.add_destination`
///    checks them (`is_loopback_url`);
/// 3. a tool or worker destination must be `https` (`cleartext_refused`), as
///    `tool_url_problem` and `worker_url_problem` require;
/// 4. a secret header named `Host`, `Content-Length`, `Transfer-Encoding` or `Connection`
///    (any case) is `invalid_request`.
pub(crate) fn check_destination(
    destination: &Destination,
    purpose: Purpose,
) -> Result<(), Failure> {
    if destination.kind == DestinationKind::Model && purpose != Purpose::Exchange {
        return Err(refused(FailureCode::InvalidRequest));
    }
    let loopback = is_loopback_host(&url_hostname(&destination.host));
    if destination.local && !loopback {
        return Err(refused(FailureCode::InvalidRequest));
    }
    if destination.scheme == Scheme::Http
        && (!loopback || destination.kind != DestinationKind::Model)
    {
        return Err(refused(FailureCode::CleartextRefused));
    }
    let mut secret_names = destination.secret_headers.iter().map(|(name, _)| name);
    if secret_names.any(|name| is_one_of(name, &REFUSED_SECRET_HEADERS)) {
        return Err(refused(FailureCode::InvalidRequest));
    }
    Ok(())
}

/// An `exchange` target must start with the destination's `path_prefix`
/// (`target_outside_prefix`).
pub(crate) fn check_target(destination: &Destination, target: &str) -> Result<(), Failure> {
    if target.starts_with(&destination.path_prefix) {
        Ok(())
    } else {
        Err(refused(FailureCode::TargetOutsidePrefix))
    }
}

/// Refuses (`invalid_request`) an `exchange` header named like one of the destination's secret
/// headers, like a framing or connection header (`Content-Length`, `Transfer-Encoding`,
/// `Connection`, `TE`, `Upgrade`), or starting with `Proxy-`; names are compared ignoring ASCII
/// case. `Host` is checked by [`request_host`]. A request can thus never override a key, and the
/// child alone decides how the request is framed.
pub(crate) fn check_headers(
    destination: &Destination,
    headers: &[(String, String)],
) -> Result<(), Failure> {
    for (name, _) in headers {
        let secret = destination
            .secret_headers
            .iter()
            .any(|(secret_name, _)| secret_name.eq_ignore_ascii_case(name));
        let proxy = name
            .get(..6)
            .is_some_and(|start| start.eq_ignore_ascii_case("proxy-"));
        if secret || proxy || is_one_of(name, &REFUSED_HEADERS) {
            return Err(refused(FailureCode::InvalidRequest));
        }
    }
    Ok(())
}

/// The `Host` value to send: the exchange's own `Host` header if it has one, else the
/// destination's host, with `:port` when the port is not the scheme's default. An IPv6 address
/// is written in brackets.
///
/// Python sends the URL's `netloc` (`_call_tool`, `_post_worker`), which the parent passes as
/// the `Host` header; the child accepts it only when it names the destination: `host` or
/// `host:port`, ignoring ASCII case. Anything else, or more than one `Host` header, is
/// `invalid_request`.
pub(crate) fn request_host<'a>(
    destination: &Destination,
    headers: &'a [(String, String)],
) -> Result<Cow<'a, str>, Failure> {
    let mut given = headers
        .iter()
        .filter(|(name, _)| name.eq_ignore_ascii_case("host"))
        .map(|(_, value)| value.as_str());
    let first = given.next();
    if given.next().is_some() {
        return Err(refused(FailureCode::InvalidRequest));
    }
    let host = authority_host(&destination.host);
    let with_port = format!("{host}:{}", destination.port);
    match first {
        None if destination.port == default_port(destination.scheme) => Ok(Cow::Owned(host)),
        None => Ok(Cow::Owned(with_port)),
        Some(value)
            if value.eq_ignore_ascii_case(&host) || value.eq_ignore_ascii_case(&with_port) =>
        {
            Ok(Cow::Borrowed(value))
        }
        Some(_) => Err(refused(FailureCode::InvalidRequest)),
    }
}

/// The host as `urlsplit(url).hostname` gives it, the form `is_loopback_url` judges: lower case
/// and without IPv6 brackets.
fn url_hostname(host: &str) -> String {
    let bare = host
        .strip_prefix('[')
        .and_then(|inner| inner.strip_suffix(']'))
        .unwrap_or(host);
    bare.to_ascii_lowercase()
}

/// The host as written in a `Host` header: an IPv6 address in brackets, anything else as it is.
fn authority_host(host: &str) -> String {
    if host.contains(':') && !host.starts_with('[') {
        format!("[{host}]")
    } else {
        host.to_owned()
    }
}

/// 80 for `http`, 443 for `https`.
fn default_port(scheme: Scheme) -> u16 {
    match scheme {
        Scheme::Http => 80,
        Scheme::Https => 443,
    }
}

/// Whether `name` equals one of `names`, ignoring ASCII case.
fn is_one_of(name: &str, names: &[&str]) -> bool {
    names
        .iter()
        .any(|candidate| name.eq_ignore_ascii_case(candidate))
}

/// A refusal at stage `check`.
const fn refused(code: FailureCode) -> Failure {
    Failure::new(code, Stage::Check)
}

#[cfg(test)]
mod tests {
    use hera_ipc::{Destination, FailureCode, Stage};
    use serde_json::{Value, json};

    use super::{Purpose, check_destination, check_headers, check_target, find, request_host};
    use crate::failure::Failure;

    fn destination(fields: &Value) -> Destination {
        let mut value = json!({
            "name": "tool:search",
            "kind": "tool",
            "scheme": "https",
            "host": "tool.hera.test",
            "port": 443,
            "path_prefix": "/v1/",
            "secret_headers": [["Authorization", "Bearer invented"]],
            "local": false,
            "timeout_ms": 10_000,
            "max_response_bytes": 1_000,
        });
        for (key, field) in fields.as_object().unwrap() {
            value[key] = field.clone();
        }
        serde_json::from_value(value).unwrap()
    }

    fn refused(code: FailureCode) -> Result<(), Failure> {
        Err(Failure::new(code, Stage::Check))
    }

    fn headers(pairs: &[(&str, &str)]) -> Vec<(String, String)> {
        pairs
            .iter()
            .map(|&(name, value)| (name.to_owned(), value.to_owned()))
            .collect()
    }

    #[test]
    fn finds_destinations_by_name() {
        let all = [destination(&json!({}))];
        assert_eq!(find(&all, "tool:search").unwrap().name, "tool:search");
        assert_eq!(
            find(&all, "tool:other").map(|_| ()),
            refused(FailureCode::UnknownDestination)
        );
    }

    #[test]
    fn models_take_only_the_one_shot_path() {
        let model = destination(&json!({"kind": "model"}));
        assert_eq!(check_destination(&model, Purpose::Exchange), Ok(()));
        for purpose in [Purpose::Resolve, Purpose::Open] {
            assert_eq!(
                check_destination(&model, purpose),
                refused(FailureCode::InvalidRequest)
            );
        }
        assert_eq!(
            check_destination(&destination(&json!({})), Purpose::Open),
            Ok(())
        );
    }

    #[test]
    fn cleartext_only_to_a_loopback_model() {
        let local_model = |host: &str| {
            destination(&json!({"kind": "model", "scheme": "http", "host": host, "local": true}))
        };
        for host in [
            "127.0.0.1",
            "localhost",
            "::1",
            "[::1]",
            "LOCALHOST",
            "127.9.9.9",
        ] {
            assert_eq!(
                check_destination(&local_model(host), Purpose::Exchange),
                Ok(()),
                "{host}"
            );
        }
        let remote = destination(&json!({"kind": "model", "scheme": "http", "host": "api.test"}));
        assert_eq!(
            check_destination(&remote, Purpose::Exchange),
            refused(FailureCode::CleartextRefused)
        );
        let tool = destination(&json!({"scheme": "http", "host": "127.0.0.1"}));
        assert_eq!(
            check_destination(&tool, Purpose::Exchange),
            refused(FailureCode::CleartextRefused)
        );
    }

    #[test]
    fn local_with_a_remote_host_is_checked_first() {
        let lying = destination(&json!({"kind": "model", "scheme": "http", "local": true}));
        assert_eq!(
            check_destination(&lying, Purpose::Exchange),
            refused(FailureCode::InvalidRequest)
        );
    }

    #[test]
    fn secret_headers_may_not_frame_the_request() {
        for name in ["host", "Content-Length", "TRANSFER-ENCODING", "connection"] {
            let dest = destination(&json!({"secret_headers": [[name, "x"]]}));
            assert_eq!(
                check_destination(&dest, Purpose::Exchange),
                refused(FailureCode::InvalidRequest),
                "{name}"
            );
        }
    }

    #[test]
    fn targets_must_start_with_the_prefix() {
        let dest = destination(&json!({}));
        assert_eq!(check_target(&dest, "/v1/search"), Ok(()));
        assert_eq!(
            check_target(&dest, "/v2/search"),
            refused(FailureCode::TargetOutsidePrefix)
        );
        assert_eq!(
            check_target(&dest, "/v1"),
            refused(FailureCode::TargetOutsidePrefix)
        );
    }

    #[test]
    fn refuses_headers_that_shadow_a_secret_or_frame_the_request() {
        let dest = destination(&json!({}));
        let accepted = headers(&[("User-Agent", "hera-toolpack/1"), ("X-Te", "1")]);
        assert_eq!(check_headers(&dest, &accepted), Ok(()));
        for name in [
            "authorization",
            "Content-Length",
            "transfer-encoding",
            "Connection",
            "TE",
            "upgrade",
            "Proxy-Authorization",
            "proxy-connection",
        ] {
            assert_eq!(
                check_headers(&dest, &headers(&[(name, "x")])),
                refused(FailureCode::InvalidRequest),
                "{name}"
            );
        }
    }

    #[test]
    fn host_defaults_to_the_destination() {
        let dest = destination(&json!({}));
        assert_eq!(request_host(&dest, &[]).unwrap(), "tool.hera.test");
        let dest = destination(&json!({"port": 8443}));
        assert_eq!(request_host(&dest, &[]).unwrap(), "tool.hera.test:8443");
        let dest =
            destination(&json!({"kind": "model", "scheme": "http", "host": "::1", "port": 8080}));
        assert_eq!(request_host(&dest, &[]).unwrap(), "[::1]:8080");
        let dest =
            destination(&json!({"kind": "model", "scheme": "http", "host": "::1", "port": 80}));
        assert_eq!(request_host(&dest, &[]).unwrap(), "[::1]");
    }

    #[test]
    fn a_given_host_must_name_the_destination() {
        let dest = destination(&json!({"port": 8443}));
        for value in ["tool.hera.test", "TOOL.hera.test:8443"] {
            let given = headers(&[("Host", value)]);
            assert_eq!(request_host(&dest, &given).unwrap(), value);
        }
        for value in ["other.test", "tool.hera.test:443", "tool.hera.test.", ""] {
            let given = headers(&[("host", value)]);
            assert_eq!(
                request_host(&dest, &given).map(|_| ()),
                refused(FailureCode::InvalidRequest),
                "{value}"
            );
        }
        let twice = headers(&[("Host", "tool.hera.test"), ("HOST", "tool.hera.test")]);
        assert_eq!(
            request_host(&dest, &twice).map(|_| ()),
            refused(FailureCode::InvalidRequest)
        );
    }
}
