//! Aggregation maths. Port of `src/hera/dacp/aggregate.py`.
//!
//! Python computes in `f64` and rounds to `f32` after every step (`_f32`). This module does the
//! arithmetic in `f64` in the same order and rounds at the same points with [`fl32`], so the
//! results are equal bit for bit (a NaN result may differ in sign and payload, as it does between
//! CPUs in Python). There is no fused multiply-add and no reordering: sums run left to right, or
//! through [`fsum`] where Python uses `math.fsum`.

use std::collections::BTreeMap;

use crate::TensorError;
use crate::float::{fl32, fsum, median_f64, to_e6};
use crate::tensorfile::{Tensor, Tensors, flat};

/// The outer optimiser of a round.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum OuterOpt {
    /// Plain step: `theta + lr * delta`.
    Sgd,
    /// Nesterov momentum.
    Nesterov,
}

impl OuterOpt {
    /// The optimiser named `name`: `"sgd"` or `"nesterov"`.
    ///
    /// # Errors
    ///
    /// [`TensorError::UnknownOuterOptimiser`] for any other name (`outer_step`'s refusal).
    pub fn from_name(name: &str) -> Result<Self, TensorError> {
        match name {
            "sgd" => Ok(OuterOpt::Sgd),
            "nesterov" => Ok(OuterOpt::Nesterov),
            _ => Err(TensorError::UnknownOuterOptimiser),
        }
    }
}

/// How a round combines the clipped deltas.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Aggregator {
    /// [`mean`].
    Mean,
    /// [`median`]. Python's `aggregate_round` uses the median for any name other than `"mean"`;
    /// manifests allow only `"mean"` and `"median"`.
    Median,
}

/// The manifest fields `aggregate_round` reads.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct RoundParams {
    /// Clip threshold as a multiple of the median norm, in thousandths; 0 turns clipping off.
    pub clip_milli: u32,
    /// How the clipped deltas are combined.
    pub aggregator: Aggregator,
    /// The outer optimiser.
    pub outer_opt: OuterOpt,
    /// Outer learning rate, in thousandths.
    pub outer_lr_milli: u32,
    /// Outer momentum, in thousandths.
    pub outer_mu_milli: u32,
}

/// The numbers `aggregate_round` reports, each as `to_e6` of the value, in slot order.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RoundInfo {
    /// Norm of each delta.
    pub norms_e6: Vec<i64>,
    /// Clip factor of each delta.
    pub factors_e6: Vec<i64>,
    /// Cosine of each clipped delta with the aggregated delta.
    pub cos_e6: Vec<i64>,
}

/// Mirrors `_same`: refuses ("tensor layouts differ") unless every set has the same names and
/// shapes as the first.
fn same_layout(sets: &[&Tensors]) -> Result<(), TensorError> {
    let Some((first, others)) = sets.split_first() else {
        return Ok(());
    };
    let shapes = |t: &Tensors| -> Vec<(String, Vec<u32>)> {
        t.iter()
            .map(|(n, t)| (n.clone(), t.shape.clone()))
            .collect()
    };
    let expected = shapes(first);
    if others.iter().all(|t| shapes(t) == expected) {
        Ok(())
    } else {
        Err(TensorError::LayoutsDiffer)
    }
}

/// Mirrors `_f32`: each value rounded to `f32` with [`fl32`], refusing on the first overflow.
fn f32_values(values: impl Iterator<Item = f64>) -> Result<Vec<f32>, TensorError> {
    values.map(fl32).collect()
}

/// Builds a tensor set with the names and shapes of `like`, computing each tensor's values with
/// `values` in name order (the order of Python's dict comprehensions and loops).
fn map_tensors(
    like: &Tensors,
    mut values: impl FnMut(&String, &Tensor) -> Result<Vec<f32>, TensorError>,
) -> Result<Tensors, TensorError> {
    let mut out = Tensors::new();
    for (name, tensor) in like {
        let shape = tensor.shape.clone();
        out.insert(
            name.clone(),
            Tensor {
                shape,
                values: values(name, tensor)?,
            },
        );
    }
    Ok(out)
}

/// The values of the tensor `name` in `set`, as `f64`; empty if there is none (never the case
/// after [`same_layout`]).
fn values_of<'a>(set: &'a Tensors, name: &str) -> impl Iterator<Item = f64> + 'a {
    set.get(name)
        .into_iter()
        .flat_map(|t| t.values.iter().map(|&x| f64::from(x)))
}

/// Mirrors `aggregate.sub`: `after - before`, value by value, rounded to `f32`.
///
/// # Errors
///
/// [`TensorError::LayoutsDiffer`] for different layouts; [`TensorError::F32Overflow`] for a
/// difference too large for `f32`.
pub fn sub(after: &Tensors, before: &Tensors) -> Result<Tensors, TensorError> {
    same_layout(&[after, before])?;
    map_tensors(after, |name, a| {
        let b = values_of(before, name);
        f32_values(a.values.iter().zip(b).map(|(&x, y)| f64::from(x) - y))
    })
}

/// Mirrors `aggregate.norm` (`l2` of `flat`): the square root of the `fsum` of the squares.
///
/// # Errors
///
/// The refusals of [`fsum`], which squares of `f32` values can trigger neither.
pub fn norm(tensors: &Tensors) -> Result<f64, TensorError> {
    let squares = flat(tensors).map(|x| f64::from(x) * f64::from(x));
    Ok(fsum(squares)?.sqrt())
}

/// Mirrors `aggregate.cosine`: `fsum(a * b) / (norm(a) * norm(b))`, or `0.0` when either norm is
/// zero.
///
/// # Errors
///
/// [`TensorError::LayoutsDiffer`] for different layouts; [`TensorError::FsumInfMinusInf`] for a
/// dot product with both infinities among its terms.
pub fn cosine(a: &Tensors, b: &Tensors) -> Result<f64, TensorError> {
    same_layout(&[a, b])?;
    let (norm_a, norm_b) = (norm(a)?, norm(b)?);
    if norm_a == 0.0 || norm_b == 0.0 {
        return Ok(0.0);
    }
    let dot = fsum(
        flat(a)
            .zip(flat(b))
            .map(|(x, y)| f64::from(x) * f64::from(y)),
    )?;
    Ok(dot / (norm_a * norm_b))
}

/// Mirrors `aggregate.clip_factors`: for each norm `n`, `min(1.0, (clip_milli / 1000) * m / n)`
/// with `m` the median norm, or `1.0` when `n` is zero. All factors are `1.0` when clipping is
/// off or there are no norms.
///
/// # Errors
///
/// [`TensorError::NanInLongSort`] (Rust only) for 64 or more norms that include a NaN.
pub fn clip_factors(norms: &[f64], clip_milli: u32) -> Result<Vec<f64>, TensorError> {
    if clip_milli == 0 || norms.is_empty() {
        return Ok(vec![1.0; norms.len()]);
    }
    let median = median_f64(norms)?;
    let clip = f64::from(clip_milli) / 1000.0;
    Ok(norms
        .iter()
        .map(|&n| {
            if n == 0.0 {
                1.0
            } else {
                min_with_one(clip * median / n)
            }
        })
        .collect())
}

/// Python's `min(1.0, x)`: `x` only when `x < 1.0`, so a NaN gives `1.0`.
fn min_with_one(x: f64) -> f64 {
    if x < 1.0 { x } else { 1.0 }
}

/// Mirrors `aggregate.scale`: every value times `f`, rounded to `f32`. A factor of exactly `1.0`
/// returns the values unchanged, NaN payloads included.
///
/// # Errors
///
/// [`TensorError::F32Overflow`] for a product too large for `f32`.
pub fn scale(tensors: &Tensors, f: f64) -> Result<Tensors, TensorError> {
    if is_exactly_one(f) {
        return Ok(tensors.clone());
    }
    map_tensors(tensors, |_, t| {
        f32_values(t.values.iter().map(|&x| f * f64::from(x)))
    })
}

/// Python's `f == 1.0`, exact.
#[allow(clippy::float_cmp, reason = "Python compares the factor exactly")]
fn is_exactly_one(f: f64) -> bool {
    f == 1.0
}

/// Python's `zip(*(d[name] for d in deltas))`: the i-th value of tensor `name` in every set, as
/// `f64`, for as long as every set has one.
fn columns<'a>(deltas: &'a [Tensors], name: &'a str) -> impl Iterator<Item = Vec<f64>> + 'a {
    let mut rows: Vec<_> = deltas.iter().map(|d| values_of(d, name)).collect();
    std::iter::from_fn(move || {
        if rows.is_empty() {
            return None;
        }
        rows.iter_mut().map(Iterator::next).collect()
    })
}

/// Checks that there are deltas and that they share a layout; returns the first.
fn first_of_same(deltas: &[Tensors]) -> Result<&Tensors, TensorError> {
    let first = deltas.first().ok_or(TensorError::NoDeltas)?;
    same_layout(&deltas.iter().collect::<Vec<_>>())?;
    Ok(first)
}

/// `k` as a float, as Python divides a float by the integer `k`.
#[allow(
    clippy::cast_precision_loss,
    reason = "a count of deltas is far below 2**53, where the conversion is exact"
)]
fn count_as_f64(k: usize) -> f64 {
    k as f64
}

/// Mirrors `aggregate.mean`: value by value, the sum of the deltas from `+0.0`, adding left to
/// right in slot order, divided by their number, rounded to `f32`.
///
/// # Errors
///
/// [`TensorError::NoDeltas`] for no deltas; [`TensorError::LayoutsDiffer`] for different
/// layouts.
pub fn mean(deltas: &[Tensors]) -> Result<Tensors, TensorError> {
    let first = first_of_same(deltas)?;
    let k = count_as_f64(deltas.len());
    map_tensors(first, |name, _| {
        f32_values(columns(deltas, name).map(|column| {
            let total = column.iter().fold(0.0, |total, &x| total + x);
            total / k
        }))
    })
}

/// Mirrors `aggregate.median`: value by value, the median of the deltas (the mean of the two
/// middle values for an even count), rounded to `f32`.
///
/// # Errors
///
/// [`TensorError::NoDeltas`] for no deltas; [`TensorError::LayoutsDiffer`] for different
/// layouts; [`TensorError::NanInLongSort`] (Rust only) for a NaN among 64 or more deltas.
pub fn median(deltas: &[Tensors]) -> Result<Tensors, TensorError> {
    let first = first_of_same(deltas)?;
    map_tensors(first, |name, _| {
        let medians: Vec<f64> = columns(deltas, name)
            .map(|column| median_f64(&column))
            .collect::<Result<_, _>>()?;
        f32_values(medians.into_iter())
    })
}

/// Mirrors `aggregate.outer_step`: the new parameters and velocity.
///
/// With `eta = lr_milli / 1000` and `mu = mu_milli / 1000`: SGD sets `theta + eta * delta` and
/// keeps the velocity; Nesterov sets `v = mu * v + delta`, then `theta + eta * (delta + mu * v)`
/// with the new `v`, tensor by tensor. Every result is rounded to `f32`.
///
/// # Errors
///
/// [`TensorError::LayoutsDiffer`] for different layouts; [`TensorError::F32Overflow`] for a
/// result too large for `f32`.
pub fn outer_step(
    theta: &Tensors,
    velocity: &Tensors,
    delta_bar: &Tensors,
    outer_opt: OuterOpt,
    lr_milli: u32,
    mu_milli: u32,
) -> Result<(Tensors, Tensors), TensorError> {
    same_layout(&[theta, velocity, delta_bar])?;
    let eta = f64::from(lr_milli) / 1000.0;
    let mu = f64::from(mu_milli) / 1000.0;
    if outer_opt == OuterOpt::Sgd {
        let new_theta = map_tensors(theta, |name, t| {
            let d = values_of(delta_bar, name);
            f32_values(t.values.iter().zip(d).map(|(&t, d)| f64::from(t) + eta * d))
        })?;
        return Ok((new_theta, velocity.clone()));
    }
    let mut new_theta = Tensors::new();
    let mut new_velocity = Tensors::new();
    for (name, t) in theta {
        let v = values_of(velocity, name);
        let d = values_of(delta_bar, name);
        let v2 = f32_values(v.zip(d).map(|(v, d)| mu * v + d))?;
        let d = values_of(delta_bar, name);
        let steps = t.values.iter().zip(d).zip(&v2);
        let t2 =
            f32_values(steps.map(|((&t, d), &v)| f64::from(t) + eta * (d + mu * f64::from(v))))?;
        let shape = t.shape.clone();
        new_velocity.insert(
            name.clone(),
            Tensor {
                shape: shape.clone(),
                values: v2,
            },
        );
        new_theta.insert(name.clone(), Tensor { shape, values: t2 });
    }
    Ok((new_theta, new_velocity))
}

/// Mirrors `aggregate.aggregate_round`: one round of the outer loop. In slot order: the norm of
/// each delta, the clip factors, the clipped deltas, their mean or median, the outer step, then
/// the reported numbers.
///
/// # Errors
///
/// [`TensorError::NoDeltas`] for no deltas, and every refusal of the steps above, the first one
/// met winning as in Python: different layouts, an overflow in the outer step, an infinite or NaN
/// reported number, or ([`TensorError::E6OutOfRange`], Rust only) one beyond `i64`.
pub fn aggregate_round(
    theta: &Tensors,
    velocity: &Tensors,
    deltas_by_slot: &BTreeMap<i64, Tensors>,
    params: &RoundParams,
) -> Result<(Tensors, Tensors, RoundInfo), TensorError> {
    if deltas_by_slot.is_empty() {
        return Err(TensorError::NoDeltas);
    }
    let deltas: Vec<&Tensors> = deltas_by_slot.values().collect();
    let norms = deltas
        .iter()
        .map(|d| norm(d))
        .collect::<Result<Vec<_>, _>>()?;
    let factors = clip_factors(&norms, params.clip_milli)?;
    let clipped = deltas
        .iter()
        .zip(&factors)
        .map(|(d, &f)| scale(d, f))
        .collect::<Result<Vec<_>, _>>()?;
    let bar = match params.aggregator {
        Aggregator::Mean => mean(&clipped)?,
        Aggregator::Median => median(&clipped)?,
    };
    let (new_theta, new_velocity) = outer_step(
        theta,
        velocity,
        &bar,
        params.outer_opt,
        params.outer_lr_milli,
        params.outer_mu_milli,
    )?;
    let e6 = |xs: &[f64]| xs.iter().map(|&x| to_e6(x)).collect::<Result<Vec<_>, _>>();
    let norms_e6 = e6(&norms)?;
    let factors_e6 = e6(&factors)?;
    let cos_e6 = clipped
        .iter()
        .map(|c| to_e6(cosine(c, &bar)?))
        .collect::<Result<Vec<_>, _>>()?;
    let info = RoundInfo {
        norms_e6,
        factors_e6,
        cos_e6,
    };
    Ok((new_theta, new_velocity, info))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn set(values: &[f32]) -> Tensors {
        let shape = vec![u32::try_from(values.len()).unwrap()];
        Tensors::from([(
            "t".to_owned(),
            Tensor {
                shape,
                values: values.to_vec(),
            },
        )])
    }

    fn values(t: &Tensors) -> Vec<f32> {
        flat(t).collect()
    }

    #[test]
    fn sub_and_layouts() {
        assert_eq!(
            values(&sub(&set(&[3.0, 1.0]), &set(&[1.0, 4.0])).unwrap()),
            [2.0, -3.0]
        );
        assert_eq!(
            sub(&set(&[1.0]), &set(&[1.0, 2.0])),
            Err(TensorError::LayoutsDiffer)
        );
        assert_eq!(
            sub(&set(&[f32::MAX]), &set(&[-f32::MAX])),
            Err(TensorError::F32Overflow)
        );
    }

    #[test]
    fn norm_and_cosine() {
        assert_eq!(norm(&set(&[3.0, 4.0])), Ok(5.0));
        assert_eq!(cosine(&set(&[3.0, 4.0]), &set(&[-3.0, -4.0])), Ok(-1.0));
        assert_eq!(cosine(&set(&[0.0, 0.0]), &set(&[1.0, 1.0])), Ok(0.0));
    }

    #[test]
    fn clip_factors_use_the_median() {
        assert_eq!(
            clip_factors(&[1.0, 1.0, 10.0], 2000),
            Ok(vec![1.0, 1.0, 0.2])
        );
        assert_eq!(clip_factors(&[1.0, 1.0, 10.0], 0), Ok(vec![1.0; 3]));
        assert_eq!(clip_factors(&[0.0, 1.0, 1.0], 2000), Ok(vec![1.0; 3]));
        assert_eq!(
            clip_factors(&[f64::NAN, 1.0, 2.0], 2000).unwrap()[0].to_bits(),
            1f64.to_bits()
        );
    }

    #[test]
    fn scale_by_one_keeps_nan_bits() {
        let input = Tensors::from([(
            "t".to_owned(),
            Tensor {
                shape: vec![1],
                values: vec![f32::from_bits(0x7f80_0001)],
            },
        )]);
        assert_eq!(
            flat(&scale(&input, 1.0).unwrap()).next().unwrap().to_bits(),
            0x7f80_0001
        );
        assert_eq!(values(&scale(&set(&[2.0]), 0.5).unwrap()), [1.0]);
    }

    #[test]
    fn mean_starts_from_positive_zero() {
        let got = mean(&[set(&[-0.0]), set(&[-0.0])]).unwrap();
        assert_eq!(values(&got)[0].to_bits(), 0);
        assert_eq!(mean(&[]), Err(TensorError::NoDeltas));
    }

    #[test]
    fn median_of_odd_and_even_counts() {
        assert_eq!(
            values(&median(&[set(&[3.0]), set(&[1.0]), set(&[2.0])]).unwrap()),
            [2.0]
        );
        assert_eq!(values(&median(&[set(&[3.0]), set(&[1.0])]).unwrap()), [2.0]);
    }

    #[test]
    fn outer_step_matches_the_python_test_vector() {
        let theta = set(&[0.0, 1.0]);
        let velocity = set(&[0.0, 0.0]);
        let delta = set(&[1.0, -0.5]);
        let (t, v) = outer_step(&theta, &velocity, &delta, OuterOpt::Nesterov, 700, 900).unwrap();
        assert_eq!(values(&v), [1.0, -0.5]);
        let expected = [0.7 * (1.0 + 0.9), 1.0 + 0.7 * (-0.5 + 0.9 * -0.5)];
        assert_eq!(values(&t), expected.map(|x| fl32(x).unwrap()));
        assert_eq!(
            OuterOpt::from_name("adam"),
            Err(TensorError::UnknownOuterOptimiser)
        );
    }

    #[test]
    fn round_refuses_no_deltas() {
        let params = RoundParams {
            clip_milli: 2000,
            aggregator: Aggregator::Mean,
            outer_opt: OuterOpt::Nesterov,
            outer_lr_milli: 700,
            outer_mu_milli: 900,
        };
        let one = set(&[1.0]);
        assert_eq!(
            aggregate_round(&one, &one, &BTreeMap::new(), &params),
            Err(TensorError::NoDeltas)
        );
    }
}
