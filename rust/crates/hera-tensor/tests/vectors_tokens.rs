//! `tests/vectors/dacp/tokens.json`: the token file codec against the Python reference.

// Helpers outside `#[test]` functions are marked `cfg(test)` so the workspace's test allowances
// (unwrap, expect, panic, indexing) apply to them, as in hera-gpu's tests.
#[cfg(test)]
mod common;

use common::{cases, hex, i64_of, list, load, name, outcome, str_of, u16_of, u64_of};
use hera_tensor::tokens::{MAX_SEQ, SETS};
use hera_tensor::{Example, TensorError, TokenSets, decode_tokens, encode_tokens, select};
use serde_json::Value;

#[cfg(test)]
fn doc() -> Value {
    load("tokens.json")
}

/// An example from `[id, label, [token, ...]]`, through the checked constructor (the vectors hold
/// out-of-range values).
#[cfg(test)]
fn example_in(spec: &Value) -> Result<Example, TensorError> {
    let [id, label, tokens] = list(spec) else {
        panic!("bad example {spec}")
    };
    let tokens: Vec<i64> = list(tokens).iter().map(i64_of).collect();
    Example::new(i64_of(id), i64_of(label), &tokens)
}

#[cfg(test)]
fn examples_in(spec: &Value) -> Result<Vec<Example>, TensorError> {
    list(spec).iter().map(example_in).collect()
}

/// Sets from `[[name, [example, ...]], ...]`.
#[cfg(test)]
fn sets_in(spec: &Value) -> Result<TokenSets, TensorError> {
    list(spec)
        .iter()
        .map(|entry| {
            let [name, examples] = list(entry) else {
                panic!("bad set {entry}")
            };
            Ok((str_of(name).to_owned(), examples_in(examples)?))
        })
        .collect()
}

#[cfg(test)]
fn assert_examples(got: &[&Example], expect: &Value, context: &str) {
    let want = examples_in(expect).unwrap();
    assert_eq!(got, want.iter().collect::<Vec<_>>(), "{context}");
}

#[test]
fn constants() {
    let doc = doc();
    assert_eq!(MAX_SEQ as u64, u64_of(&doc["constants"]["MAX_SEQ"]));
    let sets: Vec<&str> = list(&doc["constants"]["SETS"]).iter().map(str_of).collect();
    assert_eq!(sets, SETS);
}

#[test]
fn encode_vectors() {
    let doc = doc();
    for case in cases(&doc, "encode") {
        let context = name(case);
        let got =
            sets_in(&case["sets"]).and_then(|sets| encode_tokens(&sets, u16_of(&case["salt"])));
        if let Some(data) = outcome(got, &case["expect"], &context) {
            assert_eq!(data, hex(str_of(&case["expect"]["file"])), "{context}");
        }
    }
}

#[test]
fn decode_vectors() {
    let doc = doc();
    for case in cases(&doc, "decode") {
        let context = name(case);
        let got = decode_tokens(&hex(str_of(&case["file"])));
        let Some((sets, salt)) = outcome(got, &case["expect"], &context) else {
            continue;
        };
        assert_eq!(salt, u16_of(&case["expect"]["salt"]), "{context}");
        // The vector lists the sets in file order, which is the order of SETS.
        let want = list(&case["expect"]["sets"]);
        assert_eq!(sets.len(), want.len(), "{context}");
        for entry in want {
            let [set, examples] = list(entry) else {
                panic!("bad set {entry}")
            };
            let got: Vec<&Example> = sets[str_of(set)].iter().collect();
            assert_examples(&got, examples, &context);
        }
    }
}

#[test]
fn select_vectors() {
    let doc = doc();
    for case in cases(&doc, "select") {
        let context = name(case);
        let examples = examples_in(&case["examples"]).unwrap();
        let positions: Vec<usize> = list(&case["positions"])
            .iter()
            .map(|p| usize::try_from(u64_of(p)).unwrap())
            .collect();
        if let Some(picked) = outcome(select(&examples, &positions), &case["expect"], &context) {
            assert_examples(&picked, &case["expect"]["examples"], &context);
        }
    }
}
