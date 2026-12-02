//! `HDT1` tensor files: strict and canonical. Port of `src/hera/dacp/tensorfile.py`.
//!
//! A file is the magic `HDT1`, the header length as a little-endian `u32`, the header (canonical
//! ASCII JSON), then every tensor's values as little-endian `f32`, names ascending, row-major. One
//! tensor set has exactly one encoding for a given salt; [`decode`] refuses everything else.

use std::collections::BTreeMap;

use crate::TensorError;
use crate::header::{self, Value};

/// The first four bytes of a tensor file.
pub const MAGIC: &[u8; 4] = b"HDT1";
/// The largest file `encode` writes and `decode` reads: 512 MiB.
pub const MAX_BYTES: usize = 512 * 1024 * 1024;
/// The most tensors a file holds.
pub const MAX_TENSORS: usize = 4096;
/// The largest salt.
pub const MAX_SALT: u16 = 4095;
/// The longest tensor name.
const MAX_NAME_LEN: usize = 96;
/// The largest dimension, `2**31 - 1`.
const MAX_DIM: i64 = 0x7fff_ffff;

/// One tensor: its shape (1 or 2 dimensions) and its values, row-major.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct Tensor {
    /// The dimensions.
    pub shape: Vec<u32>,
    /// The values; there are as many as the product of the dimensions.
    pub values: Vec<f32>,
}

/// A tensor set: tensors by name. Names are ASCII in any valid set, so the map's order is the
/// byte order Python sorts names by.
pub type Tensors = BTreeMap<String, Tensor>;

/// Names and shapes of a tensor set, names ascending.
pub type Layout = Vec<(String, Vec<u32>)>;

/// A layout entry before `_check_layout`, as Python sees it: the name if it is a string of ASCII
/// characters, and each dimension if it is an integer that fits `i64`. `None` is refused by the
/// checks, as Python refuses a value of the wrong type or an integer out of range.
struct Unchecked {
    name: Option<String>,
    dims: Vec<Option<i64>>,
}

/// The parts of a checked tensor file.
pub(crate) struct Parsed<'a> {
    pub(crate) layout: Layout,
    pub(crate) salt: u16,
    /// The bytes after the header: 4 per element.
    pub(crate) body: &'a [u8],
}

/// Mirrors `_check_salt`: the salt as `u16` when it is in `0..=4095`.
pub(crate) fn check_salt(salt: i64) -> Result<u16, TensorError> {
    u16::try_from(salt)
        .ok()
        .filter(|s| *s <= MAX_SALT)
        .ok_or(TensorError::Salt)
}

/// Mirrors `_check_shape`: 1 or 2 dimensions, each in `1..=2**31 - 1`. Returns the dimensions as
/// `u32` and the element count.
fn check_shape(dims: &[Option<i64>]) -> Result<(Vec<u32>, u128), TensorError> {
    if !(1..=2).contains(&dims.len()) {
        return Err(TensorError::Dimensions);
    }
    let mut shape = Vec::with_capacity(dims.len());
    let mut count: u128 = 1;
    for dim in dims {
        let dim = dim
            .filter(|d| (1..=MAX_DIM).contains(d))
            .and_then(|d| u32::try_from(d).ok())
            .ok_or(TensorError::DimensionOutOfRange)?;
        shape.push(dim);
        // Two dimensions below 2**31 multiply to less than 2**62.
        count = count.saturating_mul(u128::from(dim));
    }
    Ok((shape, count))
}

/// `NAME.fullmatch(name)`: 1 to 96 characters of `[a-z0-9_./-]`.
fn is_tensor_name(name: &str) -> bool {
    (1..=MAX_NAME_LEN).contains(&name.len())
        && name
            .bytes()
            .all(|b| matches!(b, b'a'..=b'z' | b'0'..=b'9' | b'_' | b'.' | b'/' | b'-'))
}

/// Mirrors `_check_layout`: at most 4096 entries, valid names in strictly ascending byte order,
/// valid shapes, checked entry by entry. Returns the checked layout and its element count.
fn check_layout(entries: &[Unchecked]) -> Result<(Layout, u128), TensorError> {
    if entries.len() > MAX_TENSORS {
        return Err(TensorError::TooManyTensors);
    }
    let mut layout = Layout::with_capacity(entries.len());
    let mut total: u128 = 0;
    let mut previous: Option<&str> = None;
    for entry in entries {
        let name = entry
            .name
            .as_deref()
            .filter(|n| is_tensor_name(n))
            .ok_or(TensorError::BadTensorName)?;
        if previous.is_some_and(|p| name <= p) {
            return Err(TensorError::NamesNotAscending);
        }
        previous = Some(name);
        let (shape, count) = check_shape(&entry.dims)?;
        // At most 4096 tensors of fewer than 2**62 elements: far below u128::MAX.
        total = total.saturating_add(count);
        layout.push((name.to_owned(), shape));
    }
    Ok((layout, total))
}

/// `8 + len(header) + 4 * elements`.
fn file_size(header_len: usize, elements: u128) -> u128 {
    u128::try_from(header_len)
        .unwrap_or(u128::MAX)
        .saturating_add(8)
        .saturating_add(elements.saturating_mul(4))
}

/// Mirrors `tensorfile.expected_size`: the length of the file `layout` and `salt` describe.
///
/// Like Python it has no size cap: the result may exceed [`MAX_BYTES`], and does not fit `u64`
/// for the largest layouts.
///
/// # Errors
///
/// [`TensorError::Salt`] for a salt above 4095, then what `_check_layout` refuses: more than 4096
/// entries, a bad name, names not strictly ascending, a bad shape.
pub fn expected_size(layout: &[(String, Vec<u32>)], salt: u16) -> Result<u128, TensorError> {
    let salt = check_salt(i64::from(salt))?;
    let entries: Vec<Unchecked> = layout
        .iter()
        .map(|(name, shape)| unchecked(name, shape))
        .collect();
    let (checked, elements) = check_layout(&entries)?;
    Ok(file_size(
        header::tensor_header(&checked, salt).len(),
        elements,
    ))
}

fn unchecked(name: &str, shape: &[u32]) -> Unchecked {
    Unchecked {
        name: Some(name.to_owned()),
        dims: shape.iter().map(|&d| Some(i64::from(d))).collect(),
    }
}

/// The order `encode` visits tensors in: Python sorts names by `name.encode("ascii", "replace")`,
/// where each non-ASCII character counts as `?`. For ASCII names that is the map's order. Names
/// that differ only in non-ASCII characters keep the map's order (Python keeps the caller's
/// insertion order, which a map does not have); every such name is refused anyway.
fn python_order(tensors: &Tensors) -> Vec<(&String, &Tensor)> {
    let mut ordered: Vec<(&String, &Tensor)> = tensors.iter().collect();
    ordered.sort_by_cached_key(|(name, _)| {
        name.chars()
            .map(|c| u8::try_from(c).ok().filter(u8::is_ascii).unwrap_or(b'?'))
            .collect::<Vec<u8>>()
    });
    ordered
}

/// Mirrors `tensorfile.encode`: the one canonical file for `tensors` and `salt`.
///
/// # Errors
///
/// In Python's order: [`TensorError::Salt`]; then, tensor by tensor, a bad shape or
/// [`TensorError::LengthDiffersFromShape`]; then what `_check_layout` refuses (too many tensors,
/// a bad name); then [`TensorError::FileTooLarge`] for a file over 512 MiB.
pub fn encode(tensors: &Tensors, salt: u16) -> Result<Vec<u8>, TensorError> {
    let salt = check_salt(i64::from(salt))?;
    let ordered = python_order(tensors);
    for (name, tensor) in &ordered {
        let (_, count) = check_shape(&unchecked(name, &tensor.shape).dims)?;
        if count != u128::try_from(tensor.values.len()).unwrap_or(u128::MAX) {
            return Err(TensorError::LengthDiffersFromShape);
        }
    }
    let entries: Vec<Unchecked> = ordered
        .iter()
        .map(|(name, tensor)| unchecked(name, &tensor.shape))
        .collect();
    let (layout, elements) = check_layout(&entries)?;
    let head = header::tensor_header(&layout, salt);
    let size = file_size(head.len(), elements);
    if size > u128::try_from(MAX_BYTES).unwrap_or(u128::MAX) {
        return Err(TensorError::FileTooLarge);
    }
    // Under MAX_BYTES, so both conversions succeed.
    let size = usize::try_from(size).map_err(|_| TensorError::FileTooLarge)?;
    let head_len = u32::try_from(head.len()).map_err(|_| TensorError::FileTooLarge)?;
    let mut data = Vec::with_capacity(size);
    data.extend_from_slice(MAGIC);
    data.extend_from_slice(&head_len.to_le_bytes());
    data.extend_from_slice(head.as_bytes());
    for (_, tensor) in &ordered {
        for value in &tensor.values {
            data.extend_from_slice(&value.to_le_bytes());
        }
    }
    Ok(data)
}

/// The front of a tensor or token file, read by [`parse_front`].
pub(crate) struct Front<'a> {
    /// The members of the header object.
    pub(crate) members: Vec<(header::PyStr, Value)>,
    /// The header bytes as stored.
    pub(crate) raw: &'a [u8],
    /// The bytes after the header.
    pub(crate) body: &'a [u8],
}

/// Mirrors `_parse`: the magic, the header length and the header JSON, which must be an object.
pub(crate) fn parse_front(data: &[u8], magic: [u8; 4]) -> Result<Front<'_>, TensorError> {
    if data.len() > MAX_BYTES {
        return Err(TensorError::FileTooLarge);
    }
    let (found, rest) = data
        .split_first_chunk::<4>()
        .ok_or(TensorError::WrongMagic)?;
    let (length, rest) = rest
        .split_first_chunk::<4>()
        .ok_or(TensorError::WrongMagic)?;
    if *found != magic {
        return Err(TensorError::WrongMagic);
    }
    let length =
        usize::try_from(u32::from_le_bytes(*length)).map_err(|_| TensorError::HeaderPastEnd)?;
    let (raw, body) = rest
        .split_at_checked(length)
        .ok_or(TensorError::HeaderPastEnd)?;
    match header::parse(raw)? {
        Value::Object(members) => Ok(Front { members, raw, body }),
        _ => Err(TensorError::HeaderNotObject),
    }
}

/// Mirrors `_layout_of`: every check of `decode` except building the arrays, in Python's order.
pub(crate) fn layout_of(data: &[u8]) -> Result<Parsed<'_>, TensorError> {
    let Front { members, raw, body } = parse_front(data, *MAGIC)?;
    let [dtype, salt, tensors] = header::exact_fields(&members, ["dtype", "salt", "tensors"])
        .ok_or(TensorError::UnexpectedKeys)?;
    if !dtype.is_str("f32") {
        return Err(TensorError::Dtype);
    }
    let salt = salt.as_i64().map_or(Err(TensorError::Salt), check_salt)?;
    let (layout, elements) = check_layout(&tensor_entries(tensors)?)?;
    if header::tensor_header(&layout, salt).as_bytes() != raw {
        return Err(TensorError::NotCanonical);
    }
    let body_len = u128::try_from(body.len()).unwrap_or(u128::MAX);
    if body_len != elements.saturating_mul(4) {
        return Err(TensorError::LengthMismatch);
    }
    Ok(Parsed { layout, salt, body })
}

/// The `tensors` list of a header as layout entries, refusing what `_layout_of` refuses before
/// `_check_layout`: not a list of at most 4096 entries, or an entry that is not a pair whose
/// second item is a list.
fn tensor_entries(tensors: &Value) -> Result<Vec<Unchecked>, TensorError> {
    let Value::List(items) = tensors else {
        return Err(TensorError::BadTensorList);
    };
    if items.len() > MAX_TENSORS {
        return Err(TensorError::BadTensorList);
    }
    items
        .iter()
        .map(|item| match item {
            Value::List(pair) => match pair.as_slice() {
                [name, Value::List(dims)] => Ok(Unchecked {
                    name: name.as_ascii_str(),
                    dims: dims.iter().map(Value::as_i64).collect(),
                }),
                _ => Err(TensorError::BadTensorEntry),
            },
            _ => Err(TensorError::BadTensorEntry),
        })
        .collect()
}

/// Mirrors `tensorfile.layout`: the names and shapes of a tensor file.
///
/// # Errors
///
/// What [`decode`] refuses: this makes every check except building the arrays.
pub fn layout(data: &[u8]) -> Result<Layout, TensorError> {
    Ok(layout_of(data)?.layout)
}

/// Mirrors `tensorfile.decode`: the tensors and the salt of a tensor file.
///
/// Values keep their exact bits, NaN payloads included.
///
/// # Errors
///
/// Every file that is not exactly what [`encode`] writes for some tensor set and salt is refused
/// with Python's message, checked in Python's order: the size, the magic, the header length, the
/// header JSON, its keys, `dtype`, the salt, the tensor list and entries, the layout, the canonical
/// form, and the file length.
pub fn decode(data: &[u8]) -> Result<(Tensors, u16), TensorError> {
    let Parsed { layout, salt, body } = layout_of(data)?;
    let (words, _) = body.as_chunks::<4>();
    let mut words = words.iter();
    let mut tensors = Tensors::new();
    for (name, shape) in layout {
        // The body length was checked against the header, so every count fits.
        let count =
            usize::try_from(element_count(&shape)).map_err(|_| TensorError::LengthMismatch)?;
        let values: Vec<f32> = words
            .by_ref()
            .take(count)
            .map(|w| f32::from_le_bytes(*w))
            .collect();
        if values.len() != count {
            return Err(TensorError::LengthMismatch);
        }
        tensors.insert(name, Tensor { shape, values });
    }
    Ok((tensors, salt))
}

/// The product of a checked shape's dimensions.
fn element_count(shape: &[u32]) -> u128 {
    shape
        .iter()
        .fold(1, |count: u128, &d| count.saturating_mul(u128::from(d)))
}

/// Mirrors `tensorfile.all_finite`: whether no value is infinite or NaN.
#[must_use]
pub fn all_finite(tensors: &Tensors) -> bool {
    flat(tensors).all(f32::is_finite)
}

/// Mirrors `tensorfile.zeros_like`: a tensor set of `+0.0` values with this layout.
///
/// # Errors
///
/// [`TensorError::TooLarge`] (Rust only) for a layout with more elements than a file of
/// [`MAX_BYTES`] can hold; every layout read from a file fits.
pub fn zeros_like(layout: &[(String, Vec<u32>)]) -> Result<Tensors, TensorError> {
    let limit = u128::try_from(MAX_BYTES / 4).unwrap_or(u128::MAX);
    let total = layout.iter().fold(0, |total: u128, (_, shape)| {
        total.saturating_add(element_count(shape))
    });
    if total > limit {
        return Err(TensorError::TooLarge);
    }
    let mut tensors = Tensors::new();
    for (name, shape) in layout {
        let count = usize::try_from(element_count(shape)).map_err(|_| TensorError::TooLarge)?;
        let tensor = Tensor {
            shape: shape.clone(),
            values: vec![0.0; count],
        };
        tensors.insert(name.clone(), tensor);
    }
    Ok(tensors)
}

/// Mirrors `tensorfile.flat`: every value in file order (names ascending, row-major).
pub fn flat(tensors: &Tensors) -> impl Iterator<Item = f32> + '_ {
    tensors.values().flat_map(|t| t.values.iter().copied())
}

/// Mirrors `_quoted_digest`: the file's SHA-256 as JSON-quoted lower-case hex, `"…"`.
fn quoted_digest(data: &[u8]) -> Vec<u8> {
    format!("\"{}\"", crate::digest::content_hash(data)).into_bytes()
}

/// Mirrors `tensorfile.encode_clean`: the file for the first salt from 0 to 4095 whose quoted
/// digest `is_blocked` does not flag, and that salt. `is_blocked` sees only the digest, never the
/// file.
///
/// # Errors
///
/// What [`encode`] refuses, and [`TensorError::NoCleanSalt`] when every salt is blocked.
pub fn encode_clean(
    tensors: &Tensors,
    mut is_blocked: impl FnMut(&[u8]) -> bool,
) -> Result<(Vec<u8>, u16), TensorError> {
    for salt in 0..=MAX_SALT {
        let data = encode(tensors, salt)?;
        if !is_blocked(&quoted_digest(&data)) {
            return Ok((data, salt));
        }
    }
    Err(TensorError::NoCleanSalt)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn reference() -> Tensors {
        let mut t = Tensors::new();
        t.insert(
            "l0.q_proj.b".into(),
            Tensor {
                shape: vec![2, 2],
                values: vec![1.0, 2.0, 3.0, 4.0],
            },
        );
        t.insert(
            "l0.v_proj.b".into(),
            Tensor {
                shape: vec![1, 2],
                values: vec![0.5, -0.5],
            },
        );
        t
    }

    #[test]
    fn round_trip() {
        let data = encode(&reference(), 7).unwrap();
        assert_eq!(&data[..4], MAGIC);
        let (tensors, salt) = decode(&data).unwrap();
        assert_eq!(salt, 7);
        assert_eq!(tensors, reference());
        assert_eq!(
            layout(&data).unwrap(),
            vec![
                ("l0.q_proj.b".to_owned(), vec![2, 2]),
                ("l0.v_proj.b".to_owned(), vec![1, 2])
            ]
        );
        assert_eq!(
            expected_size(&layout(&data).unwrap(), 7).unwrap(),
            data.len() as u128
        );
    }

    #[test]
    fn checks_salt_and_shapes() {
        assert_eq!(encode(&reference(), 4096), Err(TensorError::Salt));
        let mut t = reference();
        t.get_mut("l0.v_proj.b").unwrap().shape = vec![1, 1, 2];
        assert_eq!(encode(&t, 0), Err(TensorError::Dimensions));
        t.get_mut("l0.v_proj.b").unwrap().shape = vec![3];
        assert_eq!(encode(&t, 0), Err(TensorError::LengthDiffersFromShape));
        t.get_mut("l0.v_proj.b").unwrap().shape = vec![0];
        assert_eq!(encode(&t, 0), Err(TensorError::DimensionOutOfRange));
    }

    #[test]
    fn non_ascii_names_sort_as_question_marks() {
        let mut t = Tensors::new();
        t.insert(
            "ok".into(),
            Tensor {
                shape: vec![1],
                values: vec![0.0, 0.0],
            },
        );
        t.insert(
            "é".into(),
            Tensor {
                shape: vec![1, 1, 1],
                values: vec![0.0],
            },
        );
        // Python visits "é" (as "?") before "ok", so the shape refusal wins.
        assert_eq!(encode(&t, 0), Err(TensorError::Dimensions));
    }

    #[test]
    fn refuses_truncation_and_trailing_bytes() {
        let data = encode(&reference(), 0).unwrap();
        assert_eq!(
            decode(&data[..data.len() - 1]),
            Err(TensorError::LengthMismatch)
        );
        let mut long = data.clone();
        long.push(0);
        assert_eq!(decode(&long), Err(TensorError::LengthMismatch));
        assert_eq!(decode(&data[..7]), Err(TensorError::WrongMagic));
    }

    #[test]
    fn zeros_and_finite() {
        let zeros = zeros_like(&layout(&encode(&reference(), 0).unwrap()).unwrap()).unwrap();
        assert!(flat(&zeros).all(|x| x.to_bits() == 0));
        assert!(all_finite(&zeros));
        let big = vec![("a".to_owned(), vec![u32::MAX, u32::MAX])];
        assert_eq!(zeros_like(&big), Err(TensorError::TooLarge));
    }

    #[test]
    fn encode_clean_skips_blocked_salts() {
        let mut asked = 0;
        let (data, salt) = encode_clean(&reference(), |_| {
            asked += 1;
            asked <= 2
        })
        .unwrap();
        assert_eq!(salt, 2);
        assert_eq!(decode(&data).unwrap().1, 2);
        assert_eq!(
            encode_clean(&reference(), |_| true),
            Err(TensorError::NoCleanSalt)
        );
    }
}
