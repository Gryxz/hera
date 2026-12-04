//! The float operations of `CPython` 3.13 that the aggregation relies on, ported exactly.
//!
//! The aggregation is compared with Python bit for bit, so where Python rounds, sums or sorts in a
//! particular way, this module does the same: `struct.pack("<f")` (`fl32`), `round` (`to_e6`),
//! `math.fsum`, `sorted` and `statistics.median`.

use std::cmp::Ordering;

use crate::TensorError;

/// Lists shorter than this are sorted by `CPython` with one natural run extended by binary
/// insertion (`MAX_MINRUN` in `Objects/listobject.c`); longer ones are merge sorted.
const MAX_MINRUN: usize = 64;

/// The smallest `f64` that is too large for `i64` (2^63).
const I64_LIMIT: f64 = 9_223_372_036_854_775_808.0;

/// Mirrors `aggregate.fl32`: `x` rounded to the nearest `f32`, ties to even, as
/// `struct.pack("<f", x)` does.
///
/// An infinity stays an infinity. A NaN keeps its sign and the top 23 bits of its payload and
/// becomes quiet, which is what the C cast `(float)x` in `CPython` 3.13 gives on x86-64 and
/// `AArch64`; doing it with bit operations keeps the result independent of how the compiler
/// treats NaN casts.
///
/// # Errors
///
/// [`TensorError::F32Overflow`] for a finite `x` that rounds to infinity, as Python refuses it.
pub fn fl32(x: f64) -> Result<f32, TensorError> {
    if x.is_nan() {
        return Ok(nan_to_f32(x));
    }
    let y = round_to_f32(x);
    if y.is_infinite() && x.is_finite() {
        return Err(TensorError::F32Overflow);
    }
    Ok(y)
}

/// IEEE 754 conversion of a non-NaN `f64` to `f32`, rounding to nearest, ties to even.
#[allow(
    clippy::cast_possible_truncation,
    reason = "the narrowing rounding is the purpose; fl32 checks the overflow"
)]
fn round_to_f32(x: f64) -> f32 {
    x as f32
}

/// The `f32` NaN that x86-64 and `AArch64` make from an `f64` NaN: same sign, quiet bit set, and the
/// top 23 fraction bits.
fn nan_to_f32(x: f64) -> f32 {
    let bits = x.to_bits();
    let sign = u32::from(bits >> 63 == 1) << 31;
    let fraction = u32::try_from((bits >> 29) & 0x007f_ffff).unwrap_or(0);
    f32::from_bits(sign | 0x7fc0_0000 | fraction)
}

/// Mirrors `aggregate.to_e6`: `round(x * 1_000_000)`, rounding half to even.
///
/// # Errors
///
/// [`TensorError::InfinityToInteger`] for an infinite product and [`TensorError::NanToInteger`]
/// for a NaN, as Python refuses them; [`TensorError::E6OutOfRange`] (Rust only) for a finite
/// result outside the `i64` range, where Python returns an integer of any size.
pub fn to_e6(x: f64) -> Result<i64, TensorError> {
    let rounded = (x * 1_000_000.0).round_ties_even();
    if rounded.is_infinite() {
        return Err(TensorError::InfinityToInteger);
    }
    if rounded.is_nan() {
        return Err(TensorError::NanToInteger);
    }
    if !(-I64_LIMIT..I64_LIMIT).contains(&rounded) {
        return Err(TensorError::E6OutOfRange);
    }
    Ok(integral_to_i64(rounded))
}

/// An integral `f64` already known to lie in the `i64` range, as `i64`.
#[allow(
    clippy::cast_possible_truncation,
    reason = "to_e6 checks the range and the value is integral"
)]
fn integral_to_i64(x: f64) -> i64 {
    x as i64
}

/// Port of `math.fsum` (`CPython` 3.13, `Modules/mathmodule.c`, `math_fsum`): the correctly
/// rounded sum, by Shewchuk's exact partial sums.
///
/// Takes any sequence of values, as Python does. An infinity or a NaN among the values gives
/// their plain sum, as in Python. The sum of no values, or of zeros, is `+0.0`.
///
/// # Errors
///
/// [`TensorError::FsumOverflow`] for finite values whose running sum overflows;
/// [`TensorError::FsumInfMinusInf`] for both infinities among the values.
pub fn fsum(values: impl IntoIterator<Item = f64>) -> Result<f64, TensorError> {
    let mut partials: Vec<f64> = Vec::new();
    let mut special_sum = 0.0;
    let mut inf_sum = 0.0;
    for value in values {
        let high = add_to_partials(&mut partials, value);
        if high == 0.0 {
            continue;
        }
        if high.is_finite() {
            partials.push(high);
            continue;
        }
        // A non-finite sum comes from overflow, or from an infinity or a NaN among the values.
        if value.is_finite() {
            return Err(TensorError::FsumOverflow);
        }
        if value.is_infinite() {
            inf_sum += value;
        }
        special_sum += value;
        partials.clear();
    }
    if special_sum != 0.0 {
        if inf_sum.is_nan() {
            return Err(TensorError::FsumInfMinusInf);
        }
        return Ok(special_sum);
    }
    Ok(round_partials(&partials))
}

/// The inner loop of `math_fsum`: adds `x` to the partials exactly. Each partial is replaced by
/// the low part of its sum with the running value (and dropped when that is zero); the high part
/// that is left over is returned.
fn add_to_partials(partials: &mut Vec<f64>, mut x: f64) -> f64 {
    partials.retain_mut(|partial| {
        let (larger, smaller) = if x.abs() < partial.abs() {
            (*partial, x)
        } else {
            (x, *partial)
        };
        let high = larger + smaller;
        let low = smaller - (high - larger);
        x = high;
        *partial = low;
        low != 0.0
    });
    x
}

/// The end of `math_fsum`: adds the partials from the largest down while the sum stays exact,
/// then corrects the last bit so that ties round to even across several partials.
#[allow(
    clippy::float_cmp,
    reason = "the exactness test of math_fsum compares exactly"
)]
fn round_partials(partials: &[f64]) -> f64 {
    let mut rest = partials.iter().rev().copied();
    let Some(mut high) = rest.next() else {
        return 0.0;
    };
    while let Some(y) = rest.next() {
        let x = high;
        high = x + y;
        let low = y - (high - x);
        if low == 0.0 {
            continue;
        }
        let below = rest.next().unwrap_or(0.0);
        if (low < 0.0 && below < 0.0) || (low > 0.0 && below > 0.0) {
            let twice = low * 2.0;
            let rounded = high + twice;
            if twice == rounded - high {
                high = rounded;
            }
        }
        break;
    }
    high
}

/// `sorted(xs)` for a list of Python floats, as `CPython` 3.13 sorts it.
///
/// A NaN compares false both ways, so where NaNs sit after a sort depends on the algorithm.
/// Below 64 elements this ports the method of `CPython` exactly (one natural run from
/// `count_run`, extended by `binarysort`). For 64 or more elements without a NaN it uses a
/// stable sort, which gives the same result.
///
/// # Errors
///
/// [`TensorError::NanInLongSort`] (Rust only) for 64 or more elements that include a NaN, rather
/// than port the merge sort of `CPython`.
pub fn sorted_floats(xs: &[f64]) -> Result<Vec<f64>, TensorError> {
    let mut out = xs.to_vec();
    if out.len() < 2 {
        return Ok(out);
    }
    if out.len() < MAX_MINRUN {
        let run = count_run(&mut out);
        binarysort(&mut out, run);
    } else if out.iter().any(|x| x.is_nan()) {
        return Err(TensorError::NanInLongSort);
    } else {
        // Without NaN `partial_cmp` always answers; equal values (0.0 and -0.0) keep their order.
        out.sort_by(|a, b| a.partial_cmp(b).unwrap_or(Ordering::Equal));
    }
    Ok(out)
}

/// Port of `count_run` (`CPython` 3.13, `Objects/listobject.c`): the length of the natural run at
/// the start of `a`, which is made ascending in place. `a` has at least two elements.
///
/// The run is either non-descending, or descending where equal neighbours also count. A
/// descending run is reversed; each group of equal neighbours in it is reversed first, so the
/// group keeps its order (the sort is stable). A descending run that turns out to start with
/// equal elements is treated the same way. The run then grows by any non-descending suffix.
fn count_run(a: &mut [f64]) -> usize {
    let len = a.len();
    let ascending = ascending_end(a, 1);
    if ascending == len {
        return len;
    }
    // Here a[ascending] < a[ascending - 1].
    if ascending > 1 {
        if first_less_than_last(a.get(..ascending)) {
            return ascending;
        }
        // All of a[..ascending] compare equal: they open a descending run as one group.
        reverse(a, 0, ascending);
    }
    let mut group_start = ascending;
    let mut end = len;
    for n in (ascending..len).skip(1) {
        if next_smaller(a, n) {
            reverse(a, group_start, n);
            group_start = n;
        } else if next_larger(a, n) {
            end = n;
            break;
        }
    }
    reverse(a, group_start, end);
    reverse(a, 0, end);
    ascending_end(a, end)
}

/// Port of `binarysort` (`CPython` 3.13, `Objects/listobject.c`): a stable binary insertion sort of
/// `a`, whose first `sorted` elements are already in order.
fn binarysort(a: &mut [f64], sorted: usize) {
    for end in sorted.max(1)..a.len() {
        let Some((&pivot, run)) = a.get(..=end).and_then(<[f64]>::split_last) else {
            return;
        };
        let at = insertion_point(run, pivot);
        if let Some(moved) = a.get_mut(at..=end) {
            moved.rotate_right(1);
        }
    }
}

/// The binary search of `binarysort`: the index after every element of `run` that `pivot` is not
/// less than. It probes the same midpoints as `CPython`, which matters when `run` holds a NaN.
fn insertion_point(run: &[f64], pivot: f64) -> usize {
    let (mut low, mut high) = (0, run.len());
    while low < high {
        let middle = low.midpoint(high);
        if run.get(middle).is_some_and(|&x| pivot < x) {
            high = middle;
        } else {
            low = middle.saturating_add(1);
        }
    }
    low
}

/// The first index `n >= from` with `a[n] < a[n - 1]`, or `a.len()`.
fn ascending_end(a: &[f64], from: usize) -> usize {
    (from..a.len())
        .find(|&n| next_smaller(a, n))
        .unwrap_or(a.len())
}

/// `IF_NEXT_SMALLER` of `count_run`: `a[n] < a[n - 1]`.
fn next_smaller(a: &[f64], n: usize) -> bool {
    neighbours(a, n).is_some_and(|(before, at)| at < before)
}

/// `IF_NEXT_LARGER` of `count_run`: `a[n - 1] < a[n]`.
fn next_larger(a: &[f64], n: usize) -> bool {
    neighbours(a, n).is_some_and(|(before, at)| before < at)
}

/// `(a[n - 1], a[n])`.
fn neighbours(a: &[f64], n: usize) -> Option<(f64, f64)> {
    let before = *a.get(n.checked_sub(1)?)?;
    let at = *a.get(n)?;
    Some((before, at))
}

/// `run[0] < run[-1]`.
fn first_less_than_last(run: Option<&[f64]>) -> bool {
    matches!(run, Some([first, .., last]) if first < last)
}

/// Reverses `a[start..end]` in place.
fn reverse(a: &mut [f64], start: usize, end: usize) {
    if let Some(part) = a.get_mut(start..end) {
        part.reverse();
    }
}

/// Mirrors `statistics.median` on floats (and the identical expression in `aggregate.median`):
/// the middle value of the sorted list, or the mean of the two middle values.
///
/// # Errors
///
/// [`TensorError::NoMedian`] for an empty list, and what [`sorted_floats`] refuses.
pub fn median_f64(xs: &[f64]) -> Result<f64, TensorError> {
    let sorted = sorted_floats(xs)?;
    let middle = sorted.len() / 2;
    let upper = *sorted.get(middle).ok_or(TensorError::NoMedian)?;
    if sorted.len() % 2 == 1 {
        return Ok(upper);
    }
    let lower = middle
        .checked_sub(1)
        .and_then(|i| sorted.get(i))
        .ok_or(TensorError::NoMedian)?;
    Ok((lower + upper) / 2.0)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn bits(x: f64) -> u64 {
        x.to_bits()
    }

    #[test]
    fn fl32_rounds_to_nearest_even() {
        let f32_bits = |x: f64| fl32(x).unwrap().to_bits();
        assert_eq!(f32_bits(0.1), 0.1_f32.to_bits());
        assert_eq!(f32_bits(1.0 + 2f64.powi(-24)), 1f32.to_bits());
        assert_eq!(
            f32_bits(1.0 + 3.0 * 2f64.powi(-24)),
            (1.0 + 2f32.powi(-22)).to_bits()
        );
    }

    #[test]
    fn fl32_refuses_finite_overflow_only() {
        assert_eq!(fl32(1e39), Err(TensorError::F32Overflow));
        assert_eq!(fl32(f64::INFINITY), Ok(f32::INFINITY));
        assert_eq!(fl32(f64::from(f32::MAX)), Ok(f32::MAX));
    }

    #[test]
    fn fl32_quiets_nan_and_keeps_payload_top() {
        let snan = f64::from_bits(0x7ff0_0000_e000_0000);
        assert_eq!(fl32(snan).unwrap().to_bits(), 0x7fc0_0007);
        let negative = f64::from_bits(0xfff0_0000_0000_0001);
        assert_eq!(fl32(negative).unwrap().to_bits(), 0xffc0_0000);
    }

    #[test]
    fn to_e6_rounds_half_to_even() {
        assert_eq!(to_e6(0.5e-6), Ok(0));
        assert_eq!(to_e6(1.5e-6), Ok(2));
        assert_eq!(to_e6(-1.0), Ok(-1_000_000));
    }

    #[test]
    fn to_e6_refusals() {
        assert_eq!(to_e6(f64::NAN), Err(TensorError::NanToInteger));
        assert_eq!(
            to_e6(f64::NEG_INFINITY),
            Err(TensorError::InfinityToInteger)
        );
        assert_eq!(to_e6(1e300), Err(TensorError::E6OutOfRange));
        assert_eq!(to_e6(1e303), Err(TensorError::InfinityToInteger));
    }

    #[test]
    fn fsum_is_exact() {
        assert_eq!(fsum([0.1; 10]), Ok(1.0));
        assert_eq!(fsum([1e100, 1.0, -1e100, 1e-100]), Ok(1.0));
        assert_eq!(bits(fsum([-0.0]).unwrap()), 0);
        assert_eq!(fsum([]), Ok(0.0));
    }

    #[test]
    fn fsum_specials() {
        assert_eq!(fsum([f64::INFINITY, 1.0]), Ok(f64::INFINITY));
        assert_eq!(
            fsum([f64::INFINITY, f64::NEG_INFINITY]),
            Err(TensorError::FsumInfMinusInf)
        );
        assert!(fsum([f64::NAN, 1.0]).unwrap().is_nan());
        assert_eq!(fsum([1e308, 1e308]), Err(TensorError::FsumOverflow));
    }

    #[test]
    fn short_sort_matches_ordinary_sort_without_nan() {
        let xs = [3.0, -1.0, 2.0, 2.0, -0.0, 0.0, 7.5, -4.0];
        let mut expected = xs.to_vec();
        expected.sort_by(|a, b| a.partial_cmp(b).unwrap());
        let got = sorted_floats(&xs).unwrap();
        assert_eq!(
            got.iter().map(|x| x.to_bits()).collect::<Vec<_>>(),
            expected.iter().map(|x| x.to_bits()).collect::<Vec<_>>()
        );
    }

    #[test]
    fn sort_is_stable_for_signed_zeros() {
        let got = sorted_floats(&[0.0, -0.0, 0.0, -0.0]).unwrap();
        let signs: Vec<bool> = got.iter().map(|x| x.is_sign_negative()).collect();
        assert_eq!(signs, [false, true, false, true]);
        let descending = sorted_floats(&[1.0, 0.0, -0.0, -1.0]).unwrap();
        let signs: Vec<bool> = descending.iter().map(|x| x.is_sign_negative()).collect();
        assert_eq!(signs, [true, false, true, false]);
    }

    #[test]
    fn long_sort_refuses_nan_only() {
        let mut xs: Vec<f64> = (0..70).map(f64::from).rev().collect();
        assert_eq!(sorted_floats(&xs).unwrap()[0].to_bits(), 0);
        xs[10] = f64::NAN;
        assert_eq!(sorted_floats(&xs), Err(TensorError::NanInLongSort));
    }

    #[test]
    fn median_odd_even_empty() {
        assert_eq!(median_f64(&[3.0, 1.0, 2.0]), Ok(2.0));
        assert_eq!(median_f64(&[4.0, 1.0, 2.0, 3.0]), Ok(2.5));
        assert_eq!(median_f64(&[]), Err(TensorError::NoMedian));
    }
}
