//! Raw frames: a length-prefixed header and a length-prefixed body (DR-RUST-2 section 3.4).
//!
//! This layer knows the lengths and limits only. It does not look inside the header; the
//! [`message`](crate::message) layer does.

use std::io::{Read, Write};

use crate::error::IpcError;

/// The largest header, in bytes. A header is never empty.
pub const MAX_HEADER_LEN: u32 = 65_536;

/// The largest body, in bytes. A body may be empty.
pub const MAX_BODY_LEN: u32 = 16_777_216;

/// One frame as it travels on the pipe, before its header is decoded.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RawFrame {
    /// The header bytes: 1 to [`MAX_HEADER_LEN`] bytes, meant to be a UTF-8 JSON object.
    pub header: Vec<u8>,
    /// The body bytes: 0 to [`MAX_BODY_LEN`] bytes, opaque.
    pub body: Vec<u8>,
}

/// Reads one frame.
///
/// Returns `Ok(None)` when the input ends cleanly before the first byte of a frame: that is how
/// the parent asks for a shutdown. Refuses a stream that ends inside a frame
/// ([`IpcError::Truncated`]), a header length outside `1..=MAX_HEADER_LEN`
/// ([`IpcError::HeaderLength`]) and a body length over [`MAX_BODY_LEN`]
/// ([`IpcError::BodyTooLarge`]). A length is checked before any byte it announces is read, and
/// memory grows only with bytes that actually arrive, so a lying length prefix costs nothing.
///
/// # Errors
///
/// The errors above, and [`IpcError::Io`] when reading fails.
pub fn read_frame(reader: &mut impl Read) -> Result<Option<RawFrame>, IpcError> {
    let Some(header_len) = read_length_prefix(reader)? else {
        return Ok(None);
    };
    check_header_len(u64::from(header_len))?;
    let header = read_exactly(reader, header_len)?;

    let Some(body_len) = read_length_prefix(reader)? else {
        return Err(IpcError::Truncated);
    };
    check_body_len(u64::from(body_len))?;
    let body = read_exactly(reader, body_len)?;

    Ok(Some(RawFrame { header, body }))
}

/// Writes one frame and flushes the writer, so the peer sees the whole frame at once.
///
/// Refuses, before writing anything, a header that is empty or longer than [`MAX_HEADER_LEN`]
/// and a body longer than [`MAX_BODY_LEN`]. It does not look inside the header.
///
/// # Errors
///
/// [`IpcError::HeaderLength`], [`IpcError::BodyTooLarge`], or [`IpcError::Io`] when writing fails.
pub fn write_frame(writer: &mut impl Write, header: &[u8], body: &[u8]) -> Result<(), IpcError> {
    let header_len = checked_length(header.len(), check_header_len)?;
    let body_len = checked_length(body.len(), check_body_len)?;

    writer.write_all(&header_len.to_be_bytes())?;
    writer.write_all(header)?;
    writer.write_all(&body_len.to_be_bytes())?;
    writer.write_all(body)?;
    writer.flush()?;
    Ok(())
}

/// Reads a 4-byte big-endian length. `None` if the input ended before its first byte.
fn read_length_prefix(reader: &mut impl Read) -> Result<Option<u32>, IpcError> {
    let mut bytes = Vec::with_capacity(4);
    reader.by_ref().take(4).read_to_end(&mut bytes)?;
    if bytes.is_empty() {
        return Ok(None);
    }
    let prefix: [u8; 4] = bytes
        .as_slice()
        .try_into()
        .map_err(|_| IpcError::Truncated)?;
    Ok(Some(u32::from_be_bytes(prefix)))
}

/// Reads exactly `len` bytes, or fails with [`IpcError::Truncated`] if the input ends first.
fn read_exactly(reader: &mut impl Read, len: u32) -> Result<Vec<u8>, IpcError> {
    let wanted = u64::from(len);
    let mut bytes = Vec::new();
    let got = reader.by_ref().take(wanted).read_to_end(&mut bytes)?;
    if u64::try_from(got) == Ok(wanted) {
        Ok(bytes)
    } else {
        Err(IpcError::Truncated)
    }
}

fn check_header_len(len: u64) -> Result<(), IpcError> {
    if len == 0 || len > u64::from(MAX_HEADER_LEN) {
        return Err(IpcError::HeaderLength { len });
    }
    Ok(())
}

fn check_body_len(len: u64) -> Result<(), IpcError> {
    if len > u64::from(MAX_BODY_LEN) {
        return Err(IpcError::BodyTooLarge { len });
    }
    Ok(())
}

/// Applies `check` to a buffer length and returns it as the `u32` the length prefix carries.
fn checked_length(len: usize, check: fn(u64) -> Result<(), IpcError>) -> Result<u32, IpcError> {
    // A usize that does not fit in u64 is far over every limit; report it as the largest u64.
    let len = u64::try_from(len).unwrap_or(u64::MAX);
    check(len)?;
    // Both limits fit in u32, so this only fails if a check above is wrong.
    u32::try_from(len).map_err(|_| IpcError::BodyTooLarge { len })
}

#[cfg(test)]
mod tests {
    use super::{MAX_BODY_LEN, MAX_HEADER_LEN, RawFrame, read_frame, write_frame};
    use crate::error::IpcError;
    use proptest::prelude::*;

    fn encode(header: &[u8], body: &[u8]) -> Vec<u8> {
        let mut out = Vec::new();
        write_frame(&mut out, header, body).unwrap();
        out
    }

    /// A frame built by hand, so tests can announce lengths that do not match the bytes.
    fn handmade(header_len: u32, header: &[u8], body_len: u32, body: &[u8]) -> Vec<u8> {
        let mut out = Vec::new();
        out.extend_from_slice(&header_len.to_be_bytes());
        out.extend_from_slice(header);
        out.extend_from_slice(&body_len.to_be_bytes());
        out.extend_from_slice(body);
        out
    }

    fn read_one(bytes: &[u8]) -> Result<Option<RawFrame>, IpcError> {
        read_frame(&mut &bytes[..])
    }

    #[test]
    fn writes_the_documented_layout() {
        let bytes = encode(b"{}", b"abc");
        assert_eq!(
            bytes,
            [0, 0, 0, 2, b'{', b'}', 0, 0, 0, 3, b'a', b'b', b'c']
        );
    }

    #[test]
    fn reads_back_what_it_wrote() {
        let bytes = encode(br#"{"type":"hello","proto":1}"#, b"");
        let frame = read_one(&bytes).unwrap().unwrap();
        assert_eq!(frame.header, br#"{"type":"hello","proto":1}"#);
        assert!(frame.body.is_empty());
    }

    #[test]
    fn reads_consecutive_frames_then_a_clean_end() {
        let mut bytes = encode(b"1", b"first");
        bytes.extend(encode(b"2", b""));
        let mut input = &bytes[..];
        assert_eq!(read_frame(&mut input).unwrap().unwrap().body, b"first");
        assert_eq!(read_frame(&mut input).unwrap().unwrap().header, b"2");
        assert!(read_frame(&mut input).unwrap().is_none());
    }

    #[test]
    fn empty_input_is_a_clean_end() {
        assert!(read_one(b"").unwrap().is_none());
    }

    #[test]
    fn accepts_both_limits_exactly() {
        let header = vec![b' '; MAX_HEADER_LEN as usize];
        let body = vec![7u8; MAX_BODY_LEN as usize];
        let frame = read_one(&encode(&header, &body)).unwrap().unwrap();
        assert_eq!(frame.header.len(), MAX_HEADER_LEN as usize);
        assert_eq!(frame.body.len(), MAX_BODY_LEN as usize);
    }

    #[test]
    fn refuses_an_empty_header_on_read_and_write() {
        let bytes = handmade(0, b"", 0, b"");
        assert!(matches!(
            read_one(&bytes),
            Err(IpcError::HeaderLength { len: 0 })
        ));
        let mut out = Vec::new();
        assert!(matches!(
            write_frame(&mut out, b"", b""),
            Err(IpcError::HeaderLength { len: 0 })
        ));
        assert!(out.is_empty(), "nothing may be written for a refused frame");
    }

    #[test]
    fn refuses_a_header_over_the_limit_without_reading_it() {
        let bytes = handmade(MAX_HEADER_LEN + 1, b"", 0, b"");
        let err = read_one(&bytes).unwrap_err();
        assert!(
            matches!(err, IpcError::HeaderLength { len } if len == u64::from(MAX_HEADER_LEN) + 1)
        );
    }

    #[test]
    fn refuses_a_body_over_the_limit_without_reading_it() {
        let bytes = handmade(2, b"{}", u32::MAX, b"");
        assert!(
            matches!(read_one(&bytes), Err(IpcError::BodyTooLarge { len }) if len == u64::from(u32::MAX))
        );
        let mut out = Vec::new();
        let body = vec![0u8; MAX_BODY_LEN as usize + 1];
        assert!(matches!(
            write_frame(&mut out, b"{}", &body),
            Err(IpcError::BodyTooLarge { .. })
        ));
        assert!(out.is_empty());
    }

    #[test]
    fn refuses_every_kind_of_truncation() {
        let whole = encode(b"{}", b"body");
        // Cut after 1..len-1 bytes: inside the first prefix, the header, the second prefix, the body.
        for cut in 1..whole.len() {
            let result = read_one(&whole[..cut]);
            assert!(
                matches!(result, Err(IpcError::Truncated)),
                "cut at {cut}: {result:?}"
            );
        }
    }

    #[test]
    fn a_lying_length_does_not_allocate_what_it_announces() {
        // Announces the largest body but sends three bytes: refused as truncated, and the
        // reader's buffer only ever held the bytes that arrived.
        let bytes = handmade(2, b"{}", MAX_BODY_LEN, b"abc");
        assert!(matches!(read_one(&bytes), Err(IpcError::Truncated)));
    }

    proptest! {
        #[test]
        fn round_trip(
            header in proptest::collection::vec(any::<u8>(), 1..512),
            body in proptest::collection::vec(any::<u8>(), 0..2048),
        ) {
            let bytes = encode(&header, &body);
            let frame = read_one(&bytes).unwrap().unwrap();
            prop_assert_eq!(frame, RawFrame { header, body });
        }

        #[test]
        fn arbitrary_input_never_panics(bytes in proptest::collection::vec(any::<u8>(), 0..256)) {
            let mut input = &bytes[..];
            // Read until the input ends or is refused; each step must return, never panic.
            while let Ok(Some(_)) = read_frame(&mut input) {}
        }

        #[test]
        fn a_frame_followed_by_garbage_still_reads_the_frame(
            body in proptest::collection::vec(any::<u8>(), 0..64),
            garbage in proptest::collection::vec(any::<u8>(), 1..64),
        ) {
            let mut bytes = encode(b"{}", &body);
            bytes.extend_from_slice(&garbage);
            let mut input = &bytes[..];
            let first = read_frame(&mut input).unwrap().unwrap();
            prop_assert_eq!(first.body, body);
        }
    }
}
