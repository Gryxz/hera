//! The scenarios of DR-RUST-2 section 4.6 item 3 for tool and worker destinations, against local
//! TLS servers reached through `test_resolve` and `test_connect`, and the no-secret-leak test
//! over every scenario. Needs a `test-seams` build.

#![cfg(feature = "test-seams")]

use std::fmt::Write as _;
use std::time::Duration;

use hera_ipc::{ChildFrame, ChildMessage, ExchangeResponse, FailureCode, Opened, Stage};
use rustls::version::{TLS12, TLS13};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};

use crate::protocol::{self, assert_failure, failure_of};
use crate::servers::{Behaviour, Server, find, response, tls};
use crate::support::{Gateway, SECRET, fixture};

/// The tool's host name; its certificate is `tests/fixtures/tool.pem`.
const TOOL_HOST: &str = "tool.hera.test";
/// A global address the tool's name resolves to through `test_resolve`; `test_connect` sends
/// the connection to the local server instead, so nothing ever reaches it.
const GLOBAL: &str = "203.0.114.10";
/// The worker's host name.
const WORKER_HOST: &str = "worker.hera.test";
/// The worker's address: a documentation address, which a worker accepts (it is not local).
const WORKER_ADDRESS: &str = "203.0.113.10";

fn sha256_hex(der: &[u8]) -> String {
    Sha256::digest(der)
        .iter()
        .fold(String::new(), |mut hex, byte| {
            write!(hex, "{byte:02x}").unwrap();
            hex
        })
}

fn tool_destination(max_response_bytes: u32) -> Value {
    json!({
        "name": "tool:search",
        "kind": "tool",
        "scheme": "https",
        "host": TOOL_HOST,
        "port": 443,
        "path_prefix": "/v1/",
        "secret_headers": [["Authorization", SECRET]],
        "local": false,
        "timeout_ms": 5_000,
        "max_response_bytes": max_response_bytes,
    })
}

fn worker_destination(pin: &str, max_response_bytes: u32) -> Value {
    json!({
        "name": "worker-1",
        "kind": "worker",
        "scheme": "https",
        "host": WORKER_HOST,
        "port": 8443,
        "path_prefix": "/v1/dhca",
        "secret_headers": [["Authorization", SECRET]],
        "local": false,
        "timeout_ms": 5_000,
        "max_response_bytes": max_response_bytes,
        "worker": {
            "client_cert_path": fixture("client.pem"),
            "client_key_path": fixture("client.key"),
            "pin_sha256": pin,
        },
    })
}

/// The pin of the worker test server's certificate.
fn worker_pin() -> String {
    sha256_hex(&tls::der("worker.pem"))
}

/// Configures one destination whose `host` resolves to `address`, with connections to `address`
/// sent to `server`, if any.
fn configure(
    gateway: &mut Gateway,
    destination: &Value,
    host: &str,
    address: &str,
    server: Option<&Server>,
) {
    let connect: Vec<Value> = server
        .map(|server| json!([address, server.address().to_string()]))
        .into_iter()
        .collect();
    gateway.configure(json!({
        "destinations": [destination],
        "test_resolve": [[host, address]],
        "test_connect": connect,
    }));
}

fn tls_server(gateway: &mut Gateway, config: rustls::ServerConfig, behaviour: Behaviour) -> Server {
    let server = Server::tls(config, behaviour);
    gateway.track(server.log());
    server
}

fn tool_server(gateway: &mut Gateway, behaviour: Behaviour) -> Server {
    tls_server(gateway, tls::web("tool.pem", "tool.key"), behaviour)
}

fn worker_server(gateway: &mut Gateway, behaviour: Behaviour) -> Server {
    tls_server(gateway, tls::worker(&[&TLS13]), behaviour)
}

fn open(id: u64, dest: &str, address: &str, deadline_ms: u32) -> Value {
    json!({"type": "open", "id": id, "dest": dest, "address": address, "deadline_ms": deadline_ms})
}

fn tool_get(id: u64, deadline_ms: u32) -> Value {
    json!({
        "type": "exchange",
        "id": id,
        "dest": "tool:search",
        "method": "GET",
        "target": "/v1/search?q=hera",
        "headers": [["Host", TOOL_HOST], ["User-Agent", "hera-toolpack/1"]],
        "deadline_ms": deadline_ms,
    })
}

fn worker_post(id: u64, deadline_ms: u32) -> Value {
    json!({
        "type": "exchange",
        "id": id,
        "dest": "worker-1",
        "method": "POST",
        "target": "/v1/dhca",
        "headers": [["Host", "worker.hera.test:8443"], ["Content-Type", "application/octet-stream"]],
        "deadline_ms": deadline_ms,
    })
}

fn opened(frame: &ChildFrame) -> &Opened {
    match &frame.message {
        ChildMessage::Opened(opened) => opened,
        other => panic!("expected opened, got {other:?}"),
    }
}

fn response_of(frame: &ChildFrame) -> &ExchangeResponse {
    match &frame.message {
        ChildMessage::Response(response) => response,
        other => panic!("expected a response, got {other:?}"),
    }
}

/// How many request lines the server received.
fn requests(server: &Server) -> usize {
    server
        .received()
        .windows(9)
        .filter(|window| window == b"HTTP/1.1\r")
        .count()
}

// ---- tool scenarios ---------------------------------------------------------------------------

/// `resolve`, `open` and `exchange` over TLS, with the leaf signed by the test CA.
fn tool_success(gateway: &mut Gateway) {
    let server = tool_server(
        gateway,
        Behaviour::Respond(response("200 OK", &[], b"found")),
    );
    configure(
        gateway,
        &tool_destination(1_000),
        TOOL_HOST,
        GLOBAL,
        Some(&server),
    );

    let resolved = gateway.call(
        &json!({"type": "resolve", "id": 20, "dest": "tool:search"}),
        b"",
    );
    let expected = ChildMessage::Resolved {
        id: 20,
        addresses: vec![GLOBAL.to_owned()],
    };
    assert_eq!(resolved.message, expected);

    let leaf = tls::der("tool.pem");
    let frame = gateway.call(&open(21, "tool:search", GLOBAL, 5_000), b"");
    let header = opened(&frame);
    assert_eq!((header.id, header.address.as_str()), (21, GLOBAL));
    assert_eq!(header.peer_cert_sha256, Some(sha256_hex(&leaf)));
    assert_eq!(frame.body, leaf);

    let frame = gateway.call(&tool_get(21, 5_000), b"");
    let header = response_of(&frame);
    assert_eq!(
        (header.id, header.status, header.address.as_str()),
        (21, 200, GLOBAL)
    );
    assert_eq!(header.peer_cert_sha256, Some(sha256_hex(&leaf)));
    assert_eq!(frame.body, b"found");

    server.wait_until_idle();
    let request = String::from_utf8(server.received()).unwrap();
    let expected = format!(
        "GET /v1/search?q=hera HTTP/1.1\r\nHost: tool.hera.test\r\nAccept-Encoding: identity\r\n\
         User-Agent: hera-toolpack/1\r\nAuthorization: {SECRET}\r\nConnection: close\r\n\r\n"
    );
    assert_eq!(request, expected);
    assert_eq!(server.connections(), 1);
}

/// A one-shot tool exchange: resolve, judge, connect, handshake, write, read in one message.
fn tool_one_shot(gateway: &mut Gateway) {
    let server = tool_server(gateway, Behaviour::Respond(response("200 OK", &[], b"one")));
    configure(
        gateway,
        &tool_destination(1_000),
        TOOL_HOST,
        GLOBAL,
        Some(&server),
    );
    let frame = gateway.call(&tool_get(22, 5_000), b"");
    assert_eq!(response_of(&frame).status, 200);
    assert_eq!(frame.body, b"one");
    assert_eq!(server.connections(), 1);
}

/// A tool's 3xx is returned with its body on the held connection; nothing is followed.
fn tool_redirect(gateway: &mut Gateway) {
    let reply = response(
        "301 Moved",
        &[("Location", "https://tool.hera.test/v1/other")],
        b"gone",
    );
    let server = tool_server(gateway, Behaviour::Respond(reply));
    configure(
        gateway,
        &tool_destination(1_000),
        TOOL_HOST,
        GLOBAL,
        Some(&server),
    );
    opened(&gateway.call(&open(23, "tool:search", GLOBAL, 5_000), b""));
    let frame = gateway.call(&tool_get(23, 5_000), b"");
    assert_eq!(response_of(&frame).status, 301);
    assert_eq!(frame.body, b"gone");
    server.wait_until_idle();
    assert_eq!((server.connections(), requests(&server)), (1, 1));
}

/// A tool body over `max_response_bytes` is cut there, without a failure.
fn tool_oversized_body_is_cut(gateway: &mut Gateway) {
    let server = tool_server(
        gateway,
        Behaviour::Respond(response("200 OK", &[], &[b'x'; 100])),
    );
    configure(
        gateway,
        &tool_destination(11),
        TOOL_HOST,
        GLOBAL,
        Some(&server),
    );
    let frame = gateway.call(&tool_get(24, 5_000), b"");
    assert_eq!(response_of(&frame).status, 200);
    assert_eq!(frame.body, [b'x'; 11]);
}

/// A server that never answers the handshake: `deadline` at stage `handshake`.
fn tool_slow_handshake(gateway: &mut Gateway) {
    let server = tool_server(gateway, Behaviour::Stall(Duration::from_secs(3)));
    configure(
        gateway,
        &tool_destination(1_000),
        TOOL_HOST,
        GLOBAL,
        Some(&server),
    );
    let frame = gateway.call(&open(25, "tool:search", GLOBAL, 300), b"");
    assert_failure(&frame, 25, FailureCode::Deadline, Stage::Handshake);
}

/// A server slower than the exchange's deadline on a held connection: `deadline` at `read`.
fn tool_slow_server(gateway: &mut Gateway) {
    let reply = response("200 OK", &[], b"late");
    let server = tool_server(
        gateway,
        Behaviour::RespondAfter(Duration::from_secs(3), reply),
    );
    configure(
        gateway,
        &tool_destination(1_000),
        TOOL_HOST,
        GLOBAL,
        Some(&server),
    );
    opened(&gateway.call(&open(26, "tool:search", GLOBAL, 5_000), b""));
    let frame = gateway.call(&tool_get(26, 300), b"");
    assert_failure(&frame, 26, FailureCode::Deadline, Stage::Read);
}

/// A certificate the trust store does not know: `certificate_invalid`, before any request.
fn tool_untrusted_certificate(gateway: &mut Gateway) {
    let config = tls::web("worker.pem", "worker.key");
    let server = tls_server(
        gateway,
        config,
        Behaviour::Respond(response("200 OK", &[], b"")),
    );
    configure(
        gateway,
        &tool_destination(1_000),
        TOOL_HOST,
        GLOBAL,
        Some(&server),
    );
    let frame = gateway.call(&open(27, "tool:search", GLOBAL, 5_000), b"");
    assert_failure(
        &frame,
        27,
        FailureCode::CertificateInvalid,
        Stage::Handshake,
    );
    server.wait_until_idle();
    assert!(server.received().is_empty());
}

/// A tool name resolving to a private address: `resolve` answers it unjudged, while `open` and
/// the one-shot `exchange` refuse it as not global.
fn tool_non_global_address(gateway: &mut Gateway) {
    configure(
        gateway,
        &tool_destination(1_000),
        TOOL_HOST,
        "10.0.0.5",
        None,
    );
    let resolved = gateway.call(
        &json!({"type": "resolve", "id": 28, "dest": "tool:search"}),
        b"",
    );
    let expected = ChildMessage::Resolved {
        id: 28,
        addresses: vec!["10.0.0.5".to_owned()],
    };
    assert_eq!(resolved.message, expected);
    let frame = gateway.call(&open(29, "tool:search", "10.0.0.5", 5_000), b"");
    assert_failure(&frame, 29, FailureCode::AddressNotGlobal, Stage::Resolve);
    let frame = gateway.call(&tool_get(30, 5_000), b"");
    assert_failure(&frame, 30, FailureCode::AddressNotGlobal, Stage::Resolve);
    let frame = gateway.call(&open(31, "tool:search", "not an address", 5_000), b"");
    assert_failure(&frame, 31, FailureCode::AddressNotGlobal, Stage::Resolve);
}

// ---- worker scenarios -------------------------------------------------------------------------

/// `open` and `exchange` over mutual TLS 1.3 with the pin checked.
fn worker_success(gateway: &mut Gateway) {
    let server = worker_server(
        gateway,
        Behaviour::Respond(response("200 OK", &[], b"done")),
    );
    let pin = worker_pin();
    configure(
        gateway,
        &worker_destination(&pin, 1_000),
        WORKER_HOST,
        WORKER_ADDRESS,
        Some(&server),
    );

    let frame = gateway.call(&open(40, "worker-1", WORKER_ADDRESS, 5_000), b"");
    let header = opened(&frame);
    assert_eq!(header.address, WORKER_ADDRESS);
    assert_eq!(header.peer_cert_sha256.as_deref(), Some(pin.as_str()));
    assert_eq!(frame.body, tls::der("worker.pem"));

    let frame = gateway.call(&worker_post(40, 5_000), b"payload");
    let header = response_of(&frame);
    assert_eq!(
        (header.status, header.address.as_str()),
        (200, WORKER_ADDRESS)
    );
    assert_eq!(frame.body, b"done");

    server.wait_until_idle();
    assert_eq!(server.client_certificates(), [tls::der("client.pem")]);
    let request = server.received();
    assert!(request.starts_with(b"POST /v1/dhca HTTP/1.1\r\nHost: worker.hera.test:8443\r\n"));
    assert!(request.ends_with(b"\r\n\r\npayload"));
}

/// A one-shot worker exchange, with the body cut at `max_response_bytes`.
fn worker_one_shot_cut(gateway: &mut Gateway) {
    let server = worker_server(
        gateway,
        Behaviour::Respond(response("200 OK", &[], b"0123456789")),
    );
    let pin = worker_pin();
    configure(
        gateway,
        &worker_destination(&pin, 4),
        WORKER_HOST,
        WORKER_ADDRESS,
        Some(&server),
    );
    let frame = gateway.call(&worker_post(41, 5_000), b"payload");
    assert_eq!(response_of(&frame).status, 200);
    assert_eq!(frame.body, b"0123");
}

/// A certificate that does not match the pin: `pin_mismatch` at `handshake`, and the server
/// receives no request byte, on `open` and on a one-shot `exchange`.
fn worker_wrong_pin(gateway: &mut Gateway) {
    let server = worker_server(gateway, Behaviour::Respond(response("200 OK", &[], b"no")));
    let wrong = "ab".repeat(32);
    configure(
        gateway,
        &worker_destination(&wrong, 1_000),
        WORKER_HOST,
        WORKER_ADDRESS,
        Some(&server),
    );
    let frame = gateway.call(&open(42, "worker-1", WORKER_ADDRESS, 5_000), b"");
    assert_failure(&frame, 42, FailureCode::PinMismatch, Stage::Handshake);
    assert!(!failure_of(&frame).may_have_arrived);
    let frame = gateway.call(&worker_post(43, 5_000), b"payload");
    assert_failure(&frame, 43, FailureCode::PinMismatch, Stage::Handshake);
    server.wait_until_idle();
    assert_eq!(server.connections(), 2);
    assert!(server.received().is_empty());
}

/// A worker that speaks only TLS 1.2: `tls_failed` at `handshake`.
fn worker_tls12_only(gateway: &mut Gateway) {
    let config = tls::worker(&[&TLS12]);
    let server = tls_server(
        gateway,
        config,
        Behaviour::Respond(response("200 OK", &[], b"")),
    );
    configure(
        gateway,
        &worker_destination(&worker_pin(), 1_000),
        WORKER_HOST,
        WORKER_ADDRESS,
        Some(&server),
    );
    let frame = gateway.call(&open(44, "worker-1", WORKER_ADDRESS, 5_000), b"");
    assert_failure(&frame, 44, FailureCode::TlsFailed, Stage::Handshake);
}

/// A worker name resolving to loopback is refused without `test_allow_loopback`, and reached
/// with it: the seam lets loopback pass and nothing else.
fn worker_loopback(gateway: &mut Gateway) {
    let server = worker_server(
        gateway,
        Behaviour::Respond(response("200 OK", &[], b"local")),
    );
    let destination = worker_destination(&worker_pin(), 1_000);
    configure(
        gateway,
        &destination,
        WORKER_HOST,
        "127.0.0.1",
        Some(&server),
    );
    let frame = gateway.call(&open(45, "worker-1", "127.0.0.1", 5_000), b"");
    assert_failure(&frame, 45, FailureCode::AddressNotGlobal, Stage::Resolve);
    let frame = gateway.call(&worker_post(46, 5_000), b"payload");
    assert_failure(&frame, 46, FailureCode::AddressNotGlobal, Stage::Resolve);
    assert_eq!(server.connections(), 0);

    gateway.configure(json!({
        "destinations": [destination],
        "test_resolve": [[WORKER_HOST, "127.0.0.1"]],
        "test_connect": [["127.0.0.1", server.address().to_string()]],
        "test_allow_loopback": true,
    }));
    let frame = gateway.call(&worker_post(47, 5_000), b"payload");
    assert_eq!(frame.body, b"local");
    let frame = gateway.call(&open(48, "worker-1", "0.0.0.0", 5_000), b"");
    assert_failure(&frame, 48, FailureCode::AddressNotGlobal, Stage::Resolve);
}

// ---- the held connection ----------------------------------------------------------------------

/// `close` answers `closed`, also when nothing is held; the server saw a connection and no
/// request byte.
fn held_close(gateway: &mut Gateway) {
    let server = tool_server(gateway, Behaviour::Respond(response("200 OK", &[], b"")));
    configure(
        gateway,
        &tool_destination(1_000),
        TOOL_HOST,
        GLOBAL,
        Some(&server),
    );
    opened(&gateway.call(&open(50, "tool:search", GLOBAL, 5_000), b""));
    for _ in 0..2 {
        let frame = gateway.call(&json!({"type": "close", "id": 50}), b"");
        assert_eq!(frame.message, ChildMessage::Closed { id: 50 });
    }
    server.wait_until_idle();
    assert_eq!(server.connections(), 1);
    assert!(server.received().is_empty());
    // Nothing is held any more: the exchange with the same id is one-shot.
    response_of(&gateway.call(&tool_get(50, 5_000), b""));
    assert_eq!(server.connections(), 2);
}

/// An `exchange` with another `id` drops the held connection and goes one-shot.
fn held_other_id(gateway: &mut Gateway) {
    let server = tool_server(gateway, Behaviour::Respond(response("200 OK", &[], b"ok")));
    configure(
        gateway,
        &tool_destination(1_000),
        TOOL_HOST,
        GLOBAL,
        Some(&server),
    );
    opened(&gateway.call(&open(51, "tool:search", GLOBAL, 5_000), b""));
    response_of(&gateway.call(&tool_get(52, 5_000), b""));
    server.wait_until_idle();
    assert_eq!((server.connections(), requests(&server)), (2, 1));
}

/// `configure` drops the held connection; `resolve` leaves it.
fn held_configure_and_resolve(gateway: &mut Gateway) {
    let server = tool_server(gateway, Behaviour::Respond(response("200 OK", &[], b"ok")));
    configure(
        gateway,
        &tool_destination(1_000),
        TOOL_HOST,
        GLOBAL,
        Some(&server),
    );
    opened(&gateway.call(&open(53, "tool:search", GLOBAL, 5_000), b""));
    configure(
        gateway,
        &tool_destination(1_000),
        TOOL_HOST,
        GLOBAL,
        Some(&server),
    );
    response_of(&gateway.call(&tool_get(53, 5_000), b""));
    server.wait_until_idle();
    assert_eq!((server.connections(), requests(&server)), (2, 1));

    opened(&gateway.call(&open(54, "tool:search", GLOBAL, 5_000), b""));
    let resolve = json!({"type": "resolve", "id": 55, "dest": "tool:search"});
    assert!(matches!(
        gateway.call(&resolve, b"").message,
        ChildMessage::Resolved { .. }
    ));
    response_of(&gateway.call(&tool_get(54, 5_000), b""));
    server.wait_until_idle();
    assert_eq!((server.connections(), requests(&server)), (3, 2));
}

/// Every scenario of this module.
const SCENARIOS: [fn(&mut Gateway); 16] = [
    tool_success,
    tool_one_shot,
    tool_redirect,
    tool_oversized_body_is_cut,
    tool_slow_handshake,
    tool_slow_server,
    tool_untrusted_certificate,
    tool_non_global_address,
    worker_success,
    worker_one_shot_cut,
    worker_wrong_pin,
    worker_tls12_only,
    worker_loopback,
    held_close,
    held_other_id,
    held_configure_and_resolve,
];

fn run_alone(scenario: fn(&mut Gateway)) {
    let mut gateway = Gateway::started();
    scenario(&mut gateway);
    gateway.finish().assert_clean_exit();
}

#[test]
fn the_test_addresses_are_what_the_scenarios_need() {
    assert!(hera_netcheck::is_global_address(GLOBAL));
    assert!(!hera_netcheck::is_local_address(WORKER_ADDRESS));
    assert!(!hera_netcheck::is_global_address("10.0.0.5"));
}

#[test]
fn a_tool_exchange_over_tls_on_a_held_connection() {
    run_alone(tool_success);
}

#[test]
fn a_one_shot_tool_exchange() {
    run_alone(tool_one_shot);
}

#[test]
fn a_tool_3xx_is_returned_and_not_followed() {
    run_alone(tool_redirect);
}

#[test]
fn a_tool_body_is_cut_at_the_cap() {
    run_alone(tool_oversized_body_is_cut);
}

#[test]
fn a_slow_handshake_hits_the_deadline_at_handshake() {
    run_alone(tool_slow_handshake);
}

#[test]
fn a_slow_tool_server_hits_the_deadline_at_read() {
    run_alone(tool_slow_server);
}

#[test]
fn an_untrusted_certificate_is_invalid() {
    run_alone(tool_untrusted_certificate);
}

#[test]
fn a_non_global_tool_address_is_refused() {
    run_alone(tool_non_global_address);
}

#[test]
fn a_worker_exchange_over_mutual_tls() {
    run_alone(worker_success);
}

#[test]
fn a_one_shot_worker_body_is_cut_at_the_cap() {
    run_alone(worker_one_shot_cut);
}

#[test]
fn a_wrong_pin_sends_no_request_byte() {
    run_alone(worker_wrong_pin);
}

#[test]
fn a_tls_1_2_worker_fails_the_handshake() {
    run_alone(worker_tls12_only);
}

#[test]
fn a_loopback_worker_needs_the_seam() {
    run_alone(worker_loopback);
}

#[test]
fn close_drops_the_held_connection() {
    run_alone(held_close);
}

#[test]
fn an_exchange_with_another_id_drops_the_held_connection() {
    run_alone(held_other_id);
}

#[test]
fn configure_drops_the_held_connection_and_resolve_keeps_it() {
    run_alone(held_configure_and_resolve);
}

/// DR-RUST-2 section 6 item 6: one child runs every scenario that leaves it running, with the
/// same secret on every destination. The servers receive the secret; the child's stdout and
/// stderr never carry it (checked by `finish`). Each fatal path is checked the same way in its
/// own test in `protocol`, since a fatal ends the child.
#[test]
fn no_secret_leaks_in_any_scenario() {
    let mut gateway = Gateway::started();
    for scenario in protocol::SCENARIOS.iter().chain(SCENARIOS.iter()) {
        scenario(&mut gateway);
    }
    let finished = gateway.finish();
    finished.assert_clean_exit();
    assert!(finished.servers_saw_secret());
    let stderr = finished.stderr();
    assert!(
        stderr.contains("exchange 5 to local-llm failed: deadline at read"),
        "{stderr}"
    );
    assert!(find(stderr.as_bytes(), b"hera-invented").is_none());
}
