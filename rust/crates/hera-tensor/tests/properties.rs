//! Property tests: the codecs round-trip and never panic, `fsum` ignores order, and the sort
//! port agrees with a stable sort when there is no NaN.

use std::cmp::Ordering;

use hera_tensor::float::{fsum, sorted_floats};
use hera_tensor::{
    Example, Tensor, Tensors, TokenSets, decode, decode_tokens, encode, encode_tokens,
};
use proptest::prelude::*;

// Helpers outside `#[test]` functions are marked `cfg(test)` so the workspace's test allowances
// (unwrap, expect, panic, indexing) apply to them, as in hera-gpu's tests.

/// A tensor with a valid name, 1 or 2 dimensions of 1 to 4, and arbitrary bits (NaN payloads,
/// signalling NaNs, infinities and subnormals included).
#[cfg(test)]
fn tensor() -> impl Strategy<Value = (String, Tensor)> {
    let name = "[a-z0-9_./-]{1,12}";
    let shape = prop::collection::vec(1u32..=4, 1..=2);
    (name, shape).prop_flat_map(|(name, shape)| {
        let count = shape.iter().product::<u32>() as usize;
        prop::collection::vec(any::<u32>(), count).prop_map(move |bits| {
            let values = bits.into_iter().map(f32::from_bits).collect();
            (
                name.clone(),
                Tensor {
                    shape: shape.clone(),
                    values,
                },
            )
        })
    })
}

#[cfg(test)]
fn tensors() -> impl Strategy<Value = Tensors> {
    prop::collection::vec(tensor(), 0..6).prop_map(|list| list.into_iter().collect())
}

#[cfg(test)]
fn token_sets() -> impl Strategy<Value = TokenSets> {
    let example = (any::<u16>(), prop::collection::vec(any::<u32>(), 1..5));
    let set = prop::collection::vec(example, 0..4);
    prop::collection::btree_map(
        prop::sample::select(&hera_tensor::tokens::SETS[..]),
        set,
        0..5,
    )
    .prop_map(|sets| {
        sets.into_iter()
            .map(|(name, examples)| {
                // Ids ascend strictly: the position times 3.
                let examples = (0u32..)
                    .zip(examples)
                    .map(|(i, (label, tokens))| Example {
                        id: i * 3,
                        label,
                        tokens,
                    })
                    .collect();
                (name.to_owned(), examples)
            })
            .collect()
    })
}

#[cfg(test)]
fn bits(tensors: &Tensors) -> Vec<(String, Vec<u32>, Vec<u32>)> {
    tensors
        .iter()
        .map(|(n, t)| {
            (
                n.clone(),
                t.shape.clone(),
                t.values.iter().map(|v| v.to_bits()).collect(),
            )
        })
        .collect()
}

/// A valid file with a few bytes overwritten, inserted or removed.
#[cfg(test)]
fn mutated(file: Vec<u8>) -> impl Strategy<Value = Vec<u8>> {
    let len = file.len();
    let edits = prop::collection::vec((0..=len, any::<u8>(), 0u8..3), 1..4);
    edits.prop_map(move |edits| {
        let mut out = file.clone();
        for (at, byte, kind) in edits {
            let at = at.min(out.len());
            match kind {
                0 if at < out.len() => out[at] = byte,
                1 => out.insert(at, byte),
                _ if at < out.len() => {
                    out.remove(at);
                }
                _ => {}
            }
        }
        out
    })
}

proptest! {
    #[test]
    fn tensor_files_round_trip_bit_for_bit(tensors in tensors(), salt in 0u16..=4095) {
        let data = encode(&tensors, salt).unwrap();
        let (back, got_salt) = decode(&data).unwrap();
        prop_assert_eq!(got_salt, salt);
        prop_assert_eq!(bits(&back), bits(&tensors));
    }

    #[test]
    fn token_files_round_trip(sets in token_sets(), salt in 0u16..=4095) {
        let data = encode_tokens(&sets, salt).unwrap();
        prop_assert_eq!(decode_tokens(&data).unwrap(), (sets, salt));
    }

    #[test]
    fn decoders_never_panic_on_arbitrary_bytes(data in prop::collection::vec(any::<u8>(), 0..256)) {
        let _ = decode(&data);
        let _ = decode_tokens(&data);
    }

    /// Whatever `decode` accepts is canonical: encoding it again gives the same bytes.
    #[test]
    fn decode_accepts_only_canonical_files(
        data in tensors().prop_flat_map(|t| mutated(encode(&t, 0).unwrap()))
    ) {
        if let Ok((tensors, salt)) = decode(&data) {
            prop_assert_eq!(encode(&tensors, salt).unwrap(), data);
        }
    }

    #[test]
    fn decode_tokens_accepts_only_canonical_files(
        data in token_sets().prop_flat_map(|s| mutated(encode_tokens(&s, 0).unwrap()))
    ) {
        if let Ok((sets, salt)) = decode_tokens(&data) {
            prop_assert_eq!(encode_tokens(&sets, salt).unwrap(), data);
        }
    }

    /// Values `m * 2**e` are exact, so their correctly rounded sum does not depend on the order.
    #[test]
    fn fsum_ignores_order(
        (values, shuffled) in prop::collection::vec((-(1i32 << 30)..(1 << 30), -40i32..40), 0..40)
            .prop_map(|pairs| pairs.into_iter().map(|(m, e)| f64::from(m) * 2f64.powi(e)).collect::<Vec<_>>())
            .prop_flat_map(|values| (Just(values.clone()), Just(values).prop_shuffle()))
    ) {
        let a = fsum(values.iter().copied()).unwrap();
        let b = fsum(shuffled.iter().copied()).unwrap();
        prop_assert_eq!(a.to_bits(), b.to_bits());
    }

    /// Without NaN, CPython's method and a stable sort agree, signed zeros included.
    #[test]
    fn sort_without_nan_is_a_stable_sort(
        xs in prop::collection::vec(prop::sample::select(vec![-0.0, 0.0, 1.0, -2.5, 3.0, f64::INFINITY]), 0..100)
    ) {
        let mut want = xs.clone();
        want.sort_by(|a, b| a.partial_cmp(b).unwrap_or(Ordering::Equal));
        let got = sorted_floats(&xs).unwrap();
        prop_assert_eq!(
            got.iter().map(|x| x.to_bits()).collect::<Vec<_>>(),
            want.iter().map(|x| x.to_bits()).collect::<Vec<_>>()
        );
    }
}
