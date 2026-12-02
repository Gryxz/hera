//! `HTK1` token files. Port of the token half of `src/hera/dacp/tensorfile.py`.
//!
//! A file is the magic `HTK1`, the header length as a little-endian `u32`, the canonical header
//! `{"salt":…,"sets":[[name,count],…]}`, then each set's examples in the order of [`SETS`]. An
//! example is its id (`u32`), label (`u16`) and token count (`u16`), then the tokens (`u32`), all
//! little-endian.

use std::collections::BTreeMap;

use crate::TensorError;
use crate::header::{self, Int, Value};
use crate::tensorfile::{Front, MAX_BYTES, check_salt, parse_front};

/// The first four bytes of a token file.
pub const TOKEN_MAGIC: &[u8; 4] = b"HTK1";
/// The set names, in the order a file stores them.
pub const SETS: [&str; 5] = ["train", "probe", "canary", "regress", "heldout"];
/// The longest token sequence.
pub const MAX_SEQ: usize = 4096;

/// One example: its id, its label and its tokens.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Example {
    /// The id; ids ascend strictly within a set.
    pub id: u32,
    /// The label.
    pub label: u16,
    /// The tokens: 1 to [`MAX_SEQ`] of them in a file.
    pub tokens: Vec<u32>,
}

impl Example {
    /// An example from integers of any range, refusing as `encode_tokens` does: an id outside
    /// `0..=2**32 - 1` or a label outside `0..=65535` ("id or label out of range"), then a token
    /// outside `0..=2**32 - 1` ("token sequence out of range").
    ///
    /// The fields' types already hold these ranges, so the range checks of Python's
    /// `encode_tokens` happen here, when an example is made. The length of the sequence is
    /// checked by [`encode_tokens`].
    ///
    /// # Errors
    ///
    /// [`TensorError::IdOrLabelOutOfRange`], then [`TensorError::TokensOutOfRange`].
    pub fn new(id: i64, label: i64, tokens: &[i64]) -> Result<Self, TensorError> {
        let (Ok(id), Ok(label)) = (u32::try_from(id), u16::try_from(label)) else {
            return Err(TensorError::IdOrLabelOutOfRange);
        };
        let tokens = tokens
            .iter()
            .map(|&t| u32::try_from(t))
            .collect::<Result<Vec<u32>, _>>()
            .map_err(|_| TensorError::TokensOutOfRange)?;
        Ok(Example { id, label, tokens })
    }
}

/// Examples by set name.
pub type TokenSets = BTreeMap<String, Vec<Example>>;

/// Mirrors `tensorfile.encode_tokens`: the one canonical token file for `sets` and `salt`.
///
/// # Errors
///
/// In Python's order: [`TensorError::Salt`]; [`TensorError::UnknownSetName`] for a name outside
/// [`SETS`]; then, set by set in the order of [`SETS`] and example by example,
/// [`TensorError::IdsNotAscending`] and [`TensorError::TokensOutOfRange`] for a sequence of 0 or
/// more than [`MAX_SEQ`] tokens; then [`TensorError::FileTooLarge`] for a file over 512 MiB.
pub fn encode_tokens(sets: &TokenSets, salt: u16) -> Result<Vec<u8>, TensorError> {
    let salt = check_salt(i64::from(salt))?;
    if sets.keys().any(|name| !SETS.contains(&name.as_str())) {
        return Err(TensorError::UnknownSetName);
    }
    let present: Vec<(&str, &[Example])> = SETS
        .iter()
        .filter_map(|&name| sets.get(name).map(|examples| (name, examples.as_slice())))
        .collect();
    let mut body = Vec::new();
    for (_, examples) in &present {
        let mut previous: Option<u32> = None;
        for example in *examples {
            if previous.is_some_and(|p| example.id <= p) {
                return Err(TensorError::IdsNotAscending);
            }
            previous = Some(example.id);
            write_example(&mut body, example)?;
        }
    }
    let counts: Vec<(&str, Int)> = present
        .iter()
        .map(|(name, examples)| (*name, Int::from(examples.len())))
        .collect();
    let head = header::token_header(&counts, salt);
    let head_len = u32::try_from(head.len()).map_err(|_| TensorError::FileTooLarge)?;
    let size = body.len().saturating_add(head.len()).saturating_add(8);
    if size > MAX_BYTES {
        return Err(TensorError::FileTooLarge);
    }
    let mut data = Vec::with_capacity(size);
    data.extend_from_slice(TOKEN_MAGIC);
    data.extend_from_slice(&head_len.to_le_bytes());
    data.extend_from_slice(head.as_bytes());
    data.extend_from_slice(&body);
    Ok(data)
}

/// Appends one example, refusing a sequence of 0 or more than [`MAX_SEQ`] tokens.
fn write_example(body: &mut Vec<u8>, example: &Example) -> Result<(), TensorError> {
    let count = u16::try_from(example.tokens.len())
        .ok()
        .filter(|&n| (1..=MAX_SEQ).contains(&usize::from(n)))
        .ok_or(TensorError::TokensOutOfRange)?;
    body.extend_from_slice(&example.id.to_le_bytes());
    body.extend_from_slice(&example.label.to_le_bytes());
    body.extend_from_slice(&count.to_le_bytes());
    for token in &example.tokens {
        body.extend_from_slice(&token.to_le_bytes());
    }
    Ok(())
}

/// Mirrors `tensorfile.decode_tokens`: the sets and the salt of a token file.
///
/// # Errors
///
/// Every file that is not exactly what [`encode_tokens`] writes for some sets and salt is refused
/// with Python's message, checked in Python's order: the size, the magic, the header length, the
/// header JSON, its keys, the salt, the set list and entries, the set names, the canonical form,
/// then each example in turn, and trailing bytes.
pub fn decode_tokens(data: &[u8]) -> Result<(TokenSets, u16), TensorError> {
    let Front {
        members,
        raw,
        mut body,
    } = parse_front(data, *TOKEN_MAGIC)?;
    let [salt, sets] =
        header::exact_fields(&members, ["salt", "sets"]).ok_or(TensorError::UnexpectedKeys)?;
    let salt = salt.as_i64().map_or(Err(TensorError::Salt), check_salt)?;
    let counts = set_counts(sets)?;
    if header::token_header(&counts, salt).as_bytes() != raw {
        return Err(TensorError::NotCanonical);
    }
    let mut out = TokenSets::new();
    for (name, count) in &counts {
        // A count beyond u64 cannot be met: the file ends first, as it does in Python's loop.
        let count = count.to_u64().unwrap_or(u64::MAX);
        let mut examples = Vec::new();
        let mut previous: Option<u32> = None;
        for _ in 0..count {
            let (example, rest) = read_example(body)?;
            if previous.is_some_and(|p| example.id <= p) {
                return Err(TensorError::IdsNotAscending);
            }
            previous = Some(example.id);
            examples.push(example);
            body = rest;
        }
        out.insert((*name).to_owned(), examples);
    }
    if !body.is_empty() {
        return Err(TensorError::TrailingBytes);
    }
    Ok((out, salt))
}

/// The `sets` list of a token header as `(name, count)` pairs, refusing as `decode_tokens` does:
/// not a list of at most five entries; an entry that is not `[string, integer >= 0]`; names
/// unknown, repeated or out of the order of [`SETS`].
fn set_counts(sets: &Value) -> Result<Vec<(&'static str, Int)>, TensorError> {
    let Value::List(items) = sets else {
        return Err(TensorError::BadSetList);
    };
    if items.len() > SETS.len() {
        return Err(TensorError::BadSetList);
    }
    let mut entries = Vec::with_capacity(items.len());
    for item in items {
        match item {
            Value::List(pair) => match pair.as_slice() {
                [name @ Value::Str(_), Value::Int(count)] if !count.is_negative() => {
                    entries.push((name, count));
                }
                _ => return Err(TensorError::BadSetEntry),
            },
            _ => return Err(TensorError::BadSetEntry),
        }
    }
    let mut counts = Vec::with_capacity(entries.len());
    let mut previous: Option<usize> = None;
    for (name, count) in entries {
        let index = SETS
            .iter()
            .position(|set| name.is_str(set))
            .ok_or(TensorError::BadSets)?;
        if previous.is_some_and(|p| index <= p) {
            return Err(TensorError::BadSets);
        }
        previous = Some(index);
        let set = SETS.get(index).ok_or(TensorError::BadSets)?;
        counts.push((*set, count.clone()));
    }
    Ok(counts)
}

/// Reads one example from the front of `body`, refusing a short head ("truncated example") and a
/// length of 0, over [`MAX_SEQ`] or past the end ("bad example length"). Returns the example and
/// the bytes after it.
fn read_example(body: &[u8]) -> Result<(Example, &[u8]), TensorError> {
    let (id, rest) = body
        .split_first_chunk::<4>()
        .ok_or(TensorError::TruncatedExample)?;
    let (label, rest) = rest
        .split_first_chunk::<2>()
        .ok_or(TensorError::TruncatedExample)?;
    let (count, rest) = rest
        .split_first_chunk::<2>()
        .ok_or(TensorError::TruncatedExample)?;
    let count = usize::from(u16::from_le_bytes(*count));
    if !(1..=MAX_SEQ).contains(&count) {
        return Err(TensorError::BadExampleLength);
    }
    let (words, _) = rest.as_chunks::<4>();
    let tokens: Vec<u32> = words
        .get(..count)
        .ok_or(TensorError::BadExampleLength)?
        .iter()
        .map(|w| u32::from_le_bytes(*w))
        .collect();
    // `count` is at most MAX_SEQ, so the byte length cannot overflow.
    let rest = rest
        .get(count.saturating_mul(4)..)
        .ok_or(TensorError::BadExampleLength)?;
    let example = Example {
        id: u32::from_le_bytes(*id),
        label: u16::from_le_bytes(*label),
        tokens,
    };
    Ok((example, rest))
}

/// Mirrors `tensorfile.select`: the examples at the given 0-based positions, in the order of
/// `positions`.
///
/// Python also refuses a negative position; a `usize` cannot hold one.
///
/// # Errors
///
/// [`TensorError::PositionOutOfRange`] for a position outside `examples`.
pub fn select<'a>(
    examples: &'a [Example],
    positions: &[usize],
) -> Result<Vec<&'a Example>, TensorError> {
    positions
        .iter()
        .map(|&i| examples.get(i).ok_or(TensorError::PositionOutOfRange))
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn example(id: u32, label: u16, tokens: &[u32]) -> Example {
        Example {
            id,
            label,
            tokens: tokens.to_vec(),
        }
    }

    fn reference() -> TokenSets {
        let mut sets = TokenSets::new();
        sets.insert(
            "train".into(),
            vec![example(0, 1, &[5, 6]), example(3, 0, &[7])],
        );
        sets.insert("heldout".into(), vec![example(1, 2, &[9, 9, 9])]);
        sets
    }

    #[test]
    fn round_trip_in_sets_order() {
        let data = encode_tokens(&reference(), 0).unwrap();
        assert!(
            data.starts_with(b"HTK1-\0\0\0{\"salt\":0,\"sets\":[[\"train\",2],[\"heldout\",1]]}")
        );
        assert_eq!(decode_tokens(&data).unwrap(), (reference(), 0));
    }

    #[test]
    fn encode_refusals() {
        let mut sets = reference();
        sets.insert("secret".into(), vec![]);
        assert_eq!(encode_tokens(&sets, 0), Err(TensorError::UnknownSetName));
        let mut sets = reference();
        sets.insert(
            "probe".into(),
            vec![example(2, 0, &[1]), example(2, 0, &[1])],
        );
        assert_eq!(encode_tokens(&sets, 0), Err(TensorError::IdsNotAscending));
        let mut sets = reference();
        sets.insert("probe".into(), vec![example(2, 0, &[])]);
        assert_eq!(encode_tokens(&sets, 0), Err(TensorError::TokensOutOfRange));
    }

    #[test]
    fn checked_constructor() {
        assert_eq!(Example::new(1, 2, &[3]), Ok(example(1, 2, &[3])));
        assert_eq!(
            Example::new(1 << 32, 0, &[1]),
            Err(TensorError::IdOrLabelOutOfRange)
        );
        assert_eq!(
            Example::new(0, 65_536, &[1]),
            Err(TensorError::IdOrLabelOutOfRange)
        );
        assert_eq!(
            Example::new(0, 0, &[-1]),
            Err(TensorError::TokensOutOfRange)
        );
    }

    #[test]
    fn decode_refuses_trailing_and_truncated() {
        let data = encode_tokens(&reference(), 0).unwrap();
        let mut long = data.clone();
        long.push(0);
        assert_eq!(decode_tokens(&long), Err(TensorError::TrailingBytes));
        assert_eq!(
            decode_tokens(&data[..data.len() - 1]),
            Err(TensorError::BadExampleLength)
        );
    }

    #[test]
    fn select_by_position() {
        let examples = reference().remove("train").unwrap();
        let picked = select(&examples, &[1, 0, 1]).unwrap();
        assert_eq!(picked.iter().map(|e| e.id).collect::<Vec<_>>(), [3, 0, 3]);
        assert_eq!(
            select(&examples, &[2]),
            Err(TensorError::PositionOutOfRange)
        );
    }
}
