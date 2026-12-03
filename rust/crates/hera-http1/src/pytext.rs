//! Python `str`, `bytes` and `int()` behaviour on ISO-8859-1 text held as bytes.
//!
//! http.client decodes the status line and the header block as ISO-8859-1 before it splits,
//! strips or converts them, so one byte here is one character there. Each function gives the
//! answer Python 3.13 gives for the same text.

/// Python's default limit on the decimal digits `int()` converts
/// (`sys.get_int_max_str_digits()`); more raise `ValueError`.
const INT_MAX_STR_DIGITS: usize = 4300;

/// `str.isspace()` for an ISO-8859-1 character: tab, LF, VT, FF, CR, the four separators
/// 0x1C to 0x1F, space, NEL (0x85) and NO-BREAK SPACE (0xA0). `str.split()` splits on these.
fn is_str_space(byte: u8) -> bool {
    matches!(
        byte,
        b'\t' | b'\n' | 0x0B | 0x0C | b'\r' | 0x1C..=0x1F | b' ' | 0x85 | 0xA0
    )
}

/// C's `isspace` (`Py_ISSPACE`): tab, LF, VT, FF, CR and space. `int()` strips these from
/// `bytes`; note that Rust's `u8::is_ascii_whitespace` leaves out VT.
fn is_c_space(byte: u8) -> bool {
    matches!(byte, b'\t' | b'\n' | 0x0B | 0x0C | b'\r' | b' ')
}

/// The whitespace `int()` strips from a `str`: C's `isspace`, and the non-ASCII characters for
/// which `str.isspace()` is true (NEL and NO-BREAK SPACE). The separators 0x1C to 0x1F are not
/// stripped, although `str.isspace()` is true for them.
fn is_int_space(byte: u8) -> bool {
    is_c_space(byte) || matches!(byte, 0x85 | 0xA0)
}

/// `text.split(None, maxsplit)`: the runs of non-whitespace, in order, but at most `maxsplit`
/// of them; whatever follows is one last item, with its leading whitespace removed and its
/// trailing whitespace kept. Whitespace alone makes no item.
///
/// As in Python's `str.split` (`split_whitespace` in `Objects/stringlib/split.h`):
/// `"a  b c ".split(None, 1)` is `["a", "b c "]`, `"a b ".split(None, 2)` is `["a", "b"]`, and
/// `"a  ".split(None, 1)` is `["a"]`.
pub(crate) fn split_whitespace(text: &[u8], maxsplit: usize) -> Vec<&[u8]> {
    let mut items = Vec::new();
    let mut rest = lstrip(text, is_str_space);
    while !rest.is_empty() {
        if items.len() == maxsplit {
            items.push(rest);
            break;
        }
        let word_len = rest
            .iter()
            .position(|&byte| is_str_space(byte))
            .unwrap_or(rest.len());
        let (word, tail) = rest.split_at_checked(word_len).unwrap_or((rest, &[]));
        items.push(word);
        rest = lstrip(tail, is_str_space);
    }
    items
}

/// `text.lstrip(chars)`: `text` without the leading bytes for which `strip` is true.
pub(crate) fn lstrip(text: &[u8], strip: impl Fn(u8) -> bool) -> &[u8] {
    let mut text = text;
    while let Some((&first, rest)) = text.split_first() {
        if !strip(first) {
            break;
        }
        text = rest;
    }
    text
}

/// `text.rstrip(chars)`: `text` without the trailing bytes for which `strip` is true.
pub(crate) fn rstrip(text: &[u8], strip: impl Fn(u8) -> bool) -> &[u8] {
    let mut text = text;
    while let Some((&last, rest)) = text.split_last() {
        if !strip(last) {
            break;
        }
        text = rest;
    }
    text
}

/// The lines of `text` with their line breaks, as `io.StringIO(newline="").readlines()` gives
/// them (the email parser reads headers this way): a line ends after `\r\n`, after a `\r` not
/// followed by `\n`, or after `\n`. Unlike `str.splitlines`, no other character ends a line.
pub(crate) fn lines_with_breaks(text: &[u8]) -> Vec<&[u8]> {
    let mut lines = Vec::new();
    let mut rest = text;
    while !rest.is_empty() {
        let (line, tail) = rest
            .split_at_checked(first_line_len(rest))
            .unwrap_or((rest, &[]));
        lines.push(line);
        rest = tail;
    }
    lines
}

/// The length of the first line of `text`, its line break included.
fn first_line_len(text: &[u8]) -> usize {
    let Some(at) = text.iter().position(|&byte| byte == b'\r' || byte == b'\n') else {
        return text.len();
    };
    let crlf = text.get(at..).is_some_and(|tail| tail.starts_with(b"\r\n"));
    at.saturating_add(if crlf { 2 } else { 1 })
}

/// `int(text)` for a `str` of ISO-8859-1 characters, in base 10: optional surrounding
/// whitespace (see `is_int_space`), an optional sign, then digits with single underscores
/// between them, at most 4300 digits. Leading zeros are allowed. `None` where Python raises
/// `ValueError`; the value saturates at the bounds of `i64`.
pub(crate) fn int_from_str(text: &[u8]) -> Option<i64> {
    let text = rstrip(lstrip(text, is_int_space), is_int_space);
    let (negative, digits) = split_sign(text);
    let (magnitude, count) = digits_value(digits, 10)?;
    (count <= INT_MAX_STR_DIGITS).then(|| signed(negative, magnitude))
}

/// `int(data, 16)` for `bytes`: optional surrounding ASCII whitespace (see `is_c_space`), an
/// optional sign, an optional `0x` or `0X` prefix that may be followed by one underscore, then
/// hex digits with single underscores between them. `None` where Python raises `ValueError`;
/// the value saturates at the bounds of `i64`.
pub(crate) fn int_from_hex_bytes(data: &[u8]) -> Option<i64> {
    let data = rstrip(lstrip(data, is_c_space), is_c_space);
    let (negative, digits) = split_sign(data);
    let digits = match digits {
        [b'0', b'x' | b'X', rest @ ..] => rest.strip_prefix(b"_").unwrap_or(rest),
        _ => digits,
    };
    let (magnitude, _) = digits_value(digits, 16)?;
    Some(signed(negative, magnitude))
}

/// An optional leading `+` or `-`, and the rest.
fn split_sign(text: &[u8]) -> (bool, &[u8]) {
    match text {
        [b'-', rest @ ..] => (true, rest),
        [b'+', rest @ ..] => (false, rest),
        _ => (false, text),
    }
}

/// The value (saturated) and the number of digits of `digits` in `radix`. `None` unless it is
/// one or more ASCII digits of the radix with single underscores between digits.
fn digits_value(digits: &[u8], radix: u32) -> Option<(u64, usize)> {
    let mut value: u64 = 0;
    let mut count: usize = 0;
    let mut needs_digit = true;
    for &byte in digits {
        if byte == b'_' {
            if needs_digit {
                return None;
            }
            needs_digit = true;
            continue;
        }
        let digit = char::from(byte).to_digit(radix)?;
        value = value
            .saturating_mul(u64::from(radix))
            .saturating_add(u64::from(digit));
        count = count.saturating_add(1);
        needs_digit = false;
    }
    (!needs_digit).then_some((value, count))
}

/// `magnitude` with its sign, saturated to `i64`. `-0` is 0.
fn signed(negative: bool, magnitude: u64) -> i64 {
    if negative {
        0_i64.saturating_sub_unsigned(magnitude)
    } else {
        i64::try_from(magnitude).unwrap_or(i64::MAX)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn split_whitespace_is_str_split() {
        let words = split_whitespace(b" HTTP/1.1\x1c200\xa0OK \r\n", 2);
        assert_eq!(words, [&b"HTTP/1.1"[..], b"200", b"OK \r\n"]);
        assert!(split_whitespace(b" \t\r\n", 2).is_empty());
        assert_eq!(split_whitespace(b"a\x00b", 2), [&b"a\x00b"[..]]);
    }

    #[test]
    fn split_whitespace_keeps_the_rest_after_maxsplit() {
        assert_eq!(split_whitespace(b"a  b c ", 1), [&b"a"[..], b"b c "]);
        assert_eq!(split_whitespace(b"a b ", 2), [&b"a"[..], b"b"]);
        assert_eq!(split_whitespace(b"a  ", 1), [&b"a"[..]]);
        let line = b"HTTP/1.1 200\x1c\r\n";
        assert_eq!(
            split_whitespace(line, 1),
            [&b"HTTP/1.1"[..], b"200\x1c\r\n"]
        );
        assert_eq!(split_whitespace(line, 2), [&b"HTTP/1.1"[..], b"200"]);
        assert_eq!(split_whitespace(b" a b", 0), [&b"a b"[..]]);
    }

    #[test]
    fn strip_takes_only_the_given_characters() {
        let crlf = |byte: u8| byte == b'\r' || byte == b'\n';
        assert_eq!(rstrip(b" a \r\n\r", crlf), b" a ");
        assert_eq!(lstrip(b"\r\n a", crlf), b" a");
        assert_eq!(lstrip(b"\r\n", crlf), b"");
    }

    #[test]
    fn lines_break_at_crlf_cr_and_lf_only() {
        let lines = lines_with_breaks(b"a\r\nb\rc\nd\x0be\x85f\r\r\ng");
        let expected: [&[u8]; 6] = [b"a\r\n", b"b\r", b"c\n", b"d\x0be\x85f\r", b"\r\n", b"g"];
        assert_eq!(lines, expected);
        assert!(lines_with_breaks(b"").is_empty());
    }

    #[test]
    fn int_from_str_follows_python() {
        let cases: [(&[u8], Option<i64>); 16] = [
            (b"42", Some(42)),
            (b" +4_2 ", Some(42)),
            (b"-0", Some(0)),
            (b"-3", Some(-3)),
            (b"0004", Some(4)),
            (b"\x854\xa0", Some(4)),
            (b"\t\x0b4\x0c\r\n", Some(4)),
            (b"\x1c4", None),
            (b"4\x1f", None),
            (b"1__0", None),
            (b"_1", None),
            (b"1_", None),
            (b"0x4", None),
            (b"\xb2", None),
            (b"", None),
            (b"+-1", None),
        ];
        for (text, expected) in cases {
            assert_eq!(int_from_str(text), expected, "{text:?}");
        }
        assert_eq!(int_from_str(b"99999999999999999999999"), Some(i64::MAX));
        assert_eq!(int_from_str(&[b'9'; 4300]), Some(i64::MAX));
        assert_eq!(int_from_str(&[b'0'; 4301]), None);
    }

    #[test]
    fn int_from_hex_bytes_follows_python() {
        let cases: [(&[u8], Option<i64>); 15] = [
            (b"5", Some(5)),
            (b" 5\r\n", Some(5)),
            (b"\x0b5\x0c", Some(5)),
            (b"A", Some(10)),
            (b"0x5", Some(5)),
            (b"0X_5", Some(5)),
            (b"-0x5", Some(-5)),
            (b"1_0", Some(16)),
            (b"00", Some(0)),
            (b"0x", None),
            (b"0x__5", None),
            (b"0_x5", None),
            (b"\xa05", None),
            (b"\x1c5", None),
            (b"- 5", None),
        ];
        for (data, expected) in cases {
            assert_eq!(int_from_hex_bytes(data), expected, "{data:?}");
        }
        assert_eq!(int_from_hex_bytes(&[b'f'; 5000]), Some(i64::MAX));
        assert_eq!(int_from_hex_bytes(b"-ffffffffffffffffffff"), Some(i64::MIN));
    }
}
