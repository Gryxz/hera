//! The parts of `urllib.parse.urlsplit` (Python 3.13.18) that the gateway's URL rules read.

use crate::address::{Parsed, ip_address};

/// Python's default limit on the decimal digits `int()` converts
/// (`sys.get_int_max_str_digits()`). `SplitResult.port` reads the port with `int()`.
const INT_MAX_STR_DIGITS: usize = 4300;

/// The characters whose NFKC form contains one of `/?#@:` (Unicode 15.1, the version of
/// Python 3.13). `_checknetloc` refuses a non-ASCII netloc that holds one of them.
/// `tests/vectors/netcheck/netloc_nfkc.json` is the generated source of this table.
const NFKC_REFUSED: [char; 19] = [
    '\u{2047}', '\u{2048}', '\u{2049}', '\u{2100}', '\u{2101}', '\u{2105}', '\u{2106}', '\u{2a74}',
    '\u{fe13}', '\u{fe16}', '\u{fe55}', '\u{fe56}', '\u{fe5f}', '\u{fe6b}', '\u{ff03}', '\u{ff0f}',
    '\u{ff1a}', '\u{ff1f}', '\u{ff20}',
];

/// A URL split as `urlsplit(url)` splits it, with the `hostname` and `port` attributes already
/// read. The query and fragment are dropped: the rules refuse any URL that has one.
#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct SplitUrl {
    /// `scheme`: lower-cased, or empty when no scheme was found.
    pub(crate) scheme: String,
    /// `netloc`: everything between `//` and the next `/`, `?` or `#`.
    pub(crate) netloc: String,
    /// `path`: what follows the netloc, up to the first `?` or `#`.
    pub(crate) path: String,
    /// `hostname`: `None` when the host is empty; lower-cased up to any `%` zone.
    pub(crate) hostname: Option<String>,
    /// `port`: `None` when the netloc names no port.
    pub(crate) port: Option<u16>,
}

impl SplitUrl {
    /// `urlsplit(url)`, then `.hostname` and `.port`, as each URL rule reads them inside one
    /// `try`. `None` where Python raises `ValueError`: unbalanced or misplaced brackets, an
    /// invalid bracketed host, a netloc that NFKC normalisation would change into one holding
    /// `/?#@:`, or a port that is not 1 to 4300 ASCII digits of value at most 65535.
    pub(crate) fn parse(url: &str) -> Option<Self> {
        let url = remove_unsafe_characters(url);
        let (scheme, rest) = split_scheme(&url);
        let (netloc, rest) = rest.strip_prefix("//").map_or(("", rest), split_netloc);
        if !brackets_are_valid(netloc) || !passes_nfkc_check(netloc) {
            return None;
        }
        let path = rest.split(['#', '?']).next().unwrap_or_default();
        let (raw_hostname, port_text) = host_info(netloc);
        let port = match port_text {
            Some(text) => Some(parse_port(text)?),
            None => None,
        };
        Some(Self {
            scheme,
            netloc: netloc.to_owned(),
            path: path.to_owned(),
            hostname: hostname(raw_hostname),
            port,
        })
    }

    /// Whether `username` or `password` is not `None`: true when the netloc holds an `@`.
    pub(crate) fn has_userinfo(&self) -> bool {
        self.netloc.contains('@')
    }
}

/// The first two steps of `urlsplit`: strip leading C0 control characters and spaces
/// (`_WHATWG_C0_CONTROL_OR_SPACE`), then remove every tab, CR and LF
/// (`_UNSAFE_URL_BYTES_TO_REMOVE`) wherever it is.
fn remove_unsafe_characters(url: &str) -> String {
    url.trim_start_matches(|c: char| c <= ' ')
        .chars()
        .filter(|c| !matches!(c, '\t' | '\r' | '\n'))
        .collect()
}

/// The scheme and the rest: the text before the first `:` is a scheme when it starts with an
/// ASCII letter and holds only ASCII letters, digits, `+`, `-` and `.` (`scheme_chars`).
fn split_scheme(url: &str) -> (String, &str) {
    if let Some((candidate, rest)) = url.split_once(':') {
        let starts_with_letter = candidate
            .chars()
            .next()
            .is_some_and(|c| c.is_ascii_alphabetic());
        let scheme_chars = candidate
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, '+' | '-' | '.'));
        if starts_with_letter && scheme_chars {
            return (candidate.to_ascii_lowercase(), rest);
        }
    }
    (String::new(), url)
}

/// `_splitnetloc(url, 2)`, given the text after `//`: the netloc ends at the first `/`, `?` or
/// `#`.
fn split_netloc(text: &str) -> (&str, &str) {
    text.find(['/', '?', '#'])
        .and_then(|end| text.split_at_checked(end))
        .unwrap_or((text, ""))
}

/// The bracket checks of `urlsplit`: `[` and `]` appear together or not at all, and when they
/// appear the netloc passes `_check_bracketed_netloc`.
fn brackets_are_valid(netloc: &str) -> bool {
    match (netloc.contains('['), netloc.contains(']')) {
        (false, false) => true,
        (true, true) => bracketed_netloc_is_valid(netloc),
        _ => false,
    }
}

/// `_check_bracketed_netloc`: after the last `@`, nothing before `[`, nothing but a `:` port
/// after `]`, and a valid host inside the brackets. Without a `[` there (it was in the
/// userinfo), the text before the first `:` must itself be a valid bracketed host.
fn bracketed_netloc_is_valid(netloc: &str) -> bool {
    let host_and_port = after_last_at(netloc);
    let hostname = match host_and_port.split_once('[') {
        Some((before, _)) if !before.is_empty() => return false,
        Some((_, bracketed)) => {
            let (hostname, after) = bracketed.split_once(']').unwrap_or((bracketed, ""));
            if !after.is_empty() && !after.starts_with(':') {
                return false;
            }
            hostname
        }
        None => host_and_port
            .split_once(':')
            .map_or(host_and_port, |(hostname, _)| hostname),
    };
    bracketed_host_is_valid(hostname)
}

/// `_check_bracketed_host`: an `IPvFuture` literal (`v` + hex digits + `.` + at least one
/// character), or an IPv6 address (a scope is allowed); an IPv4 address is refused.
fn bracketed_host_is_valid(hostname: &str) -> bool {
    if let Some(rest) = hostname.strip_prefix(['v', 'V']) {
        let tail = rest.trim_start_matches(|c: char| c.is_ascii_hexdigit());
        let has_digits = tail.len() < rest.len();
        return has_digits && tail.strip_prefix('.').is_some_and(|tail| !tail.is_empty());
    }
    matches!(ip_address(hostname), Some(Parsed { ip, .. }) if ip.is_ipv6())
}

/// `_checknetloc`: refuses a netloc holding a character whose NFKC form contains one of
/// `/?#@:`. An ASCII netloc always passes.
fn passes_nfkc_check(netloc: &str) -> bool {
    !netloc.chars().any(|c| NFKC_REFUSED.contains(&c))
}

/// `_hostinfo`: the raw host name and the port text (`None` when empty), after the last `@`.
/// A bracketed host ends at the first `]`; the port is what follows the first `:` after it.
fn host_info(netloc: &str) -> (&str, Option<&str>) {
    let hostinfo = after_last_at(netloc);
    let (hostname, port) = match hostinfo.split_once('[') {
        Some((_, bracketed)) => {
            let (hostname, after) = bracketed.split_once(']').unwrap_or((bracketed, ""));
            (hostname, after.split_once(':').map_or("", |(_, port)| port))
        }
        None => hostinfo.split_once(':').unwrap_or((hostinfo, "")),
    };
    (hostname, (!port.is_empty()).then_some(port))
}

/// The text after the last `@` (all of it when there is none), as `netloc.rpartition("@")[2]`.
fn after_last_at(netloc: &str) -> &str {
    netloc.rsplit_once('@').map_or(netloc, |(_, after)| after)
}

/// The `hostname` property: `None` for an empty host, otherwise the host lower-cased up to the
/// first `%`, whose zone keeps its case. Python's `str.lower()` and Rust's `to_lowercase()` both
/// apply full Unicode case mapping; only the ASCII result can change what the rules decide.
fn hostname(raw: &str) -> Option<String> {
    if raw.is_empty() {
        return None;
    }
    Some(match raw.split_once('%') {
        Some((address, zone)) => format!("{}%{zone}", address.to_lowercase()),
        None => raw.to_lowercase(),
    })
}

/// The `port` property for a non-empty port: ASCII digits only (`isdigit() and isascii()`),
/// at most 4300 of them (`int()`), and a value of at most 65535. Leading zeros are allowed.
fn parse_port(text: &str) -> Option<u16> {
    let digits_only = text.bytes().all(|byte| byte.is_ascii_digit());
    if !digits_only || text.len() > INT_MAX_STR_DIGITS {
        return None;
    }
    text.parse().ok()
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde::Deserialize;

    const NFKC_VECTOR: &str = concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/../../../tests/vectors/netcheck/netloc_nfkc.json"
    );

    #[derive(Deserialize)]
    #[serde(deny_unknown_fields)]
    struct NfkcTable {
        code_points: Vec<u32>,
        forbidden: String,
        unicode_version: String,
    }

    #[test]
    fn nfkc_table_is_the_generated_one() {
        let text = std::fs::read_to_string(NFKC_VECTOR).expect("netloc_nfkc.json is readable");
        let table: NfkcTable = serde_json::from_str(&text).expect("netloc_nfkc.json parses");
        let ours: Vec<u32> = NFKC_REFUSED.iter().map(|&c| u32::from(c)).collect();
        assert_eq!(ours, table.code_points);
        assert_eq!(table.forbidden, "/?#@:");
        assert_eq!(table.unicode_version, "15.1.0");
    }

    fn split(url: &str) -> SplitUrl {
        SplitUrl::parse(url).expect("splits")
    }

    #[test]
    fn splits_like_urlsplit() {
        let parts = split(" \x01HTtps://User@[FE80::1%25EtH0]:0443/a/b?q#f");
        assert_eq!(parts.scheme, "https");
        assert_eq!(parts.netloc, "User@[FE80::1%25EtH0]:0443");
        assert_eq!(parts.path, "/a/b");
        assert_eq!(parts.hostname.as_deref(), Some("fe80::1%25EtH0"));
        assert_eq!(parts.port, Some(443));
        assert!(parts.has_userinfo());

        let parts = split("ht\ttps://exa\nmple.com");
        assert_eq!(
            (parts.scheme.as_str(), parts.netloc.as_str()),
            ("https", "example.com")
        );
        assert_eq!((parts.path.as_str(), parts.port), ("", None));

        let parts = split("1http://x/y");
        assert_eq!((parts.scheme.as_str(), parts.netloc.as_str()), ("", ""));
        assert_eq!(parts.path, "1http://x/y");
    }

    #[test]
    fn refuses_what_urlsplit_refuses() {
        for url in [
            "https://[::1/x",
            "https://::1]/x",
            "https://x[::1]/x",
            "https://[::1]x/x",
            "https://[1.2.3.4]/x",
            "https://[v1.]/x",
            "https://exa\u{2100}mple.com/x",
            "https://x:65536/",
            "https://x:+1/",
            "https://x:\u{b2}/",
        ] {
            assert_eq!(SplitUrl::parse(url), None, "{url:?}");
        }
        assert_eq!(split("https://[v1a.x]/").hostname.as_deref(), Some("v1a.x"));
    }
}
