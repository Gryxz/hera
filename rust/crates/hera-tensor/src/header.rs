//! The strict reader for file headers, and the canonical header writers.
//!
//! The reader mirrors `json.loads` exactly as `tensorfile._parse` configures it (the C scanner
//! of `CPython` 3.13 in `Modules/_json.c`, with three hooks), because which refusal a malformed
//! header gets depends on the order in which Python meets the problems:
//!
//! - a fraction, an exponent, `NaN`, `Infinity` or `-Infinity` is refused as "non-integer number"
//!   as soon as it is read (`parse_float` and `parse_constant`);
//! - a repeated key is refused as "duplicate key" when its object closes (`object_pairs_hook`);
//! - every other problem is "header is not ASCII JSON": bytes outside ASCII, a syntax error, an
//!   integer of more than 4300 digits (Python's `int` limit), or containers nested more than
//!   [`MAX_DEPTH`] deep.
//!
//! Integers of any length up to 4300 digits are read; the callers' range checks refuse them later.
//! Strings are sequences of code points as in Python, so `"\ud800"` and `"\ud801"` are two
//! different keys while a surrogate pair is one character.

use std::collections::BTreeSet;
use std::fmt;

use crate::TensorError;

/// The deepest nesting of arrays and objects the reader accepts. The limit of `CPython` depends on
/// the platform and the call depth; the vectors test depths far on either side of both.
pub(crate) const MAX_DEPTH: usize = 1000;

/// Python's limit on the digits of an integer read from text (`sys.get_int_max_str_digits()`).
const MAX_INT_DIGITS: usize = 4300;

/// A header value as `json.loads` returns it under `_parse`'s hooks: there are no floats, and
/// objects have no repeated keys.
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) enum Value {
    /// `null`.
    Null,
    /// `true` or `false`.
    Bool(bool),
    /// An integer of any length.
    Int(Int),
    /// A string.
    Str(PyStr),
    /// An array.
    List(Vec<Value>),
    /// An object, its members in the order written.
    Object(Vec<(PyStr, Value)>),
}

impl Value {
    /// The value if it is a string equal to `text` (Python's `value == text`).
    pub(crate) fn is_str(&self, text: &str) -> bool {
        matches!(self, Value::Str(s) if s.is_ascii_text(text))
    }

    /// The string as Rust text when the value is a string of ASCII characters only.
    pub(crate) fn as_ascii_str(&self) -> Option<String> {
        match self {
            Value::Str(s) => s.to_ascii(),
            _ => None,
        }
    }

    /// The value as `i64` when it is an integer (not a bool) that fits; `None` for anything else.
    pub(crate) fn as_i64(&self) -> Option<i64> {
        match self {
            Value::Int(n) => n.to_i64(),
            _ => None,
        }
    }
}

/// An integer, kept as the decimal text Python's `str(int)` gives for it.
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct Int(String);

impl Int {
    /// The value, when it fits `i64`.
    pub(crate) fn to_i64(&self) -> Option<i64> {
        self.0.parse().ok()
    }

    /// The value, when it is not negative and fits `u64`.
    pub(crate) fn to_u64(&self) -> Option<u64> {
        self.0.parse().ok()
    }

    /// Whether the value is below zero.
    pub(crate) fn is_negative(&self) -> bool {
        self.0.starts_with('-')
    }
}

impl From<usize> for Int {
    fn from(n: usize) -> Self {
        Int(n.to_string())
    }
}

impl fmt::Display for Int {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

/// A string as Python holds it: a sequence of code points, where a lone surrogate is a code point
/// of its own.
#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord)]
pub(crate) struct PyStr(Vec<u32>);

impl PyStr {
    /// Whether the string equals the ASCII text `text`.
    fn is_ascii_text(&self, text: &str) -> bool {
        self.0.iter().copied().eq(text.bytes().map(u32::from))
    }

    /// The string as Rust text when every code point is ASCII.
    fn to_ascii(&self) -> Option<String> {
        self.0
            .iter()
            .map(|&c| u8::try_from(c).ok().filter(u8::is_ascii).map(char::from))
            .collect()
    }
}

/// Reads a header as `_parse` does: `json.loads(raw.decode("ascii"), object_pairs_hook=_no_dupes,
/// parse_float=_refuse_number, parse_constant=_refuse_number)`.
///
/// Refuses as described in the module documentation.
pub(crate) fn parse(raw: &[u8]) -> Result<Value, TensorError> {
    if !raw.is_ascii() {
        return Err(TensorError::NotAsciiJson);
    }
    let mut reader = Reader {
        rest: raw,
        depth: 0,
    };
    reader.skip_whitespace();
    let value = reader.value()?;
    reader.skip_whitespace();
    if !reader.rest.is_empty() {
        return Err(TensorError::NotAsciiJson);
    }
    Ok(value)
}

/// A cursor over the header text.
struct Reader<'a> {
    rest: &'a [u8],
    depth: usize,
}

impl<'a> Reader<'a> {
    fn peek(&self) -> Option<u8> {
        self.rest.first().copied()
    }

    fn next_byte(&mut self) -> Option<u8> {
        let (&first, rest) = self.rest.split_first()?;
        self.rest = rest;
        Some(first)
    }

    /// Consumes `byte` if it comes next.
    fn eat(&mut self, byte: u8) -> bool {
        self.eat_text(&[byte])
    }

    /// Consumes `text` if it comes next.
    fn eat_text(&mut self, text: &[u8]) -> bool {
        match self.rest.strip_prefix(text) {
            Some(rest) => {
                self.rest = rest;
                true
            }
            None => false,
        }
    }

    /// Consumes the longest prefix whose bytes all satisfy `keep`, and returns it.
    fn take_while(&mut self, keep: impl Fn(&u8) -> bool) -> &'a [u8] {
        let n = self.rest.iter().take_while(|b| keep(b)).count();
        let (taken, rest) = self.rest.split_at_checked(n).unwrap_or((&[], self.rest));
        self.rest = rest;
        taken
    }

    /// JSON whitespace: space, tab, line feed, carriage return.
    fn skip_whitespace(&mut self) {
        self.take_while(|b| matches!(b, b' ' | b'\t' | b'\n' | b'\r'));
    }

    fn expect(&mut self, byte: u8) -> Result<(), TensorError> {
        if self.eat(byte) {
            Ok(())
        } else {
            Err(TensorError::NotAsciiJson)
        }
    }

    /// `scan_once`: one value of any kind, starting at the current byte.
    fn value(&mut self) -> Result<Value, TensorError> {
        if self.eat(b'"') {
            return self.string().map(Value::Str);
        }
        if self.eat(b'{') {
            return self.nested(Self::object);
        }
        if self.eat(b'[') {
            return self.nested(Self::list);
        }
        if self.eat_text(b"null") {
            return Ok(Value::Null);
        }
        if self.eat_text(b"true") {
            return Ok(Value::Bool(true));
        }
        if self.eat_text(b"false") {
            return Ok(Value::Bool(false));
        }
        if [&b"NaN"[..], b"Infinity", b"-Infinity"]
            .iter()
            .any(|constant| self.rest.starts_with(constant))
        {
            return Err(TensorError::NonIntegerNumber);
        }
        self.number()
    }

    /// Runs `read` one level deeper, refusing nesting beyond [`MAX_DEPTH`] as Python refuses
    /// nesting beyond its recursion limit.
    fn nested(
        &mut self,
        read: fn(&mut Self) -> Result<Value, TensorError>,
    ) -> Result<Value, TensorError> {
        if self.depth >= MAX_DEPTH {
            return Err(TensorError::NotAsciiJson);
        }
        self.depth = self.depth.saturating_add(1);
        let value = read(self);
        self.depth = self.depth.saturating_sub(1);
        value
    }

    /// `_parse_object`, after the `{`. Repeated keys are refused once the object is closed.
    fn object(&mut self) -> Result<Value, TensorError> {
        let mut members = Vec::new();
        self.skip_whitespace();
        if !self.eat(b'}') {
            loop {
                self.expect(b'"')?;
                let key = self.string()?;
                self.skip_whitespace();
                self.expect(b':')?;
                self.skip_whitespace();
                members.push((key, self.value()?));
                self.skip_whitespace();
                if self.eat(b'}') {
                    break;
                }
                self.expect(b',')?;
                self.skip_whitespace();
            }
        }
        no_dupes(members)
    }

    /// `_parse_array`, after the `[`.
    fn list(&mut self) -> Result<Value, TensorError> {
        let mut items = Vec::new();
        self.skip_whitespace();
        if !self.eat(b']') {
            loop {
                items.push(self.value()?);
                self.skip_whitespace();
                if self.eat(b']') {
                    break;
                }
                self.expect(b',')?;
                self.skip_whitespace();
            }
        }
        Ok(Value::List(items))
    }

    /// `_match_number`: an optional minus, then `0` or a non-zero digit and more digits. A
    /// following `.digit` or exponent makes it a float, which is refused.
    fn number(&mut self) -> Result<Value, TensorError> {
        let negative = self.eat(b'-');
        let digits = if self.eat(b'0') {
            "0"
        } else if self.peek().is_some_and(|b| matches!(b, b'1'..=b'9')) {
            ascii_text(self.take_while(u8::is_ascii_digit))
        } else {
            return Err(TensorError::NotAsciiJson);
        };
        if self.at_fraction() || self.at_exponent() {
            return Err(TensorError::NonIntegerNumber);
        }
        if digits.len() > MAX_INT_DIGITS {
            return Err(TensorError::NotAsciiJson);
        }
        // `str(int("-0"))` is "0"; no other integer literal differs from Python's text for it.
        let text = if negative && digits != "0" {
            format!("-{digits}")
        } else {
            digits.to_owned()
        };
        Ok(Value::Int(Int(text)))
    }

    /// A `.` followed by a digit.
    fn at_fraction(&self) -> bool {
        matches!(self.rest, [b'.', d, ..] if d.is_ascii_digit())
    }

    /// `e` or `E`, an optional sign, and at least one digit. Without the digit Python reads the
    /// integer alone and then fails on the `e`.
    fn at_exponent(&self) -> bool {
        match self.rest {
            [b'e' | b'E', b'+' | b'-', d, ..] | [b'e' | b'E', d, ..] => d.is_ascii_digit(),
            _ => false,
        }
    }

    /// `scanstring` in strict mode, after the opening quote: refuses control characters, unknown
    /// escapes and a missing closing quote.
    fn string(&mut self) -> Result<PyStr, TensorError> {
        let mut out = Vec::new();
        loop {
            match self.next_byte().ok_or(TensorError::NotAsciiJson)? {
                b'"' => return Ok(PyStr(out)),
                b'\\' => out.push(self.escape()?),
                byte if byte < 0x20 => return Err(TensorError::NotAsciiJson),
                byte => out.push(u32::from(byte)),
            }
        }
    }

    /// One escape, after the backslash.
    fn escape(&mut self) -> Result<u32, TensorError> {
        let byte = match self.next_byte() {
            Some(b'u') => return self.unicode_escape(),
            Some(b @ (b'"' | b'\\' | b'/')) => b,
            Some(b'b') => 0x08,
            Some(b'f') => 0x0c,
            Some(b'n') => b'\n',
            Some(b'r') => b'\r',
            Some(b't') => b'\t',
            _ => return Err(TensorError::NotAsciiJson),
        };
        Ok(u32::from(byte))
    }

    /// `\uXXXX`, after the `u`. A high surrogate directly followed by a `\u` escape reads that
    /// escape too: a low surrogate joins it into one character, invalid hex digits are refused,
    /// and anything else leaves the high surrogate alone (the second escape is then read again
    /// on its own).
    fn unicode_escape(&mut self) -> Result<u32, TensorError> {
        let first = self.hex4()?;
        if (0xd800..0xdc00).contains(&first)
            && let Some(after) = self.rest.strip_prefix(b"\\u")
        {
            let mut ahead = Reader {
                rest: after,
                depth: self.depth,
            };
            let second = ahead.hex4()?;
            if let Some(Ok(joined)) = char::decode_utf16([first, second]).next() {
                self.rest = ahead.rest;
                return Ok(u32::from(joined));
            }
        }
        Ok(u32::from(first))
    }

    /// Four hexadecimal digits, either case.
    fn hex4(&mut self) -> Result<u16, TensorError> {
        let (digits, rest) = self
            .rest
            .split_first_chunk::<4>()
            .ok_or(TensorError::NotAsciiJson)?;
        let text = std::str::from_utf8(digits).map_err(|_| TensorError::NotAsciiJson)?;
        if !digits.iter().all(u8::is_ascii_hexdigit) {
            return Err(TensorError::NotAsciiJson);
        }
        let code = u16::from_str_radix(text, 16).map_err(|_| TensorError::NotAsciiJson)?;
        self.rest = rest;
        Ok(code)
    }
}

/// Text of bytes already known to be ASCII digits.
fn ascii_text(bytes: &[u8]) -> &str {
    std::str::from_utf8(bytes).unwrap_or_default()
}

/// Mirrors `tensorfile._no_dupes`: the object, unless a key repeats.
fn no_dupes(members: Vec<(PyStr, Value)>) -> Result<Value, TensorError> {
    let mut seen = BTreeSet::new();
    if members.iter().all(|(key, _)| seen.insert(key)) {
        Ok(Value::Object(members))
    } else {
        Err(TensorError::DuplicateKey)
    }
}

/// The values of an object's members named `names`, in that order, when the object has exactly
/// those keys (Python's `set(obj) != {...}` test); `None` otherwise.
pub(crate) fn exact_fields<'v, const N: usize>(
    members: &'v [(PyStr, Value)],
    names: [&str; N],
) -> Option<[&'v Value; N]> {
    if members.len() != N {
        return None;
    }
    let mut found = [&Value::Null; N];
    for (slot, name) in found.iter_mut().zip(names) {
        *slot = members
            .iter()
            .find(|(key, _)| key.is_ascii_text(name))
            .map(|(_, value)| value)?;
    }
    Some(found)
}

/// Mirrors `tensorfile._header`: `json.dumps({"dtype": "f32", "salt": salt, "tensors": [[name,
/// shape], ...]}, sort_keys=True, separators=(",", ":"))`. The names are checked tensor names,
/// which JSON writes without escapes.
pub(crate) fn tensor_header(layout: &[(String, Vec<u32>)], salt: u16) -> String {
    let entries: Vec<String> = layout
        .iter()
        .map(|(name, shape)| {
            let dims: Vec<String> = shape.iter().map(u32::to_string).collect();
            format!("[\"{name}\",[{}]]", dims.join(","))
        })
        .collect();
    format!(
        "{{\"dtype\":\"f32\",\"salt\":{salt},\"tensors\":[{}]}}",
        entries.join(",")
    )
}

/// Mirrors `tensorfile._token_header`: `json.dumps({"salt": salt, "sets": [[name, count], ...]},
/// sort_keys=True, separators=(",", ":"))`. The names are members of `SETS`.
pub(crate) fn token_header(counts: &[(&str, Int)], salt: u16) -> String {
    let entries: Vec<String> = counts
        .iter()
        .map(|(name, count)| format!("[\"{name}\",{count}]"))
        .collect();
    format!("{{\"salt\":{salt},\"sets\":[{}]}}", entries.join(","))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn int(text: &str) -> Value {
        Value::Int(Int(text.to_owned()))
    }

    fn string(text: &str) -> PyStr {
        PyStr(text.chars().map(u32::from).collect())
    }

    #[test]
    fn reads_the_canonical_header() {
        let value = parse(br#"{"dtype":"f32","salt":7,"tensors":[["a",[2,3]]]}"#).unwrap();
        let Value::Object(members) = value else {
            panic!("not an object")
        };
        let [dtype, salt, tensors] = exact_fields(&members, ["dtype", "salt", "tensors"]).unwrap();
        assert!(dtype.is_str("f32"));
        assert_eq!(salt, &int("7"));
        assert_eq!(
            tensors,
            &Value::List(vec![Value::List(vec![
                Value::Str(string("a")),
                Value::List(vec![int("2"), int("3")]),
            ])])
        );
    }

    #[test]
    fn whitespace_literals_and_negative_zero() {
        let value = parse(b" [ true , false , null , -0 , -12 ] \r\n").unwrap();
        assert_eq!(
            value,
            Value::List(vec![
                Value::Bool(true),
                Value::Bool(false),
                Value::Null,
                int("0"),
                int("-12"),
            ])
        );
    }

    #[test]
    fn floats_and_constants_are_non_integer() {
        for text in [
            &b"1.5"[..],
            b"1e5",
            b"1E+5",
            b"-0.0",
            b"NaN",
            b"Infinity",
            b"-Infinity",
        ] {
            assert_eq!(parse(text), Err(TensorError::NonIntegerNumber), "{text:?}");
        }
    }

    #[test]
    fn syntax_errors() {
        for text in [
            &b""[..],
            b"1.",
            b"1e",
            b"1e+",
            b"01",
            b"-",
            b"tru",
            b"[1,]",
            b"{\"a\":1,}",
            b"{'a':1}",
            b"\"\\x\"",
            b"\"\\u12\"",
            b"\"a",
            b"\"\x01\"",
            b"[] []",
        ] {
            assert_eq!(parse(text), Err(TensorError::NotAsciiJson), "{text:?}");
        }
    }

    #[test]
    fn first_problem_in_reading_order_wins() {
        assert_eq!(
            parse(br#"{"a":1,"a":1.5}"#),
            Err(TensorError::NonIntegerNumber)
        );
        assert_eq!(
            parse(br#"{"a":{"b":1,"b":2},"c":1.5}"#),
            Err(TensorError::DuplicateKey)
        );
        assert_eq!(parse(br#"{"a":1,"a":2"#), Err(TensorError::NotAsciiJson));
        assert_eq!(parse(b"[1.5"), Err(TensorError::NonIntegerNumber));
    }

    #[test]
    fn surrogates() {
        assert!(parse(br#"{"\ud800":1,"\ud801":1}"#).is_ok());
        assert_eq!(
            parse(br#"{"\ud83d\ude00":1,"\uD83D\uDE00":1}"#),
            Err(TensorError::DuplicateKey)
        );
        assert_eq!(
            parse(br#""\ud83d\ude00""#).unwrap(),
            Value::Str(PyStr(vec![0x1f600]))
        );
        assert_eq!(
            parse(br#""\ud800\u0041""#).unwrap(),
            Value::Str(PyStr(vec![0xd800, 0x41]))
        );
        assert_eq!(parse(br#""\ud800\uzzzz""#), Err(TensorError::NotAsciiJson));
    }

    #[test]
    fn integer_digit_limit() {
        let ok = "9".repeat(MAX_INT_DIGITS);
        assert!(parse(ok.as_bytes()).is_ok());
        assert!(parse(format!("-{ok}").as_bytes()).is_ok());
        let long = "9".repeat(MAX_INT_DIGITS + 1);
        assert_eq!(parse(long.as_bytes()), Err(TensorError::NotAsciiJson));
    }

    #[test]
    fn nesting_limit() {
        let deep = |n: usize| format!("{}{}", "[".repeat(n), "]".repeat(n));
        assert!(parse(deep(MAX_DEPTH).as_bytes()).is_ok());
        assert_eq!(
            parse(deep(MAX_DEPTH + 1).as_bytes()),
            Err(TensorError::NotAsciiJson)
        );
    }

    #[test]
    fn writers_are_canonical() {
        let layout = vec![("a".to_owned(), vec![2, 3]), ("b".to_owned(), vec![1])];
        assert_eq!(
            tensor_header(&layout, 9),
            r#"{"dtype":"f32","salt":9,"tensors":[["a",[2,3]],["b",[1]]]}"#
        );
        assert_eq!(
            tensor_header(&[], 0),
            r#"{"dtype":"f32","salt":0,"tensors":[]}"#
        );
        let counts = [("train", Int::from(2)), ("heldout", Int::from(0))];
        assert_eq!(
            token_header(&counts, 4095),
            r#"{"salt":4095,"sets":[["train",2],["heldout",0]]}"#
        );
    }
}
