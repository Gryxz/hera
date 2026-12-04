//! `tests/vectors/netcheck/netloc_nfkc.json` through the public API: a netloc holding one of the
//! listed characters is malformed for `urlsplit`, and a netloc holding any other non-ASCII
//! character is not refused for that reason.

use std::error::Error;

use hera_netcheck::{UrlProblem, worker_url_problem};
use serde::Deserialize;

const VECTORS: &str = concat!(
    env!("CARGO_MANIFEST_DIR"),
    "/../../../tests/vectors/netcheck/netloc_nfkc.json"
);
const EXPECTED_CODE_POINTS: usize = 19;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Table {
    code_points: Vec<u32>,
    forbidden: String,
    unicode_version: String,
}

/// The listed code points, after checking the file describes the table this crate expects.
fn listed_code_points() -> Result<Vec<u32>, Box<dyn Error>> {
    let table: Table = serde_json::from_str(&std::fs::read_to_string(VECTORS)?)?;
    let expected = (EXPECTED_CODE_POINTS, "/?#@:", "15.1.0");
    let found = (
        table.code_points.len(),
        table.forbidden.as_str(),
        table.unicode_version.as_str(),
    );
    if found != expected {
        return Err(format!("netloc_nfkc.json holds {found:?}, expected {expected:?}").into());
    }
    Ok(table.code_points)
}

/// A worker URL whose host holds `c`: well-formed apart from `c`, and acceptable unless `c`
/// makes `urlsplit` refuse it.
fn problem_with(c: char) -> Option<UrlProblem> {
    worker_url_problem(&format!("https://wor{c}ker.example/v1"))
}

#[test]
fn every_listed_character_makes_the_netloc_malformed() -> Result<(), Box<dyn Error>> {
    for code in listed_code_points()? {
        let c = char::from_u32(code).ok_or("not a scalar value")?;
        assert_eq!(
            problem_with(c),
            Some(UrlProblem::MalformedUrl),
            "U+{code:04X}"
        );
    }
    Ok(())
}

/// Every non-ASCII character of the Basic Multilingual Plane, where all listed characters are,
/// and every 61st character above it (a full sweep takes too long in a debug build; the crate's
/// unit test checks its table against the whole generated list).
#[test]
fn no_other_non_ascii_character_does() -> Result<(), Box<dyn Error>> {
    let refused: Vec<u32> = (0x80..=0xFFFF_u32)
        .chain((0x1_0000..=0x10_FFFF_u32).step_by(61))
        .filter_map(char::from_u32)
        .filter(|&c| problem_with(c) == Some(UrlProblem::MalformedUrl))
        .map(u32::from)
        .collect();
    assert_eq!(refused, listed_code_points()?);
    Ok(())
}
