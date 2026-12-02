//! The crate's single error type.

/// Why an input was refused.
///
/// Each variant that has a Python counterpart displays the exact message the Python reference
/// raises, and [`TensorError::python_exception`] names the exception class, so a refusal can be
/// compared with the reference as the pair `(class, message)`. The variants under "Rust only"
/// have no Python counterpart: Python either succeeds there (it has unbounded integers and a merge
/// sort this crate does not port) or runs out of memory.
#[derive(Debug, Clone, Copy, PartialEq, Eq, thiserror::Error)]
pub enum TensorError {
    // ---- `dacp/tensorfile.py`, raised as `TensorFileError` ----------------------------------
    /// `_check_salt`: the salt is not an integer in `0..=4095`.
    #[error("salt must be an integer 0..4095")]
    Salt,
    /// `_check_shape`: a shape with no dimension or more than two.
    #[error("a tensor has 1 or 2 dimensions")]
    Dimensions,
    /// `_check_shape`: a dimension that is not an integer in `1..=2**31 - 1`.
    #[error("dimension out of range")]
    DimensionOutOfRange,
    /// `_check_layout`: more than 4096 tensors.
    #[error("too many tensors")]
    TooManyTensors,
    /// `_check_layout`: a name that is not 1 to 96 characters of `[a-z0-9_./-]`.
    #[error("bad tensor name")]
    BadTensorName,
    /// `_check_layout`: names not in strictly ascending byte order.
    #[error("tensor names must be strictly ascending")]
    NamesNotAscending,
    /// `encode`: the number of values differs from the product of the shape.
    #[error("array length differs from the shape")]
    LengthDiffersFromShape,
    /// `encode`, `encode_tokens`, `_parse`: a file over 512 MiB.
    #[error("file too large")]
    FileTooLarge,
    /// `_parse`: shorter than 8 bytes, or the wrong magic.
    #[error("wrong magic or truncated")]
    WrongMagic,
    /// `_parse`: the header length points past the end of the file.
    #[error("header length past the end")]
    HeaderPastEnd,
    /// `_parse`: the header is not ASCII, or not one JSON value, or nests too deep.
    #[error("header is not ASCII JSON")]
    NotAsciiJson,
    /// `_no_dupes`: an object in the header repeats a key.
    #[error("duplicate key")]
    DuplicateKey,
    /// `_refuse_number`: the header holds a fraction, an exponent, `NaN` or an infinity.
    #[error("non-integer number")]
    NonIntegerNumber,
    /// `_parse`: the header is JSON but not an object.
    #[error("header is not an object")]
    HeaderNotObject,
    /// `_layout_of`, `decode_tokens`: the header's keys are not exactly the expected ones.
    #[error("unexpected header keys")]
    UnexpectedKeys,
    /// `_layout_of`: `dtype` is not `"f32"`.
    #[error("dtype must be f32")]
    Dtype,
    /// `_layout_of`: `tensors` is not a list of at most 4096 entries.
    #[error("bad tensor list")]
    BadTensorList,
    /// `_layout_of`: an entry of `tensors` is not a pair whose second item is a list.
    #[error("bad tensor entry")]
    BadTensorEntry,
    /// `_layout_of`, `decode_tokens`: the header is valid but not written the one canonical way.
    #[error("header is not canonical")]
    NotCanonical,
    /// `_layout_of`: the file length is not the header plus 4 bytes per element.
    #[error("file length does not match the header")]
    LengthMismatch,
    /// `encode_clean`: every salt from 0 to 4095 was blocked.
    #[error("no clean salt")]
    NoCleanSalt,
    /// `encode_tokens`: a set name outside `SETS`.
    #[error("unknown set name")]
    UnknownSetName,
    /// `encode_tokens`: an id outside `0..=2**32 - 1` or a label outside `0..=65535`.
    #[error("id or label out of range")]
    IdOrLabelOutOfRange,
    /// `encode_tokens`, `decode_tokens`: example ids not strictly ascending within a set.
    #[error("example ids must be strictly ascending")]
    IdsNotAscending,
    /// `encode_tokens`: a sequence of 0 or more than 4096 tokens, or a token above `2**32 - 1`.
    #[error("token sequence out of range")]
    TokensOutOfRange,
    /// `decode_tokens`: `sets` is not a list of at most five entries.
    #[error("bad set list")]
    BadSetList,
    /// `decode_tokens`: an entry of `sets` is not `[name, count]` with a count of at least 0.
    #[error("bad set entry")]
    BadSetEntry,
    /// `decode_tokens`: set names unknown, repeated or not in the order of `SETS`.
    #[error("sets are unknown, repeated or out of order")]
    BadSets,
    /// `decode_tokens`: the file ends inside an example's 8-byte head.
    #[error("truncated example")]
    TruncatedExample,
    /// `decode_tokens`: a sequence length of 0 or over 4096, or past the end of the file.
    #[error("bad example length")]
    BadExampleLength,
    /// `decode_tokens`: bytes after the last example.
    #[error("trailing bytes")]
    TrailingBytes,
    /// `select`: a position outside the list of examples.
    #[error("example position out of range")]
    PositionOutOfRange,

    // ---- `dacp/aggregate.py` and `dacp/checkpoints.py`, raised as `ValueError` --------------
    /// `_same`: the tensor sets do not have the same names and shapes.
    #[error("tensor layouts differ")]
    LayoutsDiffer,
    /// `mean`, `median`, `aggregate_round`: no deltas to aggregate.
    #[error("no deltas")]
    NoDeltas,
    /// `outer_step`: an optimiser other than `"sgd"` and `"nesterov"`.
    #[error("unknown outer optimiser")]
    UnknownOuterOptimiser,
    /// `checkpoints.bundle_encode`: a slot outside `0..=7`.
    #[error("slot out of range")]
    SlotOutOfRange,
    /// `checkpoints.bundle_decode`: a name that does not start with `s<slot>/`.
    #[error("bundle tensor name has no valid slot prefix")]
    BadBundleName,

    // ---- CPython's float conversions and `math.fsum` -----------------------------------------
    /// `struct.pack("<f", x)` (`fl32`): a finite value that rounds to infinity as `f32`.
    /// Raised as `OverflowError`.
    #[error("float too large to pack with f format")]
    F32Overflow,
    /// `round(x)` (`to_e6`) of an infinity. Raised as `OverflowError`.
    #[error("cannot convert float infinity to integer")]
    InfinityToInteger,
    /// `round(x)` (`to_e6`) of a NaN. Raised as `ValueError`.
    #[error("cannot convert float NaN to integer")]
    NanToInteger,
    /// `math.fsum`: finite values whose partial sum overflows. Raised as `OverflowError`.
    #[error("intermediate overflow in fsum")]
    FsumOverflow,
    /// `math.fsum`: both infinities among the values. Raised as `ValueError`.
    #[error("-inf + inf in fsum")]
    FsumInfMinusInf,
    /// `statistics.median` of no values. Raised as `statistics.StatisticsError`.
    #[error("no median for empty data")]
    NoMedian,

    // ---- Rust only: no Python counterpart ---------------------------------------------------
    /// `to_e6`: the rounded result does not fit `i64`. Python returns an integer of any size.
    #[error("integer result outside the i64 range")]
    E6OutOfRange,
    /// Sorting 64 or more floats that include a NaN. Python's result then depends on the merge
    /// sort of `CPython`, which this crate does not port (it ports the method used below 64).
    #[error("cannot sort 64 or more floats that include a NaN")]
    NanInLongSort,
    /// `zeros_like`: a layout with more elements than a file of `MAX_BYTES` can hold. Python
    /// would try to allocate it.
    #[error("layout too large for a tensor file")]
    TooLarge,
}

impl TensorError {
    /// The class of the exception Python raises for this refusal (`"TensorFileError"`,
    /// `"ValueError"`, `"OverflowError"` or `"StatisticsError"`), or `None` for a Rust-only
    /// refusal.
    #[must_use]
    pub fn python_exception(&self) -> Option<&'static str> {
        use TensorError as E;
        match self {
            E::Salt
            | E::Dimensions
            | E::DimensionOutOfRange
            | E::TooManyTensors
            | E::BadTensorName
            | E::NamesNotAscending
            | E::LengthDiffersFromShape
            | E::FileTooLarge
            | E::WrongMagic
            | E::HeaderPastEnd
            | E::NotAsciiJson
            | E::DuplicateKey
            | E::NonIntegerNumber
            | E::HeaderNotObject
            | E::UnexpectedKeys
            | E::Dtype
            | E::BadTensorList
            | E::BadTensorEntry
            | E::NotCanonical
            | E::LengthMismatch
            | E::NoCleanSalt
            | E::UnknownSetName
            | E::IdOrLabelOutOfRange
            | E::IdsNotAscending
            | E::TokensOutOfRange
            | E::BadSetList
            | E::BadSetEntry
            | E::BadSets
            | E::TruncatedExample
            | E::BadExampleLength
            | E::TrailingBytes
            | E::PositionOutOfRange => Some("TensorFileError"),
            E::LayoutsDiffer
            | E::NoDeltas
            | E::UnknownOuterOptimiser
            | E::SlotOutOfRange
            | E::BadBundleName
            | E::NanToInteger
            | E::FsumInfMinusInf => Some("ValueError"),
            E::F32Overflow | E::InfinityToInteger | E::FsumOverflow => Some("OverflowError"),
            E::NoMedian => Some("StatisticsError"),
            E::E6OutOfRange | E::NanInLongSort | E::TooLarge => None,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::TensorError;

    #[test]
    fn messages_are_python_messages() {
        assert_eq!(
            TensorError::Salt.to_string(),
            "salt must be an integer 0..4095"
        );
        assert_eq!(
            TensorError::FsumInfMinusInf.to_string(),
            "-inf + inf in fsum"
        );
        assert_eq!(
            TensorError::F32Overflow.to_string(),
            "float too large to pack with f format"
        );
    }

    #[test]
    fn exception_classes() {
        assert_eq!(
            TensorError::BadSets.python_exception(),
            Some("TensorFileError")
        );
        assert_eq!(
            TensorError::LayoutsDiffer.python_exception(),
            Some("ValueError")
        );
        assert_eq!(
            TensorError::FsumOverflow.python_exception(),
            Some("OverflowError")
        );
        assert_eq!(TensorError::E6OutOfRange.python_exception(), None);
        assert_eq!(TensorError::NanInLongSort.python_exception(), None);
    }
}
