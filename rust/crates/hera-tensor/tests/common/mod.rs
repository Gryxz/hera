//! Helpers shared by the vector tests: reading the files `tests/gen_dacp_vectors.py` writes.
//!
//! Encodings (see the generator's docstring): bytes as lower-case hex, `f32` and `f64` as the hex
//! of their bits, a tensor set as `[[name, shape, [f32, ...]], ...]`, a refusal as
//! `{"error": class, "message": text}`, and a NaN result as `"nan"` where its bits depend on the
//! CPU.

#![allow(
    dead_code,
    reason = "each vector test uses a different part of these helpers"
)]

use std::collections::BTreeMap;
use std::path::PathBuf;

use hera_tensor::aggregate::{Aggregator, OuterOpt, RoundParams};
use hera_tensor::{Tensor, TensorError, Tensors};
use serde_json::Value;

/// One vector file, parsed.
pub(crate) fn load(name: &str) -> Value {
    let path = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../../../tests/vectors/dacp")
        .join(name);
    let text = std::fs::read_to_string(&path)
        .unwrap_or_else(|e| panic!("cannot read {}: {e}", path.display()));
    serde_json::from_str(&text).unwrap()
}

/// The cases of `section`, which must exist and not be empty.
pub(crate) fn cases<'a>(doc: &'a Value, section: &str) -> &'a [Value] {
    let list = doc[section]
        .as_array()
        .unwrap_or_else(|| panic!("no section {section}"));
    assert!(!list.is_empty(), "section {section} has no cases");
    list
}

/// A case's name, for failure messages.
pub(crate) fn name(case: &Value) -> String {
    case.get("name")
        .map_or_else(|| case.to_string(), ToString::to_string)
}

pub(crate) fn str_of(value: &Value) -> &str {
    value
        .as_str()
        .unwrap_or_else(|| panic!("not a string: {value}"))
}

pub(crate) fn u64_of(value: &Value) -> u64 {
    value
        .as_u64()
        .unwrap_or_else(|| panic!("not a u64: {value}"))
}

pub(crate) fn i64_of(value: &Value) -> i64 {
    value
        .as_i64()
        .unwrap_or_else(|| panic!("not an i64: {value}"))
}

pub(crate) fn u32_of(value: &Value) -> u32 {
    u32::try_from(u64_of(value)).unwrap()
}

pub(crate) fn u16_of(value: &Value) -> u16 {
    u16::try_from(u64_of(value)).unwrap()
}

pub(crate) fn list(value: &Value) -> &[Value] {
    value
        .as_array()
        .unwrap_or_else(|| panic!("not a list: {value}"))
}

pub(crate) fn hex(text: &str) -> Vec<u8> {
    assert!(text.len().is_multiple_of(2), "odd hex length");
    (0..text.len())
        .step_by(2)
        .map(|i| u8::from_str_radix(&text[i..i + 2], 16).unwrap())
        .collect()
}

pub(crate) fn f32_of(bits: &Value) -> f32 {
    f32::from_bits(u32::from_str_radix(str_of(bits), 16).unwrap())
}

pub(crate) fn f64_of(bits: &Value) -> f64 {
    f64::from_bits(u64::from_str_radix(str_of(bits), 16).unwrap())
}

/// A tensor set from `[[name, shape, [f32 bits, ...]], ...]`.
pub(crate) fn tensors_in(spec: &Value) -> Tensors {
    list(spec)
        .iter()
        .map(|entry| {
            let [name, shape, values] = list(entry) else {
                panic!("bad tensor spec {entry}")
            };
            let tensor = Tensor {
                shape: list(shape).iter().map(u32_of).collect(),
                values: list(values).iter().map(f32_of).collect(),
            };
            (str_of(name).to_owned(), tensor)
        })
        .collect()
}

/// Deltas by slot from `[[slot, tensor set], ...]`.
pub(crate) fn slots_in(spec: &Value) -> BTreeMap<i64, Tensors> {
    list(spec)
        .iter()
        .map(|entry| {
            let [slot, tensors] = list(entry) else {
                panic!("bad slot entry {entry}")
            };
            (i64_of(slot), tensors_in(tensors))
        })
        .collect()
}

/// A manifest of `aggregate.json`'s `manifests` table as round parameters.
pub(crate) fn round_params(manifest: &Value) -> RoundParams {
    let aggregator = match str_of(&manifest["aggregator"]) {
        "mean" => Aggregator::Mean,
        "median" => Aggregator::Median,
        other => panic!("unknown aggregator {other}"),
    };
    RoundParams {
        clip_milli: u32_of(&manifest["clip_milli"]),
        aggregator,
        outer_opt: OuterOpt::from_name(str_of(&manifest["outer_opt"])).unwrap(),
        outer_lr_milli: u32_of(&manifest["outer_lr_milli"]),
        outer_mu_milli: u32_of(&manifest["outer_mu_milli"]),
    }
}

/// Whether the expectation is a refusal.
pub(crate) fn is_refusal(expect: &Value) -> bool {
    expect.get("error").is_some()
}

/// Asserts that `error` is the refusal `expect` (same Python class, same message).
pub(crate) fn assert_refusal(error: TensorError, expect: &Value, context: &str) {
    assert_eq!(
        (error.python_exception(), error.to_string()),
        (
            Some(str_of(&expect["error"])),
            str_of(&expect["message"]).to_owned()
        ),
        "{context}"
    );
}

/// When `expect` is a refusal, asserts `got` is that refusal and returns `None`; otherwise
/// asserts `got` succeeded and returns its value.
pub(crate) fn outcome<T: std::fmt::Debug>(
    got: Result<T, TensorError>,
    expect: &Value,
    context: &str,
) -> Option<T> {
    if is_refusal(expect) {
        match got {
            Ok(value) => panic!("{context}: expected a refusal, got {value:?}"),
            Err(error) => assert_refusal(error, expect, context),
        }
        None
    } else {
        Some(got.unwrap_or_else(|e| panic!("{context}: refused with {e:?}")))
    }
}

/// Asserts a `f32` result: the exact bits, or any NaN where the vector says `"nan"`.
pub(crate) fn assert_f32(got: f32, expect: &Value, context: &str) {
    if expect == "nan" {
        assert!(got.is_nan(), "{context}: expected NaN, got {got}");
    } else {
        assert_eq!(got.to_bits(), f32_of(expect).to_bits(), "{context}");
    }
}

/// Asserts a `f64` result: the exact bits, or any NaN where the vector says `"nan"`.
pub(crate) fn assert_f64(got: f64, expect: &Value, context: &str) {
    if expect == "nan" {
        assert!(got.is_nan(), "{context}: expected NaN, got {got}");
    } else {
        assert_eq!(got.to_bits(), f64_of(expect).to_bits(), "{context}");
    }
}

/// Asserts a tensor set against `[[name, shape, [f32 bits or "nan", ...]], ...]`.
pub(crate) fn assert_tensors(got: &Tensors, expect: &Value, context: &str) {
    let expect = list(expect);
    assert_eq!(got.len(), expect.len(), "{context}: number of tensors");
    for ((name, tensor), entry) in got.iter().zip(expect) {
        let [want_name, shape, values] = list(entry) else {
            panic!("bad tensor spec {entry}")
        };
        assert_eq!(name, str_of(want_name), "{context}");
        let shape: Vec<u32> = list(shape).iter().map(u32_of).collect();
        assert_eq!(tensor.shape, shape, "{context}: shape of {name}");
        let values = list(values);
        assert_eq!(
            tensor.values.len(),
            values.len(),
            "{context}: values of {name}"
        );
        for (i, (&value, want)) in tensor.values.iter().zip(values).enumerate() {
            assert_f32(value, want, &format!("{context}: {name}[{i}]"));
        }
    }
}

/// The SHA-256 of `data` as lower-case hex.
pub(crate) fn sha256(data: &[u8]) -> String {
    hera_tensor::digest::content_hash(data)
}
