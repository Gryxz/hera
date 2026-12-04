//! `tests/vectors/dacp/digests.json`: content hashes, transfer slices, checkpoint bundles, the
//! arithmetic half of `checkpoints.recompute` and the zero-file rule of `_genesis_ok`.

// Helpers outside `#[test]` functions are marked `cfg(test)` so the workspace's test allowances
// (unwrap, expect, panic, indexing) apply to them, as in hera-gpu's tests.
#[cfg(test)]
mod common;

use common::{
    assert_tensors, cases, hex, i64_of, list, load, name, outcome, round_params, sha256, slots_in,
    str_of, tensors_in, u16_of, u64_of,
};
use hera_tensor::aggregate::aggregate_round;
use hera_tensor::digest::{
    SLICE_BYTES, bundle_decode, bundle_encode, content_hash, is_zero_file, slice_count, slices,
};
use hera_tensor::encode;
use serde_json::Value;

#[cfg(test)]
fn doc() -> Value {
    load("digests.json")
}

/// The test pattern of the generator: byte `i` is `i % 251`.
#[cfg(test)]
fn pattern(n: u64) -> Vec<u8> {
    (0..n).map(|i| u8::try_from(i % 251).unwrap()).collect()
}

#[test]
fn constants() {
    assert_eq!(SLICE_BYTES, u64_of(&doc()["constants"]["SLICE_BYTES"]));
}

#[test]
fn content_hash_vectors() {
    let doc = doc();
    for case in cases(&doc, "content_hash") {
        let data = hex(str_of(&case["data"]));
        assert_eq!(content_hash(&data), str_of(&case["sha256"]));
    }
}

#[test]
fn slice_vectors() {
    let doc = doc();
    for case in cases(&doc, "slices") {
        let size = u64_of(&case["size"]);
        if let Some(expect) = case.get("expect") {
            let want: Vec<(u64, u64)> = list(expect)
                .iter()
                .map(|s| (u64_of(&s[0]), u64_of(&s[1])))
                .collect();
            assert_eq!(slices(size).collect::<Vec<_>>(), want, "size {size}");
            assert_eq!(slice_count(size), want.len() as u64, "size {size}");
        } else {
            // 10 GiB: counted and walked without building a list.
            let count = u64_of(&case["expect_count"]);
            assert_eq!(slice_count(size), count, "size {size}");
            assert_eq!(slices(size).count() as u64, count, "size {size}");
            let last = &case["expect_last"];
            let want = (u64_of(&last[0]), u64_of(&last[1]));
            assert_eq!(slices(size).last(), Some(want), "size {size}");
        }
    }
}

#[test]
fn slice_digest_vectors() {
    let doc = doc();
    for case in cases(&doc, "slice_digests") {
        let n = u64_of(&case["pattern_len"]);
        let data = pattern(n);
        let got: Vec<String> = slices(n)
            .map(|(offset, length)| {
                let start = usize::try_from(offset).unwrap();
                let end = start + usize::try_from(length).unwrap();
                content_hash(&data[start..end])
            })
            .collect();
        let want: Vec<&str> = list(&case["expect"]).iter().map(str_of).collect();
        assert_eq!(got, want, "pattern of {n} bytes");
    }
}

#[test]
fn bundle_encode_vectors() {
    let doc = doc();
    for case in cases(&doc, "bundle_encode") {
        let context = name(case);
        let got = bundle_encode(&slots_in(&case["deltas_by_slot"]));
        if let Some(bundle) = outcome(got, &case["expect"], &context) {
            assert_tensors(&bundle, &case["expect"]["tensors"], &context);
            let file = encode(&bundle, 0).unwrap();
            assert_eq!(
                sha256(&file),
                str_of(&case["expect"]["file_sha256"]),
                "{context}"
            );
        }
    }
}

#[test]
fn bundle_decode_vectors() {
    let doc = doc();
    for case in cases(&doc, "bundle_decode") {
        let context = name(case);
        let got = bundle_decode(&tensors_in(&case["tensors"]));
        if let Some(slots) = outcome(got, &case["expect"], &context) {
            let want = list(&case["expect"]["slots"]);
            assert_eq!(slots.len(), want.len(), "{context}");
            for ((slot, tensors), entry) in slots.iter().zip(want) {
                assert_eq!(*slot, i64_of(&entry[0]), "{context}");
                assert_tensors(tensors, &entry[1], &context);
            }
        }
    }
}

#[test]
fn recompute_vectors() {
    let doc = doc();
    for case in cases(&doc, "recompute") {
        let context = str_of(&case["manifest"]);
        let (theta, velocity, _) = aggregate_round(
            &tensors_in(&case["theta"]),
            &tensors_in(&case["velocity"]),
            &slots_in(&case["deltas_by_slot"]),
            &round_params(&load("aggregate.json")["manifests"][context]),
        )
        .unwrap();
        let state = encode(&theta, u16_of(&case["state_salt"])).unwrap();
        let momentum = encode(&velocity, u16_of(&case["momentum_salt"])).unwrap();
        assert_eq!(
            content_hash(&state),
            str_of(&case["expect"]["state"]),
            "{context}"
        );
        assert_eq!(
            content_hash(&momentum),
            str_of(&case["expect"]["momentum"]),
            "{context}"
        );
    }
}

#[test]
fn zero_file_vectors() {
    let doc = doc();
    for case in cases(&doc, "zero_file") {
        let context = name(case);
        let got = is_zero_file(&hex(str_of(&case["file"])));
        if let Some(zero) = outcome(got, &case["expect"], &context) {
            assert_eq!(Some(zero), case["expect"]["zero"].as_bool(), "{context}");
        }
    }
}
