//! `tests/vectors/netcheck/urls.json`: `is_loopback_url`, `tool_url_problem` and
//! `worker_url_problem` against what Python computed for every vector, reason strings included.

use std::error::Error;

use hera_netcheck::{UrlProblem, is_loopback_url, tool_url_problem, worker_url_problem};
use serde::Deserialize;

const VECTORS: &str = concat!(
    env!("CARGO_MANIFEST_DIR"),
    "/../../../tests/vectors/netcheck/urls.json"
);
const EXPECTED_CASES: usize = 1639;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Case {
    url: String,
    is_loopback_url: bool,
    tool_url_problem: Option<String>,
    worker_url_problem: Option<String>,
}

fn load() -> Result<Vec<Case>, Box<dyn Error>> {
    Ok(serde_json::from_str(&std::fs::read_to_string(VECTORS)?)?)
}

fn reason(problem: Option<UrlProblem>) -> Option<String> {
    problem.map(|problem| problem.as_str().to_owned())
}

#[test]
fn every_url_vector_matches_python() -> Result<(), Box<dyn Error>> {
    let cases = load()?;
    assert_eq!(cases.len(), EXPECTED_CASES, "urls.json case count");
    let mut failures = Vec::new();
    for case in cases {
        let got = (
            is_loopback_url(&case.url),
            reason(tool_url_problem(&case.url)),
            reason(worker_url_problem(&case.url)),
        );
        let want = (
            case.is_loopback_url,
            case.tool_url_problem.clone(),
            case.worker_url_problem.clone(),
        );
        if got != want {
            failures.push(format!("{:?}: got {got:?}, want {want:?}", case.url));
        }
    }
    assert!(failures.is_empty(), "{}", failures.join("\n"));
    Ok(())
}
