//! `tests/vectors/netcheck/addresses.json` through the public API: the two classifiers,
//! `parse_address` and `ipv4_form` against what Python computed for every vector.
//! (The `properties` of each vector are checked by the crate's own unit tests.)

use std::error::Error;
use std::net::IpAddr;

use hera_netcheck::{NetcheckError, ipv4_form, is_global_address, is_local_address, parse_address};
use serde::Deserialize;

const VECTORS: &str = concat!(
    env!("CARGO_MANIFEST_DIR"),
    "/../../../tests/vectors/netcheck/addresses.json"
);
const EXPECTED_CASES: usize = 1914;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Case {
    input: String,
    parsed: Option<String>,
    scoped: bool,
    ipv4_form: Option<String>,
    properties: Option<serde_json::Value>,
    is_global_address: bool,
    is_local_address: bool,
}

fn load() -> Result<Vec<Case>, Box<dyn Error>> {
    Ok(serde_json::from_str(&std::fs::read_to_string(VECTORS)?)?)
}

/// What `parse_address` must return for a vector, from Python's `parsed` and `scoped`.
fn expected_parse(case: &Case) -> Result<String, NetcheckError> {
    match &case.parsed {
        None => Err(NetcheckError::NotAnAddress),
        Some(_) if case.scoped => Err(NetcheckError::Scoped),
        Some(parsed) => Ok(parsed.clone()),
    }
}

#[test]
fn every_address_vector_matches_python() -> Result<(), Box<dyn Error>> {
    let cases = load()?;
    assert_eq!(cases.len(), EXPECTED_CASES, "addresses.json case count");
    let mut failures = Vec::new();
    for case in cases {
        assert_eq!(case.parsed.is_some(), case.properties.is_some());
        let parsed = parse_address(&case.input);
        let got = (
            is_global_address(&case.input),
            is_local_address(&case.input),
            parsed.map(|ip| ip.to_string()),
        );
        let want = (
            case.is_global_address,
            case.is_local_address,
            expected_parse(&case),
        );
        if got != want {
            failures.push(format!("{:?}: got {got:?}, want {want:?}", case.input));
        }
        if let Ok(ip) = parsed {
            let form = ipv4_form(ip).to_string();
            if Some(&form) != case.ipv4_form.as_ref() {
                failures.push(format!("{:?}: ipv4_form {form}", case.input));
            }
        }
    }
    assert!(failures.is_empty(), "{}", failures.join("\n"));
    Ok(())
}

#[test]
fn ipv4_form_follows_python_order() {
    let form = |text: &str| ipv4_form(text.parse::<IpAddr>().unwrap()).to_string();
    assert_eq!(form("::ffff:10.0.0.1"), "10.0.0.1");
    assert_eq!(form("2002:808:808::1"), "8.8.8.8");
    // Teredo: the client address is the last 32 bits, inverted.
    assert_eq!(form("2001:0:4136:e378:8000:63bf:f7f7:f7f7"), "8.8.8.8");
    assert_eq!(form("64:ff9b::7f00:1"), "127.0.0.1");
    assert_eq!(form("64:ff9b:1::7f00:1"), "64:ff9b:1::7f00:1");
    assert_eq!(form("1.2.3.4"), "1.2.3.4");
}

#[test]
fn scoped_and_unparseable_addresses_are_local_and_never_global() {
    for text in [
        "fe80::1%eth0",
        "2001:4860:4860::8888%1",
        "",
        "localhost",
        "1.2.3.4 ",
    ] {
        assert!(!is_global_address(text), "{text:?}");
        assert!(is_local_address(text), "{text:?}");
    }
}
