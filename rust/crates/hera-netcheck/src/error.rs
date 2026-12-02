//! The crate's single error type.

/// Why [`parse_address`](crate::parse_address) refused a string.
///
/// No variant carries the input: an address is not secret, but the gateway writes these errors
/// to stderr and a fixed phrase is all a log line needs.
#[derive(Debug, Clone, Copy, PartialEq, Eq, thiserror::Error)]
pub enum NetcheckError {
    /// `ipaddress.ip_address` raises `ValueError` for the string.
    #[error("not an IPv4 or IPv6 address")]
    NotAnAddress,

    /// An IPv6 address with a `%scope` suffix. Python accepts it; the gateway never connects to
    /// one, so this crate refuses it.
    #[error("a scoped IPv6 address (with a % zone)")]
    Scoped,
}
