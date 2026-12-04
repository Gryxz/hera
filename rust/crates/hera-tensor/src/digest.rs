//! Content hashes, transfer slices and checkpoint bundles: the hashing rules of
//! `src/hera/dacp/checkpoints.py` and `src/hera/dhca/transfer.py`.

use std::collections::BTreeMap;
use std::fmt::Write as _;

use sha2::{Digest as _, Sha256};

use crate::TensorError;
use crate::tensorfile::{Tensors, layout_of};

/// The size of a transfer slice, 1 MiB (`protocol.SLICE_BYTES`); the last slice may be shorter.
pub const SLICE_BYTES: u64 = 1_048_576;

/// The largest slot of a checkpoint bundle (`checkpoints._MAX_SLOT`).
const MAX_SLOT: i64 = 7;

/// The content hash of `data`: its SHA-256 as 64 lower-case hex digits
/// (`hashlib.sha256(data).hexdigest()`).
#[must_use]
pub fn content_hash(data: &[u8]) -> String {
    Sha256::digest(data)
        .iter()
        .fold(String::with_capacity(64), |mut hex, byte| {
            // Writing to a String cannot fail.
            let _ = write!(hex, "{byte:02x}");
            hex
        })
}

/// Mirrors `transfer.slices`: `(offset, length)` of every slice of an object of `size` bytes, in
/// order. An iterator, so a large object needs no list.
#[must_use]
pub fn slices(size: u64) -> Slices {
    Slices { size, offset: 0 }
}

/// The number of slices of an object of `size` bytes (`len(transfer.slices(size))`).
#[must_use]
pub fn slice_count(size: u64) -> u64 {
    size.div_ceil(SLICE_BYTES)
}

/// The slices of an object, from [`slices`].
#[derive(Debug, Clone)]
pub struct Slices {
    size: u64,
    offset: u64,
}

impl Iterator for Slices {
    type Item = (u64, u64);

    fn next(&mut self) -> Option<(u64, u64)> {
        let left = self.size.checked_sub(self.offset).filter(|&n| n > 0)?;
        let slice = (self.offset, left.min(SLICE_BYTES));
        self.offset = self.offset.saturating_add(slice.1);
        Some(slice)
    }

    fn size_hint(&self) -> (usize, Option<usize>) {
        let left = slice_count(self.size.saturating_sub(self.offset));
        match usize::try_from(left) {
            Ok(n) => (n, Some(n)),
            Err(_) => (usize::MAX, None),
        }
    }
}

/// Mirrors `checkpoints.bundle_encode`: one tensor set holding every slot's deltas, each name
/// prefixed with `s<slot>/`.
///
/// # Errors
///
/// [`TensorError::SlotOutOfRange`] for a slot outside `0..=7`.
pub fn bundle_encode(deltas_by_slot: &BTreeMap<i64, Tensors>) -> Result<Tensors, TensorError> {
    let mut out = Tensors::new();
    for (slot, deltas) in deltas_by_slot {
        if !(0..=MAX_SLOT).contains(slot) {
            return Err(TensorError::SlotOutOfRange);
        }
        for (name, tensor) in deltas {
            out.insert(format!("s{slot}/{name}"), tensor.clone());
        }
    }
    Ok(out)
}

/// Mirrors `checkpoints.bundle_decode`: the deltas of each slot of a bundle.
///
/// A valid name fully matches `s(0|[1-9][0-9]*)/(.+)` with a slot up to 7. With slots up to 7,
/// that is `s`, one digit `0` to `7`, `/`, then at least one character other than a line feed
/// (`.` in Python's `re`).
///
/// # Errors
///
/// [`TensorError::BadBundleName`] for any other name.
pub fn bundle_decode(tensors: &Tensors) -> Result<BTreeMap<i64, Tensors>, TensorError> {
    let mut out: BTreeMap<i64, Tensors> = BTreeMap::new();
    for (full, tensor) in tensors {
        let (slot, name) = slot_prefix(full).ok_or(TensorError::BadBundleName)?;
        out.entry(slot)
            .or_default()
            .insert(name.to_owned(), tensor.clone());
    }
    Ok(out)
}

/// The slot and the rest of a bundle name, when the name has a valid slot prefix.
fn slot_prefix(full: &str) -> Option<(i64, &str)> {
    let rest = full.strip_prefix('s')?;
    let (digit, rest) = rest.split_at_checked(1)?;
    let slot = i64::from(digit.parse::<u8>().ok()?);
    let name = rest.strip_prefix('/')?;
    let valid = (0..=MAX_SLOT).contains(&slot) && !name.is_empty() && !name.contains('\n');
    valid.then_some((slot, name))
}

/// Mirrors the per-file rule of `checkpoints._genesis_ok`: whether `raw` equals
/// `encode(zeros_like(layout(raw)), salt)` for its own salt.
///
/// A file that passes `layout` already has the canonical header for its layout and salt and 4
/// body bytes per element, so it is that zero file exactly when every body byte is zero (every
/// value is `+0.0`).
///
/// # Errors
///
/// What [`crate::layout`] refuses.
pub fn is_zero_file(raw: &[u8]) -> Result<bool, TensorError> {
    Ok(layout_of(raw)?.body.iter().all(|&b| b == 0))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::tensorfile::{Tensor, encode};

    #[test]
    fn known_hashes() {
        assert_eq!(
            content_hash(b"abc"),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        );
        assert_eq!(content_hash(b"").len(), 64);
    }

    #[test]
    fn slice_offsets() {
        assert_eq!(slices(0).count(), 0);
        assert_eq!(slices(1).collect::<Vec<_>>(), [(0, 1)]);
        let s = SLICE_BYTES;
        assert_eq!(
            slices(2 * s + 5).collect::<Vec<_>>(),
            [(0, s), (s, s), (2 * s, 5)]
        );
        assert_eq!(slices(3 * s).count(), 3);
        assert_eq!(slice_count(3 * s + 1), 4);
    }

    #[test]
    fn bundle_names() {
        let one = Tensor {
            shape: vec![1],
            values: vec![1.0],
        };
        let deltas = BTreeMap::from([(7, Tensors::from([("a".to_owned(), one.clone())]))]);
        let bundle = bundle_encode(&deltas).unwrap();
        assert!(bundle.contains_key("s7/a"));
        assert_eq!(bundle_decode(&bundle).unwrap(), deltas);
        let bad = BTreeMap::from([(8, Tensors::new())]);
        assert_eq!(bundle_encode(&bad), Err(TensorError::SlotOutOfRange));
        for name in ["s8/a", "s01/a", "s1", "s1/", "1/a", "s10/a", "s1/a\nb"] {
            let tensors = Tensors::from([(name.to_owned(), one.clone())]);
            assert_eq!(
                bundle_decode(&tensors),
                Err(TensorError::BadBundleName),
                "{name:?}"
            );
        }
        let nested = Tensors::from([("s3/a/b".to_owned(), one)]);
        assert!(bundle_decode(&nested).unwrap()[&3].contains_key("a/b"));
    }

    #[test]
    fn zero_files() {
        let zero = Tensors::from([(
            "a".to_owned(),
            Tensor {
                shape: vec![2],
                values: vec![0.0; 2],
            },
        )]);
        assert_eq!(is_zero_file(&encode(&zero, 5).unwrap()), Ok(true));
        let negative = Tensors::from([(
            "a".to_owned(),
            Tensor {
                shape: vec![1],
                values: vec![-0.0],
            },
        )]);
        assert_eq!(is_zero_file(&encode(&negative, 0).unwrap()), Ok(false));
    }
}
