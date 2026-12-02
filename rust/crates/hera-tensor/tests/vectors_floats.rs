//! `tests/vectors/dacp/floats.json`: `fl32`, `to_e6`, `math.fsum` and `sorted` against `CPython`.

// Helpers outside `#[test]` functions are marked `cfg(test)` so the workspace's test allowances
// (unwrap, expect, panic, indexing) apply to them, as in hera-gpu's tests.
#[cfg(test)]
mod common;

use std::collections::BTreeMap;

use common::{assert_f64, cases, f64_of, list, load, outcome, str_of};
use hera_tensor::TensorError;
use hera_tensor::float::{fl32, fsum, sorted_floats, to_e6};
use serde_json::Value;

#[cfg(test)]
fn doc() -> Value {
    load("floats.json")
}

#[test]
fn fl32_vectors() {
    let doc = doc();
    for case in cases(&doc, "fl32") {
        let context = format!("fl32({})", str_of(&case["x"]));
        if let Some(got) = outcome(fl32(f64_of(&case["x"])), &case["expect"], &context) {
            // NaN inputs map to NaN outputs with exact bits here: the vectors pin the payload.
            let want = u32::from_str_radix(str_of(&case["expect"]["f32"]), 16).unwrap();
            assert_eq!(got.to_bits(), want, "{context}");
        }
    }
}

#[test]
fn to_e6_vectors() {
    let doc = doc();
    for case in cases(&doc, "to_e6") {
        let context = format!("to_e6({})", str_of(&case["x"]));
        let got = to_e6(f64_of(&case["x"]));
        let expect = &case["expect"];
        let Some(int) = expect.get("int") else {
            outcome(got, expect, &context);
            continue;
        };
        // Python's integers are unbounded; beyond i64 Rust refuses (a documented Rust-only refusal).
        match str_of(int).parse::<i64>() {
            Ok(want) => assert_eq!(got, Ok(want), "{context}"),
            Err(_) => assert_eq!(got, Err(TensorError::E6OutOfRange), "{context}"),
        }
    }
}

#[test]
fn fsum_vectors() {
    let doc = doc();
    for case in cases(&doc, "fsum") {
        let xs: Vec<f64> = list(&case["xs"]).iter().map(f64_of).collect();
        let context = format!("fsum({xs:?})");
        if let Some(sum) = outcome(fsum(xs.iter().copied()), &case["expect"], &context) {
            assert_f64(sum, &case["expect"]["f64"], &context);
        }
    }
}

/// Every list up to length 4 over six symbols, and 3000 random lists up to length 63, sorted by
/// `CPython` 3.13. Each symbol is one float with its own bits (two of them are NaNs with different
/// payloads), so the expected string pins where each NaN ends up.
#[test]
fn sort_vectors() {
    let doc = doc();
    let symbols: BTreeMap<char, f64> = doc["symbols"]
        .as_object()
        .unwrap()
        .iter()
        .map(|(s, bits)| (s.chars().next().unwrap(), f64_of(bits)))
        .collect();
    let symbol_of = |x: f64| -> char {
        let found = symbols.iter().find(|(_, v)| v.to_bits() == x.to_bits());
        *found.unwrap().0
    };
    let mut failures = Vec::new();
    let sort_cases = cases(&doc, "sort");
    for case in sort_cases {
        let [input, want] = list(case) else {
            panic!("bad sort case {case}")
        };
        let xs: Vec<f64> = str_of(input).chars().map(|c| symbols[&c]).collect();
        let got: String = sorted_floats(&xs)
            .unwrap()
            .into_iter()
            .map(symbol_of)
            .collect();
        if got != str_of(want) {
            failures.push(format!(
                "{} -> {got}, CPython {}",
                str_of(input),
                str_of(want)
            ));
        }
    }
    assert!(
        failures.is_empty(),
        "{} of {} sorts differ, first: {:?}",
        failures.len(),
        sort_cases.len(),
        &failures[..failures.len().min(10)]
    );
}
