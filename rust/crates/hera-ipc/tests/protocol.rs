//! Protocol tests through the public API: decoding every parent message, refusing malformed
//! headers, round-tripping child messages, and keeping secrets out of errors and debug output.

use hera_ipc::{
    ChildFrame, ChildMessage, ExchangeFailure, ExchangeResponse, FailureCode, FatalCode, IpcError,
    Method, ParentFrame, ParentMessage, RawFrame, Stage, read_child_frame, read_parent_frame,
    write_child_frame, write_frame,
};
use proptest::prelude::*;
use serde_json::{Value, json};

const SECRET: &str = "sk-live-DO-NOT-LEAK-7f3a";

fn frame(header: &Value, body: &[u8]) -> RawFrame {
    // `Value`'s `Display` is its compact JSON text.
    RawFrame {
        header: header.to_string().into_bytes(),
        body: body.to_vec(),
    }
}

fn decode(header: &Value) -> Result<ParentFrame, IpcError> {
    ParentFrame::decode(frame(header, b""))
}

fn decode_text(header: &[u8]) -> Result<ParentFrame, IpcError> {
    ParentFrame::decode(RawFrame {
        header: header.to_vec(),
        body: Vec::new(),
    })
}

fn destination(name: &str) -> Value {
    json!({
        "name": name,
        "kind": "model",
        "scheme": "https",
        "host": "api.example.com",
        "port": 443,
        "path_prefix": "/v1/",
        "secret_headers": [["x-api-key", SECRET]],
        "local": false,
        "timeout_ms": 60_000,
        "max_response_bytes": 2_000_000,
    })
}

fn exchange_header() -> Value {
    json!({
        "type": "exchange",
        "id": 7,
        "dest": "anthropic",
        "method": "POST",
        "target": "/v1/messages",
        "headers": [["content-type", "application/json"]],
        "deadline_ms": 30_000,
    })
}

// ---- parent messages: accepted --------------------------------------------------------------

#[test]
fn decodes_hello() {
    let decoded = decode(&json!({"type": "hello", "proto": 1})).unwrap();
    assert!(matches!(decoded.message, ParentMessage::Hello { proto: 1 }));
}

#[test]
fn hello_with_another_version_still_decodes_so_the_gateway_can_answer_it() {
    let decoded = decode(&json!({"type": "hello", "proto": 2})).unwrap();
    assert!(matches!(decoded.message, ParentMessage::Hello { proto: 2 }));
}

#[test]
fn decodes_configure() {
    let header = json!({"type": "configure", "destinations": [destination("a"), destination("b")]});
    let ParentMessage::Configure(configure) = decode(&header).unwrap().message else {
        panic!("not a configure");
    };
    let names: Vec<&str> = configure
        .destinations
        .iter()
        .map(|d| d.name.as_str())
        .collect();
    assert_eq!(names, ["a", "b"]);
    assert_eq!(
        configure.destinations[0].secret_headers[0].1.expose(),
        SECRET
    );
}

#[test]
fn decodes_an_empty_configure() {
    let decoded = decode(&json!({"type": "configure", "destinations": []})).unwrap();
    assert!(matches!(decoded.message, ParentMessage::Configure(c) if c.destinations.is_empty()));
}

#[test]
fn decodes_exchange_and_keeps_its_body() {
    let decoded = ParentFrame::decode(frame(&exchange_header(), b"{\"x\":1}")).unwrap();
    let ParentMessage::Exchange(exchange) = decoded.message else {
        panic!("not an exchange");
    };
    assert_eq!(exchange.id, 7);
    assert_eq!(exchange.dest, "anthropic");
    assert_eq!(exchange.method, Method::Post);
    assert_eq!(exchange.method.as_str(), "POST");
    assert_eq!(exchange.target, "/v1/messages");
    assert_eq!(
        exchange.headers,
        [("content-type".to_owned(), "application/json".to_owned())]
    );
    assert_eq!(exchange.deadline_ms, 30_000);
    assert_eq!(decoded.body, b"{\"x\":1}");
}

#[test]
fn decodes_shutdown() {
    let decoded = decode(&json!({"type": "shutdown"})).unwrap();
    assert!(matches!(decoded.message, ParentMessage::Shutdown {}));
}

#[test]
fn reads_a_sequence_of_frames_from_a_pipe() {
    let mut pipe = Vec::new();
    for header in [
        json!({"type": "hello", "proto": 1}),
        json!({"type": "shutdown"}),
    ] {
        write_frame(&mut pipe, &serde_json::to_vec(&header).unwrap(), b"").unwrap();
    }
    let mut input = &pipe[..];
    let first = read_parent_frame(&mut input).unwrap().unwrap();
    assert_eq!(first.message.type_name(), "hello");
    let second = read_parent_frame(&mut input).unwrap().unwrap();
    assert_eq!(second.message.type_name(), "shutdown");
    assert!(read_parent_frame(&mut input).unwrap().is_none());
}

// ---- parent messages: refused ---------------------------------------------------------------

#[test]
fn refuses_unknown_fields_at_every_level() {
    let mut nested = destination("a");
    nested["verify"] = json!(false);
    let cases = [
        json!({"type": "hello", "proto": 1, "debug": true}),
        json!({"type": "shutdown", "now": true}),
        json!({"type": "configure", "destinations": [], "extra": 1}),
        json!({"type": "configure", "destinations": [nested]}),
        {
            let mut header = exchange_header();
            header["follow_redirects"] = json!(true);
            header
        },
    ];
    for header in cases {
        let result = decode(&header);
        assert!(
            matches!(result, Err(IpcError::InvalidMessage { .. })),
            "{header}: {result:?}"
        );
    }
}

#[test]
fn refuses_missing_and_mistyped_fields() {
    let mut no_deadline = exchange_header();
    no_deadline.as_object_mut().unwrap().remove("deadline_ms");
    let cases = [
        json!({"type": "hello"}),
        json!({"type": "hello", "proto": "1"}),
        json!({"type": "hello", "proto": -1}),
        json!({"type": "configure"}),
        no_deadline,
        {
            let mut header = exchange_header();
            header["method"] = json!("post");
            header
        },
        {
            let mut header = exchange_header();
            header["method"] = json!("DELETE");
            header
        },
        {
            let mut header = exchange_header();
            header["headers"] = json!({"content-type": "application/json"});
            header
        },
        {
            let mut header = exchange_header();
            header["deadline_ms"] = json!(4_294_967_296_u64);
            header
        },
    ];
    for header in cases {
        let result = decode(&header);
        assert!(
            matches!(result, Err(IpcError::InvalidMessage { .. })),
            "{header}: {result:?}"
        );
    }
}

#[test]
fn refuses_a_duplicated_field() {
    let result = decode_text(br#"{"type":"hello","proto":1,"proto":1}"#);
    assert!(
        matches!(result, Err(IpcError::InvalidMessage { .. })),
        "{result:?}"
    );
}

#[test]
fn refuses_unknown_and_missing_types() {
    for header in [
        json!({"type": "helo", "proto": 1}),
        json!({"type": "hello_ok", "proto": 1}),
    ] {
        assert!(
            matches!(decode(&header), Err(IpcError::UnknownType)),
            "{header}"
        );
    }
    for header in [
        json!({"proto": 1}),
        json!({"type": 1}),
        json!([1]),
        json!("hello"),
        json!(null),
    ] {
        assert!(
            matches!(decode(&header), Err(IpcError::MissingType)),
            "{header}"
        );
    }
}

#[test]
fn refuses_invalid_utf8_and_invalid_json() {
    assert!(matches!(
        decode_text(b"{\"type\":\"\xff\"}"),
        Err(IpcError::InvalidUtf8)
    ));
    for text in [
        &b"{"[..],
        b"{\"type\":\"hello\",}",
        b"{} {}",
        b"hello",
        b"   ",
    ] {
        let result = decode_text(text);
        assert!(
            matches!(result, Err(IpcError::InvalidJson { .. })),
            "{text:?}: {result:?}"
        );
    }
}

#[test]
fn refuses_a_body_on_messages_that_take_none() {
    for header in [
        json!({"type": "hello", "proto": 1}),
        json!({"type": "configure", "destinations": []}),
        json!({"type": "shutdown"}),
    ] {
        let result = ParentFrame::decode(frame(&header, b"x"));
        assert!(
            matches!(result, Err(IpcError::UnexpectedBody { .. })),
            "{header}"
        );
    }
}

#[test]
fn refuses_inconsistent_destinations_and_duplicate_names() {
    let header = json!({"type": "configure", "destinations": [destination("a"), destination("a")]});
    let result = decode(&header);
    assert!(
        matches!(
            result,
            Err(IpcError::InvalidDestination {
                index: 1,
                reason: "name is used twice"
            })
        ),
        "{result:?}"
    );

    let mut zero_port = destination("b");
    zero_port["port"] = json!(0);
    let header = json!({"type": "configure", "destinations": [destination("a"), zero_port]});
    let result = decode(&header);
    assert!(
        matches!(
            result,
            Err(IpcError::InvalidDestination {
                index: 1,
                reason: "port is 0"
            })
        ),
        "{result:?}"
    );
}

#[cfg(not(feature = "test-seams"))]
#[test]
fn a_release_build_refuses_the_test_seam_fields() {
    for field in ["test_resolve", "test_allow_loopback"] {
        let mut header = json!({"type": "configure", "destinations": []});
        header[field] = json!([]);
        assert!(
            matches!(decode(&header), Err(IpcError::InvalidMessage { .. })),
            "{field}"
        );
    }
}

#[cfg(feature = "test-seams")]
#[test]
fn a_test_build_accepts_the_test_seam_fields() {
    let header = json!({
        "type": "configure",
        "destinations": [],
        "test_resolve": [["api.example.com", "127.0.0.1"], ["api.example.com", "::1"]],
        "test_allow_loopback": true,
    });
    let ParentMessage::Configure(configure) = decode(&header).unwrap().message else {
        panic!("not a configure");
    };
    assert_eq!(configure.test_resolve.len(), 2);
    assert!(configure.test_allow_loopback);

    let bad = json!({"type": "configure", "destinations": [], "test_resolve": [["h", "nope"]]});
    assert!(matches!(decode(&bad), Err(IpcError::InvalidMessage { .. })));
}

// ---- fatal codes ------------------------------------------------------------------------------

#[test]
fn each_decode_error_maps_to_its_fatal_code() {
    let cases = [
        (decode_text(b"\xff"), FatalCode::InvalidUtf8),
        (decode_text(b"{"), FatalCode::InvalidJson),
        (decode_text(b"[]"), FatalCode::InvalidMessage),
        (decode_text(br#"{"type":"nope"}"#), FatalCode::UnknownType),
        (
            decode_text(br#"{"type":"hello"}"#),
            FatalCode::InvalidMessage,
        ),
    ];
    for (result, expected) in cases {
        assert_eq!(result.unwrap_err().fatal_code(), expected);
    }
    let truncated = read_parent_frame(&mut &[0u8, 0, 0, 5, b'{'][..]).unwrap_err();
    assert_eq!(truncated.fatal_code(), FatalCode::TruncatedFrame);
    let oversized = read_parent_frame(&mut &[0xffu8, 0xff, 0xff, 0xff][..]).unwrap_err();
    assert_eq!(oversized.fatal_code(), FatalCode::FrameLength);
}

// ---- secrets ----------------------------------------------------------------------------------

#[test]
fn a_decoded_configure_never_prints_its_secret() {
    let header = json!({"type": "configure", "destinations": [destination("a")]});
    let decoded = decode(&header).unwrap();
    let printed = format!("{decoded:?}");
    assert!(!printed.contains(SECRET), "{printed}");
}

#[test]
fn errors_never_quote_the_input() {
    // The secret sits where each decoding step will complain about it.
    let mut misplaced = destination("a");
    misplaced["port"] = json!(SECRET);
    let mut bad_pair = destination("a");
    bad_pair["secret_headers"] = json!([[SECRET]]);
    let cases = [
        serde_json::to_vec(&json!({"type": SECRET})).unwrap(),
        serde_json::to_vec(&json!({"type": "configure", "destinations": [misplaced]})).unwrap(),
        serde_json::to_vec(&json!({"type": "configure", "destinations": [bad_pair]})).unwrap(),
        serde_json::to_vec(&json!({"type": "configure", SECRET: 1, "destinations": []})).unwrap(),
        format!("{{\"type\":\"configure\",\"destinations\":[\"{SECRET}").into_bytes(),
    ];
    for header in cases {
        let err = decode_text(&header).unwrap_err();
        let shown = format!("{err} {err:?}");
        assert!(!shown.contains(SECRET), "{shown}");
        assert!(!shown.contains("sk-live"), "{shown}");
    }
}

// ---- child messages ---------------------------------------------------------------------------

#[test]
fn child_messages_have_the_documented_wire_form() {
    let response = ChildMessage::Response(ExchangeResponse {
        id: 7,
        status: 200,
        headers: vec![("content-type".to_owned(), "application/json".to_owned())],
        address: "203.0.113.5".to_owned(),
        peer_cert_sha256: None,
    });
    assert_eq!(
        serde_json::to_value(&response).unwrap(),
        json!({
            "type": "response",
            "id": 7,
            "status": 200,
            "headers": [["content-type", "application/json"]],
            "address": "203.0.113.5",
            "peer_cert_sha256": null,
        })
    );

    let failure = ChildMessage::Failure(ExchangeFailure {
        id: 8,
        code: FailureCode::PinMismatch,
        stage: Stage::Handshake,
        may_have_arrived: false,
    });
    assert_eq!(
        serde_json::to_value(&failure).unwrap(),
        json!({
            "type": "failure",
            "id": 8,
            "code": "pin_mismatch",
            "stage": "handshake",
            "may_have_arrived": false,
        })
    );

    let fatal = ChildMessage::Fatal {
        code: FatalCode::UnknownType,
    };
    assert_eq!(
        serde_json::to_value(&fatal).unwrap(),
        json!({"type": "fatal", "code": "unknown_type"})
    );
}

#[test]
fn write_child_frame_refuses_a_body_where_none_belongs() {
    let mut out = Vec::new();
    let message = ChildMessage::Configured {
        names: vec!["a".to_owned()],
    };
    let result = write_child_frame(&mut out, &message, b"oops");
    assert!(matches!(
        result,
        Err(IpcError::UnexpectedBody {
            message_type: "configured"
        })
    ));
    assert!(out.is_empty());
}

#[test]
fn the_child_decoder_is_as_strict_as_the_parent_decoder() {
    let cases = [
        (json!({"type": "hello", "proto": 1}), "unknown type"),
        (json!({"type": "fatal", "code": "oops"}), "unknown code"),
        (
            json!({"type": "configured", "names": [], "extra": 1}),
            "unknown field",
        ),
    ];
    for (header, why) in cases {
        assert!(ChildFrame::decode(frame(&header, b"")).is_err(), "{why}");
    }
}

// ---- review findings (audit R1) ---------------------------------------------------------------

#[test]
fn refuses_a_duplicated_field_inside_a_destination() {
    // `serde_json::Value` keeps only the last `local`; the decoder must refuse the pair.
    let one = destination("a").to_string();
    let twice = one.replacen("\"local\":false", "\"local\":false,\"local\":true", 1);
    assert_ne!(one, twice);
    let header = format!("{{\"type\":\"configure\",\"destinations\":[{twice}]}}");
    let result = decode_text(header.as_bytes());
    assert!(
        matches!(result, Err(IpcError::InvalidMessage { .. })),
        "{result:?}"
    );
}

#[test]
fn a_schema_error_reports_no_position() {
    let result = decode(&json!({"type": "hello", "proto": 1, "extra": true}));
    assert!(
        matches!(result, Err(IpcError::InvalidMessage { line: 0, column: 0 })),
        "{result:?}"
    );
}

/// `response` and `opened` must carry `peer_cert_sha256`, `null` allowed, as the Python
/// decoder requires.
#[test]
fn a_child_message_must_carry_peer_cert_sha256_even_when_null() {
    let response = json!({
        "type": "response",
        "id": 1,
        "status": 200,
        "headers": [],
        "address": "203.0.113.5",
        "peer_cert_sha256": null,
    });
    let opened = json!({
        "type": "opened",
        "id": 1,
        "address": "203.0.113.5",
        "peer_cert_sha256": null,
    });
    for mut header in [response, opened] {
        assert!(ChildFrame::decode(frame(&header, b"")).is_ok(), "{header}");
        header["peer_cert_sha256"] = json!("ab".repeat(32));
        assert!(ChildFrame::decode(frame(&header, b"")).is_ok(), "{header}");

        header.as_object_mut().unwrap().remove("peer_cert_sha256");
        let result = ChildFrame::decode(frame(&header, b""));
        assert!(
            matches!(result, Err(IpcError::InvalidMessage { .. })),
            "{header}: {result:?}"
        );
    }
}

#[test]
fn test_seams_says_whether_the_seam_fields_are_accepted() {
    assert_eq!(hera_ipc::TEST_SEAMS, cfg!(feature = "test-seams"));
    for (field, value) in [
        ("test_resolve", json!([])),
        ("test_allow_loopback", json!(false)),
        ("test_connect", json!([])),
    ] {
        let mut header = json!({"type": "configure", "destinations": []});
        header[field] = value;
        assert_eq!(decode(&header).is_ok(), hera_ipc::TEST_SEAMS, "{field}");
    }
}

// ---- property tests ---------------------------------------------------------------------------

fn failure_code() -> impl Strategy<Value = FailureCode> {
    proptest::sample::select(FailureCode::ALL.to_vec())
}

fn stage() -> impl Strategy<Value = Stage> {
    proptest::sample::select(Stage::ALL.to_vec())
}

fn header_pairs() -> impl Strategy<Value = Vec<(String, String)>> {
    proptest::collection::vec((any::<String>(), any::<String>()), 0..4)
}

fn child_message() -> impl Strategy<Value = ChildMessage> {
    prop_oneof![
        (
            any::<u32>(),
            any::<String>(),
            proptest::collection::vec(any::<String>(), 0..3)
        )
            .prop_map(|(proto, version, features)| ChildMessage::HelloOk {
                proto,
                version,
                features
            }),
        proptest::collection::vec(any::<String>(), 0..4)
            .prop_map(|names| ChildMessage::Configured { names }),
        (
            any::<u64>(),
            any::<u16>(),
            header_pairs(),
            any::<String>(),
            any::<Option<String>>()
        )
            .prop_map(|(id, status, headers, address, peer_cert_sha256)| {
                ChildMessage::Response(ExchangeResponse {
                    id,
                    status,
                    headers,
                    address,
                    peer_cert_sha256,
                })
            }),
        (any::<u64>(), failure_code(), stage(), any::<bool>()).prop_map(
            |(id, code, stage, may_have_arrived)| {
                ChildMessage::Failure(ExchangeFailure {
                    id,
                    code,
                    stage,
                    may_have_arrived,
                })
            }
        ),
        proptest::sample::select(FatalCode::ALL.to_vec())
            .prop_map(|code| ChildMessage::Fatal { code }),
    ]
}

proptest! {
    #[test]
    fn child_messages_round_trip(
        message in child_message(),
        body in proptest::collection::vec(any::<u8>(), 0..256),
    ) {
        let body = if matches!(message, ChildMessage::Response(_)) { body } else { Vec::new() };
        let mut pipe = Vec::new();
        write_child_frame(&mut pipe, &message, &body).unwrap();
        let decoded = read_child_frame(&mut &pipe[..]).unwrap().unwrap();
        prop_assert_eq!(decoded, ChildFrame { message, body });
    }

    #[test]
    fn exchanges_round_trip_from_python_shaped_json(
        id in any::<u64>(),
        dest in any::<String>(),
        get in any::<bool>(),
        target in any::<String>(),
        headers in header_pairs(),
        deadline_ms in any::<u32>(),
        body in proptest::collection::vec(any::<u8>(), 0..256),
    ) {
        let method = if get { "GET" } else { "POST" };
        let header = json!({
            "type": "exchange", "id": id, "dest": dest, "method": method, "target": target,
            "headers": headers, "deadline_ms": deadline_ms,
        });
        let mut pipe = Vec::new();
        write_frame(&mut pipe, &serde_json::to_vec(&header).unwrap(), &body).unwrap();
        let decoded = read_parent_frame(&mut &pipe[..]).unwrap().unwrap();
        let ParentMessage::Exchange(exchange) = decoded.message else {
            panic!("not an exchange");
        };
        prop_assert_eq!(exchange.id, id);
        prop_assert_eq!(exchange.dest, dest);
        prop_assert_eq!(exchange.method.as_str(), method);
        prop_assert_eq!(exchange.target, target);
        prop_assert_eq!(exchange.headers, headers);
        prop_assert_eq!(exchange.deadline_ms, deadline_ms);
        prop_assert_eq!(decoded.body, body);
    }

    #[test]
    fn arbitrary_headers_never_panic(
        header in proptest::collection::vec(any::<u8>(), 1..512),
        body in proptest::collection::vec(any::<u8>(), 0..16),
    ) {
        let _ = ParentFrame::decode(RawFrame { header: header.clone(), body: body.clone() });
        let _ = ChildFrame::decode(RawFrame { header, body });
    }

    #[test]
    fn json_shaped_noise_never_panics(
        message_type in proptest::sample::select(vec!["hello", "configure", "exchange", "shutdown", "x"]),
        key in "[a-z_]{1,12}",
        value in prop_oneof![
            Just(Value::Null),
            any::<bool>().prop_map(Value::from),
            any::<i64>().prop_map(Value::from),
            any::<String>().prop_map(Value::from),
        ],
    ) {
        let header = json!({"type": message_type, key: value});
        let _ = decode(&header);
    }

    #[test]
    fn truncating_a_valid_stream_is_always_refused_not_misread(cut in 1usize..60) {
        let mut pipe = Vec::new();
        write_frame(&mut pipe, br#"{"type":"hello","proto":1}"#, b"").unwrap();
        prop_assume!(cut < pipe.len());
        let result = read_parent_frame(&mut &pipe[..cut]);
        prop_assert!(matches!(result, Err(IpcError::Truncated)));
    }
}
