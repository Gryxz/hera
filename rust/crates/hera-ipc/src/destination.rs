//! `Destination`: one place the gateway may send to, as configured by Python (section 3.5).

use std::path::PathBuf;

use serde::Deserialize;

use crate::secret::SecretValue;

/// What a destination is used for. Mirrors the destination kinds of `gateway.py`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum DestinationKind {
    /// A model provider or a local model server.
    Model,
    /// An http tool pack's endpoint (`tool:<pack>`).
    Tool,
    /// Another member's worker, reached over mutual TLS with a pinned certificate.
    Worker,
}

/// The URL scheme of a destination.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Scheme {
    /// Cleartext HTTP. The gateway accepts it only when the host is loopback (see
    /// [`Destination::local`]).
    Http,
    /// HTTP over TLS.
    Https,
}

/// Mutual-TLS settings of a worker destination. Mirrors `WorkerEndpoint` in `gateway.py`.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct WorkerTls {
    /// PEM file with this member's client certificate.
    pub client_cert_path: PathBuf,
    /// PEM file with the private key of that certificate.
    pub client_key_path: PathBuf,
    /// SHA-256 of the worker's certificate (DER), as 64 lower-case hex digits.
    pub pin_sha256: String,
}

/// One destination the gateway may send to.
///
/// Received in a `configure` frame. The child adds `secret_headers` to every request it sends
/// here and never echoes them. Decoding refuses unknown fields; [`Destination::problem`] then
/// checks the rules that span fields.
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Destination {
    /// The key Python uses for this destination: `tool:<pack>`, a worker name, or a model
    /// destination name. Unique within one `configure`.
    pub name: String,
    /// What the destination is used for.
    pub kind: DestinationKind,
    /// `http` or `https`.
    pub scheme: Scheme,
    /// The host name or address literal to resolve and connect to.
    pub host: String,
    /// The TCP port.
    pub port: u16,
    /// Every `exchange` target for this destination must start with this prefix.
    pub path_prefix: String,
    /// Header name and value pairs the child adds to every request, such as an API key.
    pub secret_headers: Vec<(String, SecretValue)>,
    /// `true` only for a loopback destination.
    ///
    /// Whether `http` is accepted does not depend on this field: it is accepted exactly when the
    /// host is loopback by the rule of `is_loopback_url` in `gateway.py`, as
    /// `Gateway.add_destination` decides it, and refused otherwise with `cleartext_refused`; see
    /// [`FailureCode::CleartextRefused`] for the rule. `local: true` with a host that is not
    /// loopback is `invalid_request`, which is checked first.
    ///
    /// [`FailureCode::CleartextRefused`]: crate::FailureCode::CleartextRefused
    pub local: bool,
    /// Upper bound on one exchange in milliseconds; the smaller of this and the exchange's
    /// `deadline_ms` applies.
    pub timeout_ms: u32,
    /// Cap on the response body, in bytes.
    ///
    /// For a `tool` or `worker` destination the body is read as `http.client`'s `read(n)` reads
    /// it, with `n` this cap: cut at `n` bytes without a failure, so the parent can pass its own
    /// cap plus one and tell a cut body from one that fits (`_call_tool` and `_post_worker` in
    /// `gateway.py`). Like `read(n)`, it also returns a `Content-Length` body that ends early as
    /// far as it got, where `read()` would raise `IncompleteRead`. For a `model` destination a
    /// longer body is `response_too_large`.
    pub max_response_bytes: u32,
    /// Mutual-TLS settings; present exactly when `kind` is `worker`.
    #[serde(default)]
    pub worker: Option<WorkerTls>,
}

impl Destination {
    /// Why this destination is inconsistent, or `None` if it is acceptable.
    ///
    /// Checks only the rules that need no network knowledge: a non-empty name and host, a
    /// non-zero port and timeout, a path prefix that starts with `/`, `worker` settings present
    /// exactly for a worker, and a pin of 64 lower-case hex digits (as `_is_hex64` in
    /// `gateway.py`). Whether the host is loopback, and so whether `local` and `http` are
    /// allowed, is decided by the gateway when it sends, as in Python.
    #[must_use]
    pub fn problem(&self) -> Option<&'static str> {
        if self.name.is_empty() {
            return Some("name is empty");
        }
        if self.host.is_empty() {
            return Some("host is empty");
        }
        if self.port == 0 {
            return Some("port is 0");
        }
        if !self.path_prefix.starts_with('/') {
            return Some("path_prefix does not start with /");
        }
        if self.timeout_ms == 0 {
            return Some("timeout_ms is 0");
        }
        match (&self.worker, self.kind) {
            (None, DestinationKind::Worker) => Some("a worker destination needs worker settings"),
            (Some(_), DestinationKind::Model | DestinationKind::Tool) => {
                Some("worker settings are allowed only for a worker destination")
            }
            (Some(worker), DestinationKind::Worker) if !is_hex64(&worker.pin_sha256) => {
                Some("pin_sha256 is not 64 lower-case hex digits")
            }
            _ => None,
        }
    }
}

/// True for exactly 64 lower-case hex digits. Mirrors `_is_hex64` in `gateway.py`.
fn is_hex64(text: &str) -> bool {
    text.len() == 64 && text.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
}

#[cfg(test)]
mod tests {
    use super::{Destination, DestinationKind, Scheme, is_hex64};
    use serde_json::json;

    fn model_json() -> serde_json::Value {
        json!({
            "name": "anthropic",
            "kind": "model",
            "scheme": "https",
            "host": "api.example.com",
            "port": 443,
            "path_prefix": "/v1/",
            "secret_headers": [["x-api-key", "sk-test-secret"]],
            "local": false,
            "timeout_ms": 60_000,
            "max_response_bytes": 2_000_000,
        })
    }

    fn worker_json() -> serde_json::Value {
        let mut value = model_json();
        value["kind"] = json!("worker");
        value["name"] = json!("alex-mac");
        value["worker"] = json!({
            "client_cert_path": "/keys/me.pem",
            "client_key_path": "/keys/me.key",
            "pin_sha256": "ab".repeat(32),
        });
        value
    }

    fn parse(value: serde_json::Value) -> Destination {
        serde_json::from_value(value).unwrap()
    }

    #[test]
    fn decodes_a_model_destination() {
        let dest = parse(model_json());
        assert_eq!(dest.kind, DestinationKind::Model);
        assert_eq!(dest.scheme, Scheme::Https);
        assert_eq!(dest.secret_headers[0].0, "x-api-key");
        assert_eq!(dest.secret_headers[0].1.expose(), "sk-test-secret");
        assert!(dest.worker.is_none());
        assert_eq!(dest.problem(), None);
    }

    #[test]
    fn decodes_a_worker_destination() {
        let dest = parse(worker_json());
        assert_eq!(dest.problem(), None);
        assert_eq!(dest.worker.unwrap().pin_sha256, "ab".repeat(32));
    }

    #[test]
    fn debug_output_never_contains_the_secret() {
        let printed = format!("{:?}", parse(model_json()));
        assert!(!printed.contains("sk-test-secret"), "{printed}");
    }

    #[test]
    fn refuses_unknown_and_missing_fields() {
        let mut extra = model_json();
        extra["verify_tls"] = json!(false);
        assert!(serde_json::from_value::<Destination>(extra).is_err());

        let mut missing = model_json();
        missing.as_object_mut().unwrap().remove("path_prefix");
        assert!(serde_json::from_value::<Destination>(missing).is_err());

        let mut worker = worker_json();
        worker["worker"]["skip_pin"] = json!(true);
        assert!(serde_json::from_value::<Destination>(worker).is_err());
    }

    #[test]
    fn refuses_unknown_kinds_schemes_and_bad_ports() {
        for (field, value) in [
            ("kind", json!("proxy")),
            ("scheme", json!("ftp")),
            ("scheme", json!("HTTPS")),
            ("port", json!(65_536)),
            ("port", json!(-1)),
            ("local", json!("yes")),
        ] {
            let mut bad = model_json();
            bad[field] = value;
            assert!(
                serde_json::from_value::<Destination>(bad).is_err(),
                "{field}"
            );
        }
    }

    #[test]
    fn refuses_secret_headers_that_are_not_pairs() {
        for value in [
            json!([["x-api-key"]]),
            json!([["a", "b", "c"]]),
            json!({"x-api-key": "k"}),
        ] {
            let mut bad = model_json();
            bad["secret_headers"] = value;
            assert!(serde_json::from_value::<Destination>(bad).is_err());
        }
    }

    #[test]
    fn reports_inconsistent_destinations() {
        let cases = [
            ("name", json!(""), "name is empty"),
            ("host", json!(""), "host is empty"),
            ("port", json!(0), "port is 0"),
            (
                "path_prefix",
                json!("v1/"),
                "path_prefix does not start with /",
            ),
            ("timeout_ms", json!(0), "timeout_ms is 0"),
            (
                "kind",
                json!("worker"),
                "a worker destination needs worker settings",
            ),
        ];
        for (field, value, expected) in cases {
            let mut bad = model_json();
            bad[field] = value;
            assert_eq!(parse(bad).problem(), Some(expected), "{field}");
        }

        let mut tool_with_worker = worker_json();
        tool_with_worker["kind"] = json!("tool");
        assert_eq!(
            parse(tool_with_worker).problem(),
            Some("worker settings are allowed only for a worker destination")
        );

        let mut bad_pin = worker_json();
        bad_pin["worker"]["pin_sha256"] = json!("AB".repeat(32));
        assert_eq!(
            parse(bad_pin).problem(),
            Some("pin_sha256 is not 64 lower-case hex digits")
        );
    }

    #[test]
    fn hex64_matches_the_python_rule() {
        assert!(is_hex64(&"0123456789abcdef".repeat(4)));
        assert!(!is_hex64(&"0".repeat(63)));
        assert!(!is_hex64(&"0".repeat(65)));
        assert!(!is_hex64(&"g".repeat(64)));
        assert!(!is_hex64(&"A".repeat(64)));
        // 64 bytes but not 64 hex characters.
        assert!(!is_hex64(&"é".repeat(32)));
    }
}
