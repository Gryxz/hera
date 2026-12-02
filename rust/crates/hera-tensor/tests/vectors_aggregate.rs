//! `tests/vectors/dacp/aggregate.json`: the aggregation maths against the Python reference, bit
//! for bit as `f32` (a NaN result only as "is NaN").

// Helpers outside `#[test]` functions are marked `cfg(test)` so the workspace's test allowances
// (unwrap, expect, panic, indexing) apply to them, as in hera-gpu's tests.
#[cfg(test)]
mod common;

use common::{
    assert_f64, assert_tensors, cases, f64_of, list, load, name, outcome, round_params, slots_in,
    str_of, tensors_in, u32_of,
};
use hera_tensor::aggregate::{
    OuterOpt, aggregate_round, clip_factors, cosine, mean, median, norm, outer_step, scale, sub,
};
use hera_tensor::{TensorError, Tensors};
use serde_json::Value;

#[cfg(test)]
fn doc() -> Value {
    load("aggregate.json")
}

#[cfg(test)]
fn deltas_in(spec: &Value) -> Vec<Tensors> {
    list(spec).iter().map(tensors_in).collect()
}

#[test]
fn sub_vectors() {
    let doc = doc();
    for case in cases(&doc, "sub") {
        let context = name(case);
        let got = sub(&tensors_in(&case["after"]), &tensors_in(&case["before"]));
        if let Some(t) = outcome(got, &case["expect"], &context) {
            assert_tensors(&t, &case["expect"]["tensors"], &context);
        }
    }
}

#[test]
fn norm_vectors() {
    let doc = doc();
    for case in cases(&doc, "norm") {
        let context = name(case);
        if let Some(n) = outcome(
            norm(&tensors_in(&case["tensors"])),
            &case["expect"],
            &context,
        ) {
            assert_f64(n, &case["expect"]["f64"], &context);
        }
    }
}

#[test]
fn cosine_vectors() {
    let doc = doc();
    for case in cases(&doc, "cosine") {
        let context = name(case);
        let got = cosine(&tensors_in(&case["a"]), &tensors_in(&case["b"]));
        if let Some(c) = outcome(got, &case["expect"], &context) {
            assert_f64(c, &case["expect"]["f64"], &context);
        }
    }
}

#[test]
fn clip_factors_vectors() {
    let doc = doc();
    for case in cases(&doc, "clip_factors") {
        let norms: Vec<f64> = list(&case["norms"]).iter().map(f64_of).collect();
        let context = format!("clip_factors({norms:?}, {})", case["clip_milli"]);
        let got = clip_factors(&norms, u32_of(&case["clip_milli"]));
        if let Some(factors) = outcome(got, &case["expect"], &context) {
            let want = list(&case["expect"]["factors"]);
            assert_eq!(factors.len(), want.len(), "{context}");
            for (&f, w) in factors.iter().zip(want) {
                assert_f64(f, w, &context);
            }
        }
    }
}

#[test]
fn scale_vectors() {
    let doc = doc();
    for case in cases(&doc, "scale") {
        let context = name(case);
        let got = scale(&tensors_in(&case["tensors"]), f64_of(&case["f"]));
        if let Some(t) = outcome(got, &case["expect"], &context) {
            assert_tensors(&t, &case["expect"]["tensors"], &context);
        }
    }
}

#[test]
fn mean_vectors() {
    let doc = doc();
    for case in cases(&doc, "mean") {
        let context = name(case);
        if let Some(t) = outcome(mean(&deltas_in(&case["deltas"])), &case["expect"], &context) {
            assert_tensors(&t, &case["expect"]["tensors"], &context);
        }
    }
}

#[test]
fn median_vectors() {
    let doc = doc();
    for case in cases(&doc, "median") {
        let context = name(case);
        if let Some(t) = outcome(
            median(&deltas_in(&case["deltas"])),
            &case["expect"],
            &context,
        ) {
            assert_tensors(&t, &case["expect"]["tensors"], &context);
        }
    }
}

/// 64 or more deltas with a NaN in a column: Python's result depends on its merge sort, which
/// the crate does not port, so it refuses.
#[test]
fn median_long_nan_vectors() {
    let doc = doc();
    for case in cases(&doc, "median_long_nan") {
        let deltas = deltas_in(&case["deltas"]);
        assert!(deltas.len() >= 64, "{}", name(case));
        assert_eq!(
            median(&deltas),
            Err(TensorError::NanInLongSort),
            "{}",
            name(case)
        );
    }
}

#[test]
fn outer_step_vectors() {
    let doc = doc();
    for case in cases(&doc, "outer_step") {
        let context = name(case);
        let got = OuterOpt::from_name(str_of(&case["outer_opt"])).and_then(|opt| {
            outer_step(
                &tensors_in(&case["theta"]),
                &tensors_in(&case["velocity"]),
                &tensors_in(&case["delta_bar"]),
                opt,
                u32_of(&case["lr_milli"]),
                u32_of(&case["mu_milli"]),
            )
        });
        if let Some((theta, velocity)) = outcome(got, &case["expect"], &context) {
            assert_tensors(&theta, &case["expect"]["theta"], &context);
            assert_tensors(&velocity, &case["expect"]["velocity"], &context);
        }
    }
}

/// The expected `to_e6` numbers, or `None` when one does not fit `i64` (Rust then refuses the
/// round with the documented Rust-only refusal).
#[cfg(test)]
fn info_numbers(info: &Value, key: &str) -> Option<Vec<i64>> {
    list(&info[key])
        .iter()
        .map(|n| str_of(n).parse::<i64>().ok())
        .collect()
}

#[test]
fn aggregate_round_vectors() {
    let doc = doc();
    for case in cases(&doc, "aggregate_round") {
        let context = name(case);
        let got = aggregate_round(
            &tensors_in(&case["theta"]),
            &tensors_in(&case["velocity"]),
            &slots_in(&case["deltas_by_slot"]),
            &round_params(&doc["manifests"][str_of(&case["manifest"])]),
        );
        let expect = &case["expect"];
        let numbers = expect
            .get("info")
            .map(|info| ["norms_e6", "factors_e6", "cos_e6"].map(|key| info_numbers(info, key)));
        if let Some([Some(norms), Some(factors), Some(cos)]) = numbers {
            let (theta, velocity, info) = got.unwrap_or_else(|e| panic!("{context}: {e:?}"));
            assert_tensors(&theta, &expect["theta"], &context);
            assert_tensors(&velocity, &expect["velocity"], &context);
            assert_eq!(info.norms_e6, norms, "{context}");
            assert_eq!(info.factors_e6, factors, "{context}");
            assert_eq!(info.cos_e6, cos, "{context}");
        } else if numbers.is_some() {
            assert_eq!(got.map(|_| ()), Err(TensorError::E6OutOfRange), "{context}");
        } else {
            outcome(got, expect, &context);
        }
    }
}
