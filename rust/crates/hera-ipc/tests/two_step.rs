//! Tests of amendment A1 (DR-RUST-2 section 12) through the public API: the two-step messages
//! `resolve`, `open` and `close` and their answers, the finer failure codes, the
//! `may_have_arrived` rule, and the `test_connect` seam.

use hera_ipc::{
    ChildFrame, ChildMessage, FailureCode, IpcError, Open, Opened, ParentFrame, ParentMessage,
    RawFrame, Resolve, Stage, may_have_arrived, read_child_frame, read_parent_frame,
    write_child_frame, write_frame,
};
use proptest::prelude::*;
use serde_json::{Value, json};

fn frame(header: &Value, body: &[u8]) -> RawFrame {
    RawFrame {
        header: header.to_string().into_bytes(),
        body: body.to_vec(),
    }
}

fn decode(header: &Value) -> Result<ParentFrame, IpcError> {
    ParentFrame::decode(frame(header, b""))
}

fn decode_text(header: &str) -> Result<ParentFrame, IpcError> {
    ParentFrame::decode(RawFrame {
        header: header.as_bytes().to_vec(),
        body: Vec::new(),
    })
}

fn resolve_header() -> Value {
    json!({"type": "resolve", "id": 3, "dest": "tool:weather"})
}

fn open_header() -> Value {
    json!({
        "type": "open",
        "id": 4,
        "dest": "tool:weather",
        "address": "203.0.113.10",
        "deadline_ms": 10_000,
    })
}

fn close_header() -> Value {
    json!({"type": "close", "id": 4})
}

// The two helpers below change a header built by `json!({...})` above, which is always an
// object. Clippy allows `unwrap` and indexing only inside `#[test]` functions, so they use
// `if let` instead.

/// `header` with `field` set to `value`.
fn with(mut header: Value, field: &str, value: Value) -> Value {
    if let Some(object) = header.as_object_mut() {
        object.insert(field.to_owned(), value);
    }
    header
}

/// `header` without `field`.
fn without(mut header: Value, field: &str) -> Value {
    if let Some(object) = header.as_object_mut() {
        object.remove(field);
    }
    header
}

fn assert_invalid_message(result: &Result<ParentFrame, IpcError>, case: &dyn std::fmt::Display) {
    assert!(
        matches!(result, Err(IpcError::InvalidMessage { .. })),
        "{case}: {result:?}"
    );
}

fn resolved() -> ChildMessage {
    ChildMessage::Resolved {
        id: 3,
        addresses: vec!["203.0.113.10".to_owned(), "2001:db8::10".to_owned()],
    }
}

fn opened(peer_cert_sha256: Option<String>) -> ChildMessage {
    ChildMessage::Opened(Opened {
        id: 4,
        address: "203.0.113.10".to_owned(),
        peer_cert_sha256,
    })
}

// ---- parent messages: accepted --------------------------------------------------------------

#[test]
fn decodes_resolve() {
    let ParentMessage::Resolve(resolve) = decode(&resolve_header()).unwrap().message else {
        panic!("not a resolve");
    };
    assert_eq!(
        resolve,
        Resolve {
            id: 3,
            dest: "tool:weather".to_owned()
        }
    );
}

#[test]
fn decodes_open() {
    let ParentMessage::Open(open) = decode(&open_header()).unwrap().message else {
        panic!("not an open");
    };
    assert_eq!(
        open,
        Open {
            id: 4,
            dest: "tool:weather".to_owned(),
            address: "203.0.113.10".to_owned(),
            deadline_ms: 10_000,
        }
    );
}

#[test]
fn open_keeps_any_address_text_for_the_child_to_judge() {
    // Judging the address is the child's job, so even one that does not parse decodes here.
    for address in [
        "",
        "not an address",
        "203.0.113.10:443",
        "fe80::1%eth0",
        "::1",
    ] {
        let header = with(open_header(), "address", json!(address));
        let ParentMessage::Open(open) = decode(&header).unwrap().message else {
            panic!("not an open");
        };
        assert_eq!(open.address, address);
    }
}

#[test]
fn decodes_close() {
    let decoded = decode(&close_header()).unwrap();
    assert!(matches!(decoded.message, ParentMessage::Close { id: 4 }));
    assert!(decoded.body.is_empty());
}

#[test]
fn the_new_parent_messages_report_their_wire_type() {
    for (header, name) in [
        (resolve_header(), "resolve"),
        (open_header(), "open"),
        (close_header(), "close"),
    ] {
        assert_eq!(decode(&header).unwrap().message.type_name(), name);
    }
}

// ---- parent messages: refused ---------------------------------------------------------------

#[test]
fn refuses_unknown_fields() {
    for header in [
        with(resolve_header(), "port", json!(443)),
        with(open_header(), "verify_pin", json!(false)),
        with(open_header(), "port", json!(8443)),
        with(close_header(), "dest", json!("tool:weather")),
    ] {
        assert_invalid_message(&decode(&header), &header);
    }
}

#[test]
fn refuses_missing_fields() {
    let mut cases = Vec::new();
    for field in ["id", "dest"] {
        cases.push(without(resolve_header(), field));
    }
    for field in ["id", "dest", "address", "deadline_ms"] {
        cases.push(without(open_header(), field));
    }
    cases.push(without(close_header(), "id"));
    for header in cases {
        assert_invalid_message(&decode(&header), &header);
    }
}

#[test]
fn refuses_mistyped_fields() {
    for header in [
        with(resolve_header(), "id", json!("3")),
        with(resolve_header(), "id", json!(-1)),
        with(resolve_header(), "dest", json!(null)),
        with(open_header(), "id", json!(4.5)),
        with(open_header(), "dest", json!(["tool:weather"])),
        with(open_header(), "address", json!(["203.0.113.10"])),
        with(open_header(), "address", json!(3_405_803_786_u32)),
        with(open_header(), "deadline_ms", json!(-1)),
        with(open_header(), "deadline_ms", json!(4_294_967_296_u64)),
        with(close_header(), "id", json!(true)),
    ] {
        assert_invalid_message(&decode(&header), &header);
    }
    let too_large = r#"{"type":"close","id":18446744073709551616}"#;
    assert_invalid_message(&decode_text(too_large), &too_large);
}

#[test]
fn refuses_duplicated_fields() {
    for text in [
        r#"{"type":"resolve","id":1,"id":2,"dest":"a"}"#,
        r#"{"type":"resolve","id":1,"dest":"a","dest":"b"}"#,
        r#"{"type":"open","id":1,"dest":"a","address":"x","address":"y","deadline_ms":1}"#,
        r#"{"type":"open","id":1,"dest":"a","address":"x","deadline_ms":1,"deadline_ms":2}"#,
        r#"{"type":"close","id":1,"id":1}"#,
    ] {
        assert_invalid_message(&decode_text(text), &text);
    }
}

#[test]
fn refuses_a_body_on_resolve_open_and_close() {
    for header in [resolve_header(), open_header(), close_header()] {
        let result = ParentFrame::decode(frame(&header, b"GET / HTTP/1.1\r\n\r\n"));
        let Err(IpcError::UnexpectedBody { message_type }) = result else {
            panic!("{header}: {result:?}");
        };
        assert_eq!(header["type"], message_type);
    }
}

#[test]
fn each_side_refuses_the_other_sides_new_types() {
    for header in [
        json!({"type": "resolved", "id": 3, "addresses": ["203.0.113.10"]}),
        json!({"type": "opened", "id": 4, "address": "203.0.113.10", "peer_cert_sha256": null}),
        json!({"type": "closed", "id": 4}),
    ] {
        assert!(
            matches!(decode(&header), Err(IpcError::UnknownType)),
            "{header}"
        );
    }
    for header in [resolve_header(), open_header(), close_header()] {
        let result = ChildFrame::decode(frame(&header, b""));
        assert!(matches!(result, Err(IpcError::UnknownType)), "{header}");
    }
}

// ---- child messages ---------------------------------------------------------------------------

#[test]
fn the_new_child_messages_have_the_documented_wire_form() {
    assert_eq!(
        serde_json::to_value(resolved()).unwrap(),
        json!({"type": "resolved", "id": 3, "addresses": ["203.0.113.10", "2001:db8::10"]})
    );
    assert_eq!(
        serde_json::to_value(opened(Some("ab".repeat(32)))).unwrap(),
        json!({
            "type": "opened",
            "id": 4,
            "address": "203.0.113.10",
            "peer_cert_sha256": "ab".repeat(32),
        })
    );
    assert_eq!(
        serde_json::to_value(opened(None)).unwrap(),
        json!({"type": "opened", "id": 4, "address": "203.0.113.10", "peer_cert_sha256": null})
    );
    assert_eq!(
        serde_json::to_value(ChildMessage::Closed { id: 4 }).unwrap(),
        json!({"type": "closed", "id": 4})
    );
}

#[test]
fn opened_round_trips_with_the_certificate_as_its_body() {
    // The first bytes of a DER certificate: SEQUENCE, long length form.
    let der = [0x30, 0x82, 0x03, 0x1a, 0x30, 0x82, 0x02, 0x02];
    let message = opened(Some("cd".repeat(32)));
    let mut pipe = Vec::new();
    write_child_frame(&mut pipe, &message, &der).unwrap();
    let decoded = read_child_frame(&mut &pipe[..]).unwrap().unwrap();
    assert_eq!(
        decoded,
        ChildFrame {
            message,
            body: der.to_vec()
        }
    );
}

#[test]
fn write_child_frame_refuses_a_body_on_resolved_and_closed() {
    for message in [resolved(), ChildMessage::Closed { id: 4 }] {
        let mut out = Vec::new();
        let result = write_child_frame(&mut out, &message, b"x");
        let Err(IpcError::UnexpectedBody { message_type }) = result else {
            panic!("{message:?}: {result:?}");
        };
        assert_eq!(message_type, message.type_name());
        assert!(out.is_empty());
    }
}

#[test]
fn the_child_decoder_is_strict_about_the_new_messages() {
    let resolved = serde_json::to_value(resolved()).unwrap();
    let opened = serde_json::to_value(opened(None)).unwrap();
    let closed = json!({"type": "closed", "id": 4});
    let cases = [
        (frame(&resolved, b"x"), "body on resolved"),
        (frame(&closed, b"x"), "body on closed"),
        (
            frame(
                &with(resolved.clone(), "addresses", json!("203.0.113.10")),
                b"",
            ),
            "addresses not a list",
        ),
        (
            frame(&without(opened.clone(), "address"), b""),
            "missing address",
        ),
        (
            frame(&with(opened, "pin_ok", json!(true)), b""),
            "unknown field on opened",
        ),
        (
            frame(&with(closed, "held", json!(false)), b""),
            "unknown field on closed",
        ),
    ];
    for (raw, why) in cases {
        assert!(ChildFrame::decode(raw).is_err(), "{why}");
    }
}

// ---- failure codes ------------------------------------------------------------------------------

#[test]
fn the_ten_new_failure_codes_follow_the_original_fifteen() {
    let new_codes = [
        (FailureCode::ConnectRefused, "connect_refused"),
        (FailureCode::ConnectionReset, "connection_reset"),
        (FailureCode::ConnectionClosed, "connection_closed"),
        (FailureCode::BrokenPipe, "broken_pipe"),
        (FailureCode::CertificateInvalid, "certificate_invalid"),
        (FailureCode::IncompleteBody, "incomplete_body"),
        (FailureCode::TooManyHeaders, "too_many_headers"),
        (FailureCode::LineTooLong, "line_too_long"),
        (FailureCode::UnknownProtocol, "unknown_protocol"),
        (FailureCode::InvalidChunkSize, "invalid_chunk_size"),
    ];
    assert_eq!(FailureCode::ALL.len(), 25);
    assert_eq!(FailureCode::ALL[15..], new_codes.map(|(code, _)| code));
    for (code, name) in new_codes {
        assert_eq!(code.as_str(), name);
        assert_eq!(serde_json::to_value(code).unwrap(), json!(name));
    }
}

#[test]
fn may_have_arrived_matches_python_on_the_model_path() {
    // One case per branch of `_may_have_arrived` in gateway.py, as the child reports it.
    let cases = [
        (FailureCode::UnknownDestination, Stage::Check, false),
        (FailureCode::ResolveFailed, Stage::Resolve, false),
        (FailureCode::ConnectRefused, Stage::Connect, false),
        (FailureCode::ConnectFailed, Stage::Connect, true),
        (FailureCode::Deadline, Stage::Connect, true),
        (FailureCode::CertificateInvalid, Stage::Handshake, false),
        (FailureCode::ConnectionClosed, Stage::Handshake, false),
        (FailureCode::ConnectionReset, Stage::Write, true),
        (FailureCode::TlsFailed, Stage::Write, false),
        (FailureCode::TlsFailed, Stage::Read, true),
        (FailureCode::ConnectionClosed, Stage::Read, true),
        (FailureCode::IncompleteBody, Stage::Read, true),
    ];
    for (code, stage, expected) in cases {
        assert_eq!(
            may_have_arrived(code, stage),
            expected,
            "{} at {}",
            code.as_str(),
            stage.as_str()
        );
    }
}

// ---- the test_connect seam --------------------------------------------------------------------

fn configure_with_test_connect(pairs: &Value) -> Value {
    json!({"type": "configure", "destinations": [], "test_connect": pairs})
}

#[cfg(not(feature = "test-seams"))]
#[test]
fn a_release_build_refuses_test_connect() {
    for pairs in [json!([["203.0.113.10", "127.0.0.1:45123"]]), json!([])] {
        let header = configure_with_test_connect(&pairs);
        assert_invalid_message(&decode(&header), &header);
    }
}

#[cfg(feature = "test-seams")]
#[test]
fn a_test_build_accepts_test_connect() {
    let header = configure_with_test_connect(&json!([
        ["203.0.113.10", "127.0.0.1:45123"],
        ["2001:db8::10", "[::1]:45124"],
    ]));
    let ParentMessage::Configure(configure) = decode(&header).unwrap().message else {
        panic!("not a configure");
    };
    let expected: [(std::net::IpAddr, std::net::SocketAddr); 2] = [
        (
            "203.0.113.10".parse().unwrap(),
            "127.0.0.1:45123".parse().unwrap(),
        ),
        (
            "2001:db8::10".parse().unwrap(),
            "[::1]:45124".parse().unwrap(),
        ),
    ];
    assert_eq!(configure.test_connect, expected);

    let plain = json!({"type": "configure", "destinations": []});
    let ParentMessage::Configure(configure) = decode(&plain).unwrap().message else {
        panic!("not a configure");
    };
    assert!(configure.test_connect.is_empty());
}

#[cfg(feature = "test-seams")]
#[test]
fn a_test_build_refuses_malformed_test_connect_pairs() {
    for pairs in [
        json!([["203.0.113.10", "127.0.0.1"]]),
        json!([["api.example.com", "127.0.0.1:45123"]]),
        json!([["203.0.113.10:443", "127.0.0.1:45123"]]),
        json!([["203.0.113.10", "127.0.0.1:45123", "extra"]]),
        json!([["203.0.113.10"]]),
        json!({"203.0.113.10": "127.0.0.1:45123"}),
    ] {
        let header = configure_with_test_connect(&pairs);
        assert_invalid_message(&decode(&header), &header);
    }
}

// ---- property tests ---------------------------------------------------------------------------

fn new_child_message() -> impl Strategy<Value = ChildMessage> {
    prop_oneof![
        (
            any::<u64>(),
            proptest::collection::vec(any::<String>(), 0..4)
        )
            .prop_map(|(id, addresses)| ChildMessage::Resolved { id, addresses }),
        (any::<u64>(), any::<String>(), any::<Option<String>>()).prop_map(
            |(id, address, peer_cert_sha256)| {
                ChildMessage::Opened(Opened {
                    id,
                    address,
                    peer_cert_sha256,
                })
            }
        ),
        any::<u64>().prop_map(|id| ChildMessage::Closed { id }),
    ]
}

proptest! {
    #[test]
    fn the_new_child_messages_round_trip(
        message in new_child_message(),
        body in proptest::collection::vec(any::<u8>(), 0..256),
    ) {
        let body = if matches!(message, ChildMessage::Opened(_)) { body } else { Vec::new() };
        let mut pipe = Vec::new();
        write_child_frame(&mut pipe, &message, &body).unwrap();
        let decoded = read_child_frame(&mut &pipe[..]).unwrap().unwrap();
        prop_assert_eq!(decoded, ChildFrame { message, body });
    }

    #[test]
    fn opens_round_trip_from_python_shaped_json(
        id in any::<u64>(),
        dest in any::<String>(),
        address in any::<String>(),
        deadline_ms in any::<u32>(),
    ) {
        let header = json!({
            "type": "open", "id": id, "dest": dest, "address": address,
            "deadline_ms": deadline_ms,
        });
        let mut pipe = Vec::new();
        write_frame(&mut pipe, &serde_json::to_vec(&header).unwrap(), b"").unwrap();
        let decoded = read_parent_frame(&mut &pipe[..]).unwrap().unwrap();
        let ParentMessage::Open(open) = decoded.message else {
            panic!("not an open");
        };
        prop_assert_eq!(open, Open { id, dest, address, deadline_ms });
    }
}
