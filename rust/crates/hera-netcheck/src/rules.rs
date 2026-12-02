//! The gateway's URL rules: `is_loopback_url`, `tool_url_problem` and `worker_url_problem` of
//! `src/hera/privacy/gateway.py`.

use std::net::IpAddr;

use crate::address::{ip_address, is_local_address, is_loopback};
use crate::networks::V4_LOOPBACK;
use crate::url::SplitUrl;

/// Why a URL is not acceptable as a tool or worker endpoint.
///
/// One variant per reason string of `tool_url_problem` and `worker_url_problem`; [`as_str`]
/// returns that exact string, so Python can compare reasons without a translation table.
///
/// [`as_str`]: UrlProblem::as_str
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum UrlProblem {
    /// The URL holds a `?`, `#` or `@` anywhere, or names a user or password.
    QueryFragmentOrUserinfo,
    /// `urlsplit` or its `port` attribute raised `ValueError`.
    MalformedUrl,
    /// The scheme is not `https`.
    SchemeMustBeHttps,
    /// The host is missing, not lower-case, or not a DNS name of at least two labels.
    HostMustBeLowerCaseDnsName,
    /// The host is an IP address literal.
    HostMustNotBeAnAddress,
    /// The port is 0.
    BadPort,
    /// The path is empty.
    PathMustNotBeEmpty,
    /// The URL names no host.
    NoHost,
    /// The host is loopback, local or unspecified by name or by address.
    LoopbackHost,
}

impl UrlProblem {
    /// The reason string Python returns for this problem, byte for byte.
    #[must_use]
    pub fn as_str(self) -> &'static str {
        match self {
            Self::QueryFragmentOrUserinfo => "query, fragment or userinfo",
            Self::MalformedUrl => "malformed url",
            Self::SchemeMustBeHttps => "scheme must be https",
            Self::HostMustBeLowerCaseDnsName => "host must be a lower-case DNS name",
            Self::HostMustNotBeAnAddress => "host must be a DNS name, not an address",
            Self::BadPort => "bad port",
            Self::PathMustNotBeEmpty => "path must not be empty",
            Self::NoHost => "no host",
            Self::LoopbackHost => "loopback host",
        }
    }
}

/// True if `host` is literally `localhost`, an address in `127.0.0.0/8`, or `::1`.
///
/// The host half of `is_loopback_url` in `gateway.py`, for a caller that has a host rather than
/// a URL. `host` is taken as `urlsplit(url).hostname` gives it: without brackets and already
/// lower-cased, so `LOCALHOST` is not loopback here. A scoped `::1%zone` is loopback, and so is
/// an IPv4-mapped `::ffff:127.x.y.z`, as in Python 3.13.
#[must_use]
pub fn is_loopback_host(host: &str) -> bool {
    if host == "localhost" {
        return true;
    }
    let Some(parsed) = ip_address(host) else {
        return false;
    };
    let in_v4_loopback = matches!(parsed.ip, IpAddr::V4(v4) if V4_LOOPBACK.contains(v4));
    is_loopback(parsed.ip) && (parsed.ip.is_ipv6() || in_v4_loopback)
}

/// True only if `url` is `http` or `https` and its host is literally `localhost`, an address in
/// `127.0.0.0/8`, or `::1`.
///
/// Mirrors `is_loopback_url` in `gateway.py`. False for any URL `urlsplit` refuses, including
/// one with a malformed port.
#[must_use]
pub fn is_loopback_url(url: &str) -> bool {
    let Some(parts) = SplitUrl::parse(url) else {
        return false;
    };
    matches!(parts.scheme.as_str(), "http" | "https")
        && parts.hostname.as_deref().is_some_and(is_loopback_host)
}

/// Why `url` is not acceptable as a tool endpoint, or `None` when it is.
///
/// Mirrors `tool_url_problem` in `gateway.py`, check for check and in the same order: no `?`,
/// `#` or `@` anywhere; a URL `urlsplit` accepts; the scheme `https`; no userinfo; a host that is
/// a lower-case DNS name exactly as written (not an IP literal, at least two labels of 1 to 63
/// characters from `a-z0-9-` that do not start or end with `-`, a letter in the last label); a
/// port from 1 to 65535 if one is given; and a non-empty path.
#[must_use]
pub fn tool_url_problem(url: &str) -> Option<UrlProblem> {
    if has_query_fragment_or_userinfo(url) {
        return Some(UrlProblem::QueryFragmentOrUserinfo);
    }
    let Some(parts) = SplitUrl::parse(url) else {
        return Some(UrlProblem::MalformedUrl);
    };
    if parts.scheme != "https" {
        return Some(UrlProblem::SchemeMustBeHttps);
    }
    if parts.has_userinfo() {
        return Some(UrlProblem::QueryFragmentOrUserinfo);
    }
    let host = parts.hostname.as_deref().unwrap_or_default();
    if host.is_empty() || host != raw_host(&parts) {
        return Some(UrlProblem::HostMustBeLowerCaseDnsName);
    }
    if ip_address(host).is_some() {
        return Some(UrlProblem::HostMustNotBeAnAddress);
    }
    if !is_lower_case_dns_name(host) {
        return Some(UrlProblem::HostMustBeLowerCaseDnsName);
    }
    if parts.port == Some(0) {
        return Some(UrlProblem::BadPort);
    }
    if parts.path.is_empty() {
        return Some(UrlProblem::PathMustNotBeEmpty);
    }
    None
}

/// Why `url` is not acceptable for a worker destination, or `None` when it is.
///
/// Mirrors `worker_url_problem` in `gateway.py`, check for check and in the same order: no `?`,
/// `#` or `@` anywhere; a URL `urlsplit` accepts; the scheme `https`; a host (trailing dots
/// ignored) that is not loopback by name or address, not `localhost` or under `.localhost`, and,
/// if it is an IP literal, not local by [`is_local_address`]; a port from 1 to 65535 if one is
/// given.
#[must_use]
pub fn worker_url_problem(url: &str) -> Option<UrlProblem> {
    if has_query_fragment_or_userinfo(url) {
        return Some(UrlProblem::QueryFragmentOrUserinfo);
    }
    let Some(parts) = SplitUrl::parse(url) else {
        return Some(UrlProblem::MalformedUrl);
    };
    if parts.scheme != "https" {
        return Some(UrlProblem::SchemeMustBeHttps);
    }
    let host = parts
        .hostname
        .as_deref()
        .unwrap_or_default()
        .trim_end_matches('.');
    if host.is_empty() {
        return Some(UrlProblem::NoHost);
    }
    if is_loopback_url(url) || host == "localhost" || host.ends_with(".localhost") {
        return Some(UrlProblem::LoopbackHost);
    }
    if ip_address(host).is_some() && is_local_address(host) {
        return Some(UrlProblem::LoopbackHost);
    }
    if parts.port == Some(0) {
        return Some(UrlProblem::BadPort);
    }
    None
}

/// The first check of both rules: `"?" in url or "#" in url or "@" in url`.
fn has_query_fragment_or_userinfo(url: &str) -> bool {
    url.contains(['?', '#', '@'])
}

/// The host as written in the netloc: the netloc without its last `:port` when a port was
/// given (`netloc.rsplit(":", 1)[0]`), else the whole netloc.
fn raw_host(parts: &SplitUrl) -> &str {
    match parts.port {
        Some(_) => parts
            .netloc
            .rsplit_once(':')
            .map_or(parts.netloc.as_str(), |(host, _)| host),
        None => &parts.netloc,
    }
}

/// The label rules of `tool_url_problem`: at least two labels, each a valid DNS label, and at
/// least one letter in the last label.
fn is_lower_case_dns_name(host: &str) -> bool {
    let labels: Vec<&str> = host.split('.').collect();
    labels.len() >= 2
        && labels.iter().all(|label| is_dns_label(label))
        && labels
            .last()
            .is_some_and(|label| label.bytes().any(|byte| byte.is_ascii_lowercase()))
}

/// One label: 1 to 63 characters from `a-z0-9-` (`_DNS_CHARS`), not starting or ending with `-`.
fn is_dns_label(label: &str) -> bool {
    let dns_chars = label
        .bytes()
        .all(|byte| byte.is_ascii_lowercase() || byte.is_ascii_digit() || byte == b'-');
    dns_chars && (1..=63).contains(&label.len()) && !label.starts_with('-') && !label.ends_with('-')
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn reason_strings_are_pythons() {
        let all = [
            (
                UrlProblem::QueryFragmentOrUserinfo,
                "query, fragment or userinfo",
            ),
            (UrlProblem::MalformedUrl, "malformed url"),
            (UrlProblem::SchemeMustBeHttps, "scheme must be https"),
            (
                UrlProblem::HostMustBeLowerCaseDnsName,
                "host must be a lower-case DNS name",
            ),
            (
                UrlProblem::HostMustNotBeAnAddress,
                "host must be a DNS name, not an address",
            ),
            (UrlProblem::BadPort, "bad port"),
            (UrlProblem::PathMustNotBeEmpty, "path must not be empty"),
            (UrlProblem::NoHost, "no host"),
            (UrlProblem::LoopbackHost, "loopback host"),
        ];
        for (problem, text) in all {
            assert_eq!(problem.as_str(), text);
        }
    }

    #[test]
    fn loopback_host_takes_a_hostname() {
        for host in [
            "localhost",
            "127.0.0.1",
            "127.255.0.9",
            "::1",
            "::1%lo",
            "::ffff:127.0.0.1",
        ] {
            assert!(is_loopback_host(host), "{host:?}");
        }
        for host in [
            "LOCALHOST",
            "localhost.",
            "[::1]",
            "0.0.0.0",
            "::",
            "128.0.0.1",
            "",
        ] {
            assert!(!is_loopback_host(host), "{host:?}");
        }
    }
}
