//! Tests that need no test seam: the message order, the fatal paths and exit codes, and model
//! exchanges over cleartext `http` to loopback, which is reachable without any override.

use std::net::TcpListener;
use std::time::Duration;

use hera_ipc::{ChildFrame, ChildMessage, ExchangeFailure, FailureCode, FatalCode, Stage};
use serde_json::{Value, json};

use crate::servers::{Behaviour, Server, find, response};
use crate::support::{Gateway, SECRET};

/// A model destination on a loopback `http` port, with the test secret.
pub(crate) fn local_model(name: &str, port: u16, max_response_bytes: u32) -> Value {
    json!({
        "name": name,
        "kind": "model",
        "scheme": "http",
        "host": "127.0.0.1",
        "port": port,
        "path_prefix": "/v1/",
        "secret_headers": [["Authorization", SECRET]],
        "local": true,
        "timeout_ms": 5_000,
        "max_response_bytes": max_response_bytes,
    })
}

/// An `exchange` header.
pub(crate) fn exchange(id: u64, dest: &str, method: &str, target: &str, deadline_ms: u32) -> Value {
    json!({
        "type": "exchange",
        "id": id,
        "dest": dest,
        "method": method,
        "target": target,
        "headers": [["Content-Type", "application/json"]],
        "deadline_ms": deadline_ms,
    })
}

/// The `failure` a frame carries; fails the test for any other message.
pub(crate) fn failure_of(frame: &ChildFrame) -> &ExchangeFailure {
    match &frame.message {
        ChildMessage::Failure(failure) => failure,
        other => panic!("expected a failure, got {other:?}"),
    }
}

/// Asserts a `failure` with this id, code and stage, and `may_have_arrived` by the IPC rule.
pub(crate) fn assert_failure(frame: &ChildFrame, id: u64, code: FailureCode, stage: Stage) {
    let failure = failure_of(frame);
    assert_eq!(
        (failure.id, failure.code, failure.stage),
        (id, code, stage),
        "{failure:?}"
    );
    assert_eq!(
        failure.may_have_arrived,
        hera_ipc::may_have_arrived(code, stage)
    );
    assert!(frame.body.is_empty());
}

/// Starts a plain server, tracked for the leak check.
fn plain_server(gateway: &mut Gateway, behaviour: Behaviour) -> Server {
    let server = Server::plain(behaviour);
    gateway.track(server.log());
    server
}

// ---- scenarios, also run together by the no-leak test -----------------------------------------

/// A model one-shot exchange over `http` to loopback.
pub(crate) fn model_success(gateway: &mut Gateway) {
    let reply = response(
        "200 OK",
        &[("Content-Type", "application/json")],
        b"{\"ok\":true}",
    );
    let server = plain_server(gateway, Behaviour::Respond(reply));
    let port = server.address().port();
    gateway.configure(json!({"destinations": [local_model("local-llm", port, 1_000)]}));

    let frame = gateway.call(
        &exchange(1, "local-llm", "POST", "/v1/chat", 5_000),
        b"{\"q\":1}",
    );
    let ChildMessage::Response(header) = &frame.message else {
        panic!("{frame:?}");
    };
    assert_eq!((header.id, header.status), (1, 200));
    assert_eq!(header.address, "127.0.0.1");
    assert_eq!(header.peer_cert_sha256, None);
    assert!(
        header
            .headers
            .contains(&("Content-Type".into(), "application/json".into()))
    );
    assert_eq!(frame.body, b"{\"ok\":true}");

    server.wait_until_idle();
    let request = String::from_utf8(server.received()).unwrap();
    let expected = format!(
        "POST /v1/chat HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nAccept-Encoding: identity\r\n\
         Content-Type: application/json\r\nAuthorization: {SECRET}\r\nContent-Length: 7\r\n\
         Connection: close\r\n\r\n{{\"q\":1}}"
    );
    assert_eq!(request, expected);
}

/// A 3xx is a response with its body; `Location` is not followed.
pub(crate) fn model_redirect_is_returned(gateway: &mut Gateway) {
    let reply = response(
        "302 Found",
        &[("Location", "http://127.0.0.1:1/elsewhere")],
        b"moved",
    );
    let server = plain_server(gateway, Behaviour::Respond(reply));
    let port = server.address().port();
    gateway.configure(json!({"destinations": [local_model("local-llm", port, 1_000)]}));

    let frame = gateway.call(&exchange(2, "local-llm", "POST", "/v1/chat", 5_000), b"{}");
    let ChildMessage::Response(header) = &frame.message else {
        panic!("{frame:?}");
    };
    assert_eq!(header.status, 302);
    assert!(
        header
            .headers
            .contains(&("Location".into(), "http://127.0.0.1:1/elsewhere".into()))
    );
    assert_eq!(frame.body, b"moved");
    assert_eq!(server.connections(), 1);
}

/// A model body over `max_response_bytes` is `response_too_large`.
pub(crate) fn model_oversized_body(gateway: &mut Gateway) {
    let server = plain_server(
        gateway,
        Behaviour::Respond(response("200 OK", &[], &[b'x'; 100])),
    );
    let port = server.address().port();
    gateway.configure(json!({"destinations": [local_model("local-llm", port, 99)]}));
    let frame = gateway.call(&exchange(3, "local-llm", "POST", "/v1/chat", 5_000), b"{}");
    assert_failure(&frame, 3, FailureCode::ResponseTooLarge, Stage::Read);
}

/// A body that ends before its `Content-Length` is `incomplete_body`.
pub(crate) fn model_truncated_body(gateway: &mut Gateway) {
    let mut reply = response("200 OK", &[], &[b'x'; 100]);
    reply.truncate(reply.len() - 90);
    let server = plain_server(gateway, Behaviour::Respond(reply));
    let port = server.address().port();
    gateway.configure(json!({"destinations": [local_model("local-llm", port, 1_000)]}));
    let frame = gateway.call(&exchange(4, "local-llm", "POST", "/v1/chat", 5_000), b"{}");
    assert_failure(&frame, 4, FailureCode::IncompleteBody, Stage::Read);
}

/// A server slower than the deadline: `deadline` at stage `read`, which may have arrived.
pub(crate) fn model_slow_server(gateway: &mut Gateway) {
    let reply = response("200 OK", &[], b"late");
    let server = plain_server(
        gateway,
        Behaviour::RespondAfter(Duration::from_secs(3), reply),
    );
    let port = server.address().port();
    gateway.configure(json!({"destinations": [local_model("local-llm", port, 1_000)]}));
    let frame = gateway.call(&exchange(5, "local-llm", "POST", "/v1/chat", 300), b"{}");
    assert_failure(&frame, 5, FailureCode::Deadline, Stage::Read);
    assert!(failure_of(&frame).may_have_arrived);
}

/// Nothing listens on the port: `connect_refused`, which did not arrive.
pub(crate) fn model_connect_refused(gateway: &mut Gateway) {
    let port = TcpListener::bind("127.0.0.1:0")
        .unwrap()
        .local_addr()
        .unwrap()
        .port();
    gateway.configure(json!({"destinations": [local_model("local-llm", port, 1_000)]}));
    let frame = gateway.call(&exchange(6, "local-llm", "POST", "/v1/chat", 5_000), b"{}");
    assert_failure(&frame, 6, FailureCode::ConnectRefused, Stage::Connect);
    assert!(!failure_of(&frame).may_have_arrived);
}

/// Refusals of the check stage: cleartext to a host that is not loopback, an unknown
/// destination, a target outside the prefix, and `resolve` or `open` on a model.
pub(crate) fn check_stage_refusals(gateway: &mut Gateway) {
    let mut remote = local_model("remote-llm", 80, 1_000);
    remote["host"] = json!("api.hera.test");
    remote["local"] = json!(false);
    let local = local_model("local-llm", 9, 1_000);
    gateway.configure(json!({"destinations": [remote, local]}));

    let frame = gateway.call(&exchange(7, "remote-llm", "POST", "/v1/chat", 5_000), b"{}");
    assert_failure(&frame, 7, FailureCode::CleartextRefused, Stage::Check);
    let frame = gateway.call(&exchange(8, "nowhere", "POST", "/v1/chat", 5_000), b"{}");
    assert_failure(&frame, 8, FailureCode::UnknownDestination, Stage::Check);
    let frame = gateway.call(&exchange(9, "local-llm", "POST", "/v2/chat", 5_000), b"{}");
    assert_failure(&frame, 9, FailureCode::TargetOutsidePrefix, Stage::Check);

    let resolve = json!({"type": "resolve", "id": 10, "dest": "local-llm"});
    assert_failure(
        &gateway.call(&resolve, b""),
        10,
        FailureCode::InvalidRequest,
        Stage::Check,
    );
    let open = json!({"type": "open", "id": 11, "dest": "local-llm", "address": "127.0.0.1",
                      "deadline_ms": 1_000});
    assert_failure(
        &gateway.call(&open, b""),
        11,
        FailureCode::InvalidRequest,
        Stage::Check,
    );
}

/// Every scenario of this module that leaves the child running, for the no-leak test.
#[cfg(feature = "test-seams")]
pub(crate) const SCENARIOS: [fn(&mut Gateway); 7] = [
    model_success,
    model_redirect_is_returned,
    model_oversized_body,
    model_truncated_body,
    model_slow_server,
    model_connect_refused,
    check_stage_refusals,
];

/// Runs one scenario in its own child, which must then exit cleanly at the end of stdin.
fn run_alone(scenario: fn(&mut Gateway)) {
    let mut gateway = Gateway::started();
    scenario(&mut gateway);
    gateway.finish().assert_clean_exit();
}

#[test]
fn a_model_exchange_over_loopback_http() {
    run_alone(model_success);
}

#[test]
fn a_3xx_is_returned_and_not_followed() {
    run_alone(model_redirect_is_returned);
}

#[test]
fn a_model_body_over_the_cap_is_too_large() {
    run_alone(model_oversized_body);
}

#[test]
fn a_truncated_body_is_incomplete() {
    run_alone(model_truncated_body);
}

#[test]
fn a_slow_server_hits_the_deadline_at_read() {
    run_alone(model_slow_server);
}

#[test]
fn a_refused_connection_did_not_arrive() {
    run_alone(model_connect_refused);
}

#[test]
fn the_check_stage_refuses_before_any_network_step() {
    run_alone(check_stage_refusals);
}

// ---- message order, exit codes and fatal paths ------------------------------------------------

#[test]
fn hello_ok_carries_the_version_and_features() {
    let mut gateway = Gateway::start();
    let frame = gateway.call(&json!({"type": "hello", "proto": 1}), b"");
    let ChildMessage::HelloOk {
        proto,
        version,
        features,
    } = frame.message
    else {
        panic!("{frame:?}");
    };
    assert_eq!((proto, version.as_str()), (1, env!("CARGO_PKG_VERSION")));
    let expected: Vec<String> = if cfg!(feature = "test-seams") {
        vec!["test-seams".into()]
    } else {
        vec![]
    };
    assert_eq!(features, expected);
    gateway.finish().assert_clean_exit();
}

#[test]
fn the_end_of_stdin_exits_with_status_0() {
    Gateway::start().finish().assert_clean_exit();
    Gateway::started().finish().assert_clean_exit();
}

#[test]
fn shutdown_exits_with_status_0() {
    let mut gateway = Gateway::started();
    gateway.send(&json!({"type": "shutdown"}), b"");
    gateway.finish().assert_clean_exit();
}

/// Sends `bytes` after an optional `hello` and a `configure` holding the secret, and expects
/// exactly one `fatal` with `code`, then exit status 2.
fn assert_fatal(after_hello: bool, bytes: &[u8], code: FatalCode) {
    let mut gateway = if after_hello {
        let mut gateway = Gateway::started();
        gateway.configure(json!({"destinations": [local_model("local-llm", 9, 10)]}));
        gateway
    } else {
        Gateway::start()
    };
    gateway.send_bytes(bytes);
    let finished = gateway.finish();
    assert_eq!(finished.status, Some(2), "stderr: {}", finished.stderr());
    let messages: Vec<&ChildMessage> = finished.frames.iter().map(|frame| &frame.message).collect();
    assert_eq!(messages, [&ChildMessage::Fatal { code }]);
    assert!(
        finished
            .stderr()
            .contains(&format!("fatal {}", code.as_str()))
    );
}

fn frame(header: &str, body: &[u8]) -> Vec<u8> {
    let mut bytes = Vec::new();
    hera_ipc::write_frame(&mut bytes, header.as_bytes(), body).unwrap();
    bytes
}

#[test]
fn an_oversized_frame_is_fatal() {
    let header_too_long = 65_537u32.to_be_bytes();
    assert_fatal(true, &header_too_long, FatalCode::FrameLength);
}

#[test]
fn bad_json_is_fatal() {
    let bytes = frame(&format!("{{\"type\":\"exchange\",\"x\":\"{SECRET}\""), b"");
    assert_fatal(true, &bytes, FatalCode::InvalidJson);
}

#[test]
fn an_unknown_type_is_fatal() {
    assert_fatal(
        true,
        &frame(r#"{"type":"reboot"}"#, b""),
        FatalCode::UnknownType,
    );
}

#[test]
fn an_unknown_field_is_fatal() {
    let header = format!(r#"{{"type":"close","id":1,"token":"{SECRET}"}}"#);
    assert_fatal(true, &frame(&header, b""), FatalCode::InvalidMessage);
}

#[test]
fn an_exchange_before_hello_is_fatal() {
    let header = exchange(1, "local-llm", "POST", "/v1/chat", 1_000).to_string();
    assert_fatal(false, &frame(&header, b"{}"), FatalCode::UnexpectedMessage);
}

#[test]
fn a_second_hello_and_another_version_are_fatal() {
    let hello = frame(r#"{"type":"hello","proto":1}"#, b"");
    assert_fatal(true, &hello, FatalCode::UnexpectedMessage);
    let hello_2 = frame(r#"{"type":"hello","proto":2}"#, b"");
    assert_fatal(false, &hello_2, FatalCode::UnsupportedProto);
}

#[test]
fn a_frame_cut_short_is_fatal() {
    let mut bytes = frame(r#"{"type":"close","id":1}"#, b"");
    bytes.truncate(bytes.len() - 2);
    assert_fatal(true, &bytes, FatalCode::TruncatedFrame);
}

/// A release build refuses each test field like any unknown field.
#[cfg(not(feature = "test-seams"))]
#[test]
fn a_release_build_refuses_the_test_fields() {
    let fields = [
        json!({"test_resolve": []}),
        json!({"test_allow_loopback": false}),
        json!({"test_connect": []}),
        json!({"test_resolve": [["tool.hera.test", "203.0.113.10"]]}),
        json!({"test_allow_loopback": true}),
        json!({"test_connect": [["203.0.113.10", "127.0.0.1:1"]]}),
    ];
    for field in fields {
        let mut header = json!({"type": "configure", "destinations": []});
        let (name, value) = field.as_object().unwrap().iter().next().unwrap();
        header[name] = value.clone();
        assert_fatal(
            true,
            &frame(&header.to_string(), b""),
            FatalCode::InvalidMessage,
        );
    }
}

/// The request reached the server with the secret, which the leak check then looks for.
#[test]
fn the_server_receives_the_secret() {
    let mut gateway = Gateway::started();
    model_success(&mut gateway);
    let finished = gateway.finish();
    finished.assert_clean_exit();
    assert!(finished.servers_saw_secret());
    assert!(find(finished.stderr().as_bytes(), b"Authorization").is_none());
}
