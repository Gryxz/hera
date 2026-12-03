//! Address parsing and classification.
//!
//! The parser accepts exactly what `ipaddress.ip_address` (Python 3.13.18) accepts. It is
//! written out here rather than borrowed from `std::net`, whose parser refuses the `%scope`
//! suffixes Python accepts and was never meant to follow Python. The properties and the two
//! classifiers mirror `ipaddress` and `gateway.py` line by line.

use std::net::{IpAddr, Ipv4Addr, Ipv6Addr};

use crate::error::NetcheckError;
use crate::networks::{
    V4_LINK_LOCAL, V4_LOOPBACK, V4_MULTICAST, V4_PRIVATE, V4_PRIVATE_EXCEPTIONS, V4_RESERVED,
    V4_SHARED, V4_THIS_NETWORK, V4_UNSPECIFIED, V6_LINK_LOCAL, V6_MULTICAST, V6_NAT64, V6_PRIVATE,
    V6_PRIVATE_EXCEPTIONS, V6_RESERVED,
};

/// The most characters `_BaseV6._ip_int_from_string` accepts in an IPv6 address (scope excluded).
const MAX_IPV6_CHARS: usize = 45;

/// The most `:`-separated parts an IPv6 address may have, counting an IPv4 suffix as two:
/// eight groups plus the one extra empty part that a leading or trailing `::` makes.
const MAX_IPV6_PARTS: usize = 9;

/// The number of 16-bit groups in an IPv6 address (`_HEXTET_COUNT`).
const GROUPS: usize = 8;

/// One `:`-separated part of an IPv6 address.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Part {
    /// Nothing between two colons, or before the first or after the last: half of a `::`.
    Empty,
    /// One to four hex digits.
    Group(u16),
}

/// An address as `ipaddress.ip_address` returns it.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) struct Parsed {
    /// The address, without its scope.
    pub(crate) ip: IpAddr,
    /// Whether the text carried a `%scope` suffix (IPv6 only).
    pub(crate) scoped: bool,
}

/// `ipaddress.ip_address(text)`: an IPv4 address, else an IPv6 address with an optional scope.
/// `None` where Python raises `ValueError`.
pub(crate) fn ip_address(text: &str) -> Option<Parsed> {
    if let Some(ip) = parse_ipv4(text) {
        return Some(Parsed {
            ip: IpAddr::V4(ip),
            scoped: false,
        });
    }
    parse_scoped_ipv6(text)
}

/// `IPv4Address(text)`: exactly four dot-separated octets.
fn parse_ipv4(text: &str) -> Option<Ipv4Addr> {
    let mut parts = text.split('.');
    let mut octets = [0_u8; 4];
    for octet in &mut octets {
        *octet = parse_octet(parts.next()?)?;
    }
    parts.next().is_none().then_some(Ipv4Addr::from(octets))
}

/// `IPv4Address._parse_octet`: one to three ASCII digits, no leading zero, at most 255.
fn parse_octet(text: &str) -> Option<u8> {
    let digits_only = !text.is_empty() && text.bytes().all(|byte| byte.is_ascii_digit());
    let leading_zero = text.len() > 1 && text.starts_with('0');
    if !digits_only || text.len() > 3 || leading_zero {
        return None;
    }
    text.parse().ok()
}

/// `IPv6Address(text)`: refuses any `/`, splits off a `%scope` (which must be non-empty and hold
/// no second `%`), then parses the address part.
fn parse_scoped_ipv6(text: &str) -> Option<Parsed> {
    if text.contains('/') {
        return None;
    }
    let (address, scoped) = match text.split_once('%') {
        Some((_, scope)) if scope.is_empty() || scope.contains('%') => return None,
        Some((address, _)) => (address, true),
        None => (text, false),
    };
    let ip = parse_ipv6(address)?;
    Some(Parsed {
        ip: IpAddr::V6(ip),
        scoped,
    })
}

/// `_BaseV6._ip_int_from_string`: at most 45 characters, at least two colons, an optional IPv4
/// suffix, and at most one `::`.
fn parse_ipv6(text: &str) -> Option<Ipv6Addr> {
    if text.is_empty() || text.chars().count() > MAX_IPV6_CHARS {
        return None;
    }
    let parts = ipv6_parts(text)?;
    let groups: [u16; GROUPS] = expand_double_colon(&parts)?.try_into().ok()?;
    Some(Ipv6Addr::from(groups))
}

/// The `:`-separated parts of `text`, with an IPv4 suffix replaced by the two groups it stands
/// for. `None` if a part is neither empty nor 1 to 4 hex digits, or if there are fewer than 3
/// or more than 9 parts.
fn ipv6_parts(text: &str) -> Option<Vec<Part>> {
    let mut pieces: Vec<&str> = text.split(':').collect();
    if pieces.len() < 3 {
        return None;
    }
    let ipv4_suffix = match pieces.last() {
        Some(last) if last.contains('.') => Some(parse_ipv4(last)?),
        _ => None,
    };
    if ipv4_suffix.is_some() {
        pieces.pop();
    }
    let mut parts = pieces
        .into_iter()
        .map(parse_part)
        .collect::<Option<Vec<_>>>()?;
    if let Some(ipv4) = ipv4_suffix {
        let [a, b, c, d] = ipv4.octets();
        parts.push(Part::Group(u16::from_be_bytes([a, b])));
        parts.push(Part::Group(u16::from_be_bytes([c, d])));
    }
    (parts.len() <= MAX_IPV6_PARTS).then_some(parts)
}

/// One part: empty, or `_BaseV6._parse_hextet`'s one to four ASCII hex digits.
fn parse_part(text: &str) -> Option<Part> {
    if text.is_empty() {
        return Some(Part::Empty);
    }
    if text.len() > 4 || !text.bytes().all(|byte| byte.is_ascii_hexdigit()) {
        return None;
    }
    u16::from_str_radix(text, 16).ok().map(Part::Group)
}

/// The groups of `parts`, with `::` expanded into zeros.
///
/// Mirrors the `skip_index` logic of `_ip_int_from_string`: one empty part away from both ends
/// marks `::`; a second one is refused; an empty first or last part is allowed only as the outer
/// half of that `::`; and `::` must stand for at least one group. Without `::`, every part must
/// be a group. The caller checks that eight groups result.
fn expand_double_colon(parts: &[Part]) -> Option<Vec<u16>> {
    let last = parts.len().checked_sub(1)?;
    let mut gaps = (1..last).filter(|&index| parts.get(index) == Some(&Part::Empty));
    let Some(gap) = gaps.next() else {
        return groups_only(parts);
    };
    if gaps.next().is_some() {
        return None;
    }
    let (before, rest) = parts.split_at_checked(gap)?;
    let before = side_of_double_colon(before)?;
    let after = side_of_double_colon(rest.get(1..)?)?;
    let zeros = GROUPS.checked_sub(before.len())?.checked_sub(after.len())?;
    if zeros == 0 {
        return None;
    }
    Some([before, vec![0; zeros], after].concat())
}

/// One side of `::`. `[Empty]` is the outer half of a leading or trailing `::` and holds no
/// group; anything else must be groups only.
fn side_of_double_colon(parts: &[Part]) -> Option<Vec<u16>> {
    if parts == [Part::Empty] {
        return Some(Vec::new());
    }
    groups_only(parts)
}

/// The values of `parts`, or `None` if one of them is empty.
fn groups_only(parts: &[Part]) -> Option<Vec<u16>> {
    parts
        .iter()
        .map(|part| match part {
            Part::Group(value) => Some(*value),
            Part::Empty => None,
        })
        .collect()
}

/// Parses `text` as an IP address, accepting exactly what `ipaddress.ip_address` accepts.
///
/// This is not `str::parse::<IpAddr>`: it follows Python on every input the vectors cover
/// (leading zeros, IPv4 suffixes, `::` placement, length limits, `%scope` suffixes).
///
/// # Errors
///
/// [`NetcheckError::NotAnAddress`] where Python raises `ValueError`, and
/// [`NetcheckError::Scoped`] for an IPv6 address with a `%scope` suffix, which Python accepts but
/// the gateway never connects to.
pub fn parse_address(text: &str) -> Result<IpAddr, NetcheckError> {
    match ip_address(text) {
        None => Err(NetcheckError::NotAnAddress),
        Some(parsed) if parsed.scoped => Err(NetcheckError::Scoped),
        Some(parsed) => Ok(parsed.ip),
    }
}

// ---- the properties of `ipaddress` -----------------------------------------------------------
//
// In Python 3.13 every property of an IPv4-mapped IPv6 address (`::ffff:a.b.c.d`) is the
// property of the IPv4 address it carries, so each function below first takes that form.

/// The address `ipaddress` judges `ip` as: the IPv4 address of an IPv4-mapped IPv6 address,
/// otherwise `ip` itself.
fn judged_as(ip: IpAddr) -> IpAddr {
    match ip {
        IpAddr::V6(v6) => v6.to_ipv4_mapped().map_or(ip, IpAddr::V4),
        IpAddr::V4(_) => ip,
    }
}

/// `IPv4Address.is_private` and `IPv6Address.is_private`: inside a not-globally-reachable block
/// and outside its exceptions.
pub(crate) fn is_private(ip: IpAddr) -> bool {
    match judged_as(ip) {
        IpAddr::V4(v4) => {
            V4_PRIVATE.iter().any(|net| net.contains(v4))
                && !V4_PRIVATE_EXCEPTIONS.iter().any(|net| net.contains(v4))
        }
        IpAddr::V6(v6) => {
            V6_PRIVATE.iter().any(|net| net.contains(v6))
                && !V6_PRIVATE_EXCEPTIONS.iter().any(|net| net.contains(v6))
        }
    }
}

/// `IPv4Address.is_global` and `IPv6Address.is_global`: not private, and for IPv4 also not in
/// the shared address space `100.64.0.0/10`.
pub(crate) fn is_global(ip: IpAddr) -> bool {
    match judged_as(ip) {
        IpAddr::V4(v4) => !V4_SHARED.contains(v4) && !is_private(ip),
        IpAddr::V6(_) => !is_private(ip),
    }
}

/// `is_loopback`: `127.0.0.0/8`, or `::1`.
pub(crate) fn is_loopback(ip: IpAddr) -> bool {
    match judged_as(ip) {
        IpAddr::V4(v4) => V4_LOOPBACK.contains(v4),
        IpAddr::V6(v6) => v6 == Ipv6Addr::LOCALHOST,
    }
}

/// `is_link_local`: `169.254.0.0/16`, or `fe80::/10`.
pub(crate) fn is_link_local(ip: IpAddr) -> bool {
    match judged_as(ip) {
        IpAddr::V4(v4) => V4_LINK_LOCAL.contains(v4),
        IpAddr::V6(v6) => V6_LINK_LOCAL.contains(v6),
    }
}

/// `is_multicast`: `224.0.0.0/4`, or `ff00::/8`.
pub(crate) fn is_multicast(ip: IpAddr) -> bool {
    match judged_as(ip) {
        IpAddr::V4(v4) => V4_MULTICAST.contains(v4),
        IpAddr::V6(v6) => V6_MULTICAST.contains(v6),
    }
}

/// `is_reserved`: `240.0.0.0/4`, or one of the unassigned IPv6 blocks.
pub(crate) fn is_reserved(ip: IpAddr) -> bool {
    match judged_as(ip) {
        IpAddr::V4(v4) => V4_RESERVED.contains(v4),
        IpAddr::V6(v6) => V6_RESERVED.iter().any(|net| net.contains(v6)),
    }
}

/// `is_unspecified`: `0.0.0.0`, or `::`.
pub(crate) fn is_unspecified(ip: IpAddr) -> bool {
    match judged_as(ip) {
        IpAddr::V4(v4) => v4 == V4_UNSPECIFIED,
        IpAddr::V6(v6) => v6 == Ipv6Addr::UNSPECIFIED,
    }
}

// ---- gateway.py ---------------------------------------------------------------------------

/// The IPv4 address an IPv6 address carries, if any, else `address` unchanged.
///
/// Mirrors `_ipv4_form` in `gateway.py`: an IPv4-mapped address (`::ffff:a.b.c.d`), a 6to4
/// address (`2002::/16`), a Teredo address (`2001::/32`, whose client address is returned)
/// and a NAT64 address (`64:ff9b::/96`) are judged as the IPv4 address they carry, checked in
/// that order.
#[must_use]
pub fn ipv4_form(address: IpAddr) -> IpAddr {
    let IpAddr::V6(v6) = address else {
        return address;
    };
    let carried = v6
        .to_ipv4_mapped()
        .or_else(|| sixtofour(v6))
        .or_else(|| teredo_client(v6))
        .or_else(|| nat64(v6));
    carried.map_or(address, IpAddr::V4)
}

/// `IPv6Address.sixtofour`: the IPv4 address in bits 16 to 47 of a `2002::/16` address.
fn sixtofour(v6: Ipv6Addr) -> Option<Ipv4Addr> {
    let [0x20, 0x02, a, b, c, d, ..] = v6.octets() else {
        return None;
    };
    Some(Ipv4Addr::new(a, b, c, d))
}

/// `IPv6Address.teredo[1]`: the client of a `2001::/32` (Teredo) address, the last 32 bits
/// inverted.
fn teredo_client(v6: Ipv6Addr) -> Option<Ipv4Addr> {
    let [0x20, 0x01, 0x00, 0x00, .., a, b, c, d] = v6.octets() else {
        return None;
    };
    Some(Ipv4Addr::new(!a, !b, !c, !d))
}

/// The NAT64 branch of `_ipv4_form`: the last 32 bits of a `64:ff9b::/96` address.
fn nat64(v6: Ipv6Addr) -> Option<Ipv4Addr> {
    let [.., a, b, c, d] = v6.octets();
    V6_NAT64.contains(v6).then_some(Ipv4Addr::new(a, b, c, d))
}

/// True only for a global unicast address.
///
/// Mirrors `is_global_address` in `gateway.py`: false for anything that does not parse, for a
/// scoped address, and for any address that is private, loopback, link-local, multicast,
/// reserved, unspecified or shared (`100.64.0.0/10`). An IPv6 address carrying an IPv4 one must
/// pass both as itself and as that IPv4 address; an IPv4-mapped address is judged as its IPv4
/// address alone.
#[must_use]
pub fn is_global_address(address: &str) -> bool {
    let Some(parsed) = ip_address(address) else {
        return false;
    };
    if address.contains('%') {
        return false;
    }
    global_judged_forms(parsed.ip)
        .into_iter()
        .all(passes_global_checks)
}

/// The forms `is_global_address` judges: an IPv4-mapped address only as its IPv4 address, any
/// other address both as itself and as its `_ipv4_form`.
fn global_judged_forms(ip: IpAddr) -> Vec<IpAddr> {
    match ip {
        IpAddr::V6(v6) if v6.to_ipv4_mapped().is_some() => vec![judged_as(ip)],
        _ => vec![ip, ipv4_form(ip)],
    }
}

/// The test inside the loop of `is_global_address`.
fn passes_global_checks(ip: IpAddr) -> bool {
    is_global(ip)
        && !is_private(ip)
        && !is_loopback(ip)
        && !is_link_local(ip)
        && !is_multicast(ip)
        && !is_reserved(ip)
        && !is_unspecified(ip)
}

/// True if `address` would reach this machine or no single peer.
///
/// Mirrors `is_local_address` in `gateway.py`: loopback, unspecified (`0.0.0.0/8` and `::`),
/// multicast, or an IPv6 address carrying such an IPv4 address. Anything that does not parse,
/// and any scoped address, counts as local, so a worker is refused at it.
#[must_use]
pub fn is_local_address(address: &str) -> bool {
    if address.contains('%') {
        return true;
    }
    let Some(parsed) = ip_address(address) else {
        return true;
    };
    [parsed.ip, ipv4_form(parsed.ip)]
        .into_iter()
        .any(reaches_no_single_peer)
}

/// The test inside the loop of `is_local_address`: loopback, unspecified, multicast, or an IPv4
/// address in `0.0.0.0/8`.
fn reaches_no_single_peer(ip: IpAddr) -> bool {
    let this_network = matches!(ip, IpAddr::V4(v4) if V4_THIS_NETWORK.contains(v4));
    is_loopback(ip) || is_unspecified(ip) || is_multicast(ip) || this_network
}

#[cfg(test)]
mod tests {
    use std::collections::BTreeMap;

    use super::*;
    use serde::Deserialize;

    const VECTORS: &str = concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/../../../tests/vectors/netcheck/addresses.json"
    );
    const EXPECTED_CASES: usize = 1914;

    #[derive(Deserialize)]
    #[serde(deny_unknown_fields)]
    struct Case {
        input: String,
        parsed: Option<String>,
        scoped: bool,
        ipv4_form: Option<String>,
        properties: Option<Properties>,
        is_global_address: bool,
        is_local_address: bool,
    }

    /// The seven properties of one address, by their Python names.
    type Properties = BTreeMap<String, bool>;

    fn properties(ip: IpAddr) -> Properties {
        [
            ("is_global", is_global(ip)),
            ("is_private", is_private(ip)),
            ("is_loopback", is_loopback(ip)),
            ("is_link_local", is_link_local(ip)),
            ("is_multicast", is_multicast(ip)),
            ("is_reserved", is_reserved(ip)),
            ("is_unspecified", is_unspecified(ip)),
        ]
        .into_iter()
        .map(|(name, value)| (name.to_owned(), value))
        .collect()
    }

    fn cases() -> Vec<Case> {
        let text = std::fs::read_to_string(VECTORS).expect("addresses.json is readable");
        let cases: Vec<Case> = serde_json::from_str(&text).expect("addresses.json parses");
        assert_eq!(cases.len(), EXPECTED_CASES, "addresses.json case count");
        cases
    }

    /// `parsed`, `scoped`, `ipv4_form` and `properties` of every vector, through the crate's
    /// internal parser (which keeps scoped addresses, as Python does).
    #[test]
    fn parser_and_properties_match_python() {
        let mut failures = Vec::new();
        for case in cases() {
            let parsed = ip_address(&case.input);
            let got = (
                parsed.map(|p| p.ip.to_string()),
                parsed.is_some_and(|p| p.scoped),
                parsed.map(|p| ipv4_form(p.ip).to_string()),
                parsed.map(|p| properties(p.ip)),
            );
            let want = (case.parsed, case.scoped, case.ipv4_form, case.properties);
            if got != want {
                failures.push(format!("{:?}: got {got:?}, want {want:?}", case.input));
            }
        }
        assert!(failures.is_empty(), "{}", failures.join("\n"));
    }

    #[test]
    fn classifiers_match_python() {
        for case in cases() {
            assert_eq!(
                (
                    is_global_address(&case.input),
                    is_local_address(&case.input)
                ),
                (case.is_global_address, case.is_local_address),
                "{:?}",
                case.input
            );
        }
    }

    #[test]
    fn scoped_addresses_parse_as_python_parses_them() {
        // std refuses a `%scope`; Python accepts it, and the classifiers depend on that.
        for text in ["fe80::1%eth0", "::1%1", "fe80::1%\u{e9}"] {
            assert!(text.parse::<IpAddr>().is_err());
            assert!(ip_address(text).is_some_and(|parsed| parsed.scoped));
        }
        for text in [
            "fe80::1%",
            "fe80::1%%",
            "fe80::1%a%b",
            "fe80::1%x/64",
            "%eth0",
        ] {
            assert_eq!(ip_address(text), None, "{text:?}");
        }
        assert_eq!(parse_address("fe80::1%eth0"), Err(NetcheckError::Scoped));
        assert_eq!(parse_address("01.2.3.4"), Err(NetcheckError::NotAnAddress));
    }
}
