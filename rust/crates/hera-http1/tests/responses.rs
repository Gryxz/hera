//! `tests/vectors/http1/responses.json`: every raw response read as the Python transport reads
//! it, compared with what http.client returned or raised.
//!
//! For each cap in `read_capped` the response is read with `BodyRead::UpTo(cap + 1)`, as the
//! transport calls `read(cap + 1)`; the body is cut to `cap` and `truncated` is whether more
//! came. `read_all` is `read()`, here `BodyRead::All { max: usize::MAX }`.

use std::collections::BTreeMap;
use std::error::Error;

use hera_http1::{BodyRead, Http1Error, Response, read_response};
use serde::Deserialize;

const VECTORS: &str = concat!(
    env!("CARGO_MANIFEST_DIR"),
    "/../../../tests/vectors/http1/responses.json"
);
const EXPECTED_CASES: usize = 807;
const EXPECTED_CAPS: [usize; 3] = [0, 7, 1_000_000];

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Case {
    name: String,
    raw: Packed,
    read_capped: BTreeMap<String, Outcome>,
    read_all: Outcome,
}

/// A byte string in the generator's `_pack` format: one ISO-8859-1 string, or a list of such
/// strings and `[character, count]` runs.
#[derive(Deserialize)]
#[serde(untagged)]
enum Packed {
    Text(String),
    Pieces(Vec<Piece>),
}

#[derive(Deserialize)]
#[serde(untagged)]
enum Piece {
    Text(String),
    Run(String, usize),
}

#[derive(Debug, PartialEq, Eq, Deserialize)]
#[serde(untagged)]
enum Outcome {
    Failure(Failure),
    Success(Success),
}

#[derive(Debug, PartialEq, Eq, Deserialize)]
#[serde(deny_unknown_fields)]
struct Failure {
    error: String,
}

/// Header fields as (name, value) bytes.
type Headers = Vec<(Vec<u8>, Vec<u8>)>;

#[derive(Debug, PartialEq, Eq, Deserialize)]
#[serde(deny_unknown_fields)]
struct Success {
    status: u16,
    #[serde(deserialize_with = "packed_headers")]
    headers: Headers,
    #[serde(deserialize_with = "packed_bytes")]
    body: Vec<u8>,
    truncated: bool,
}

/// The bytes of an ISO-8859-1 string; `None` if a character is above U+00FF.
fn latin1_bytes(text: &str) -> Option<Vec<u8>> {
    text.chars().map(|c| u8::try_from(c).ok()).collect()
}

impl Packed {
    fn bytes(&self) -> Option<Vec<u8>> {
        match self {
            Self::Text(text) => latin1_bytes(text),
            Self::Pieces(pieces) => {
                let mut bytes = Vec::new();
                for piece in pieces {
                    match piece {
                        Piece::Text(text) => bytes.extend(latin1_bytes(text)?),
                        Piece::Run(text, count) => {
                            let [byte] = latin1_bytes(text)?[..] else {
                                return None;
                            };
                            bytes.extend(std::iter::repeat_n(byte, *count));
                        }
                    }
                }
                Some(bytes)
            }
        }
    }
}

fn packed_bytes<'de, D: serde::Deserializer<'de>>(deserializer: D) -> Result<Vec<u8>, D::Error> {
    Packed::deserialize(deserializer)?
        .bytes()
        .ok_or_else(|| serde::de::Error::custom("not a packed byte string"))
}

fn packed_headers<'de, D: serde::Deserializer<'de>>(deserializer: D) -> Result<Headers, D::Error> {
    let pairs = Vec::<(Packed, Packed)>::deserialize(deserializer)?;
    pairs
        .iter()
        .map(|(name, value)| Some((name.bytes()?, value.bytes()?)))
        .collect::<Option<_>>()
        .ok_or_else(|| serde::de::Error::custom("not a packed header list"))
}

fn load() -> Result<Vec<Case>, Box<dyn Error>> {
    Ok(serde_json::from_str(&std::fs::read_to_string(VECTORS)?)?)
}

/// What the Python transport would have recorded for this read, in the vector's terms.
fn outcome(result: Result<Response, Http1Error>, cap: Option<usize>) -> Outcome {
    let response = match result {
        Ok(response) => response,
        Err(error) => {
            let name = error.python_name().unwrap_or("<no Python counterpart>");
            return Outcome::Failure(Failure {
                error: name.to_owned(),
            });
        }
    };
    let truncated = cap.is_some_and(|cap| response.body.len() > cap);
    let mut body = response.body;
    if let Some(cap) = cap {
        body.truncate(cap);
    }
    let headers = response
        .headers
        .iter()
        .map(|(name, value)| (latin1_bytes(name), latin1_bytes(value)))
        .map(|(name, value)| (name.unwrap_or_default(), value.unwrap_or_default()))
        .collect();
    Outcome::Success(Success {
        status: response.status,
        headers,
        body,
        truncated,
    })
}

fn check_case(case: &Case, failures: &mut Vec<String>) -> Result<(), Box<dyn Error>> {
    let raw = case.raw.bytes().ok_or("raw is not a packed byte string")?;
    let caps: Vec<usize> = case
        .read_capped
        .keys()
        .map(|cap| cap.parse())
        .collect::<Result<_, _>>()?;
    let mut sorted = caps.clone();
    sorted.sort_unstable();
    assert_eq!(sorted, EXPECTED_CAPS, "{}: caps", case.name);
    for (cap, want) in caps.iter().zip(case.read_capped.values()) {
        let got = outcome(
            read_response(&mut &raw[..], BodyRead::UpTo(cap + 1)),
            Some(*cap),
        );
        if &got != want {
            failures.push(format!(
                "{} / read({}): got {got:?}, want {want:?}",
                case.name,
                cap + 1
            ));
        }
    }
    let all = BodyRead::All { max: usize::MAX };
    let got = outcome(read_response(&mut &raw[..], all), None);
    if got != case.read_all {
        let want = &case.read_all;
        failures.push(format!(
            "{} / read(): got {got:?}, want {want:?}",
            case.name
        ));
    }
    Ok(())
}

#[test]
fn every_response_vector_matches_http_client() -> Result<(), Box<dyn Error>> {
    let cases = load()?;
    assert_eq!(cases.len(), EXPECTED_CASES, "responses.json case count");
    let mut failures = Vec::new();
    for case in &cases {
        check_case(case, &mut failures)?;
    }
    let shown: Vec<String> = failures
        .iter()
        .take(40)
        .map(|line| line.chars().take(600).collect())
        .collect();
    assert!(
        failures.is_empty(),
        "{} mismatches, first ones:\n{}",
        failures.len(),
        shown.join("\n")
    );
    Ok(())
}
