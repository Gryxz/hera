//! The special-purpose address blocks the classifiers use, copied from Python 3.13.18.
//!
//! Each table names, in its doc comment, the attribute of `ipaddress._IPv4Constants`,
//! `ipaddress._IPv6Constants` or `src/hera/privacy/gateway.py` it copies. Patch releases of
//! Python can change these tables; `tests/gen_native_vectors.py` records the release the
//! vectors were made with, and the address vectors cover the first and last address of every
//! block and the neighbours just outside it.

use std::net::{Ipv4Addr, Ipv6Addr};

/// An IPv4 network: the addresses whose first `prefix_len` bits equal those of `network`.
#[derive(Debug, Clone, Copy)]
pub(crate) struct Ipv4Net {
    network: Ipv4Addr,
    prefix_len: u32,
}

impl Ipv4Net {
    const fn new(network: Ipv4Addr, prefix_len: u32) -> Self {
        Self {
            network,
            prefix_len,
        }
    }

    /// `address in network`, as `ipaddress` tests it.
    pub(crate) fn contains(self, address: Ipv4Addr) -> bool {
        let host_bits = u32::BITS.saturating_sub(self.prefix_len);
        let mask = u32::MAX.checked_shl(host_bits).unwrap_or(0);
        (address.to_bits() ^ self.network.to_bits()) & mask == 0
    }
}

/// An IPv6 network: the addresses whose first `prefix_len` bits equal those of `network`.
#[derive(Debug, Clone, Copy)]
pub(crate) struct Ipv6Net {
    network: Ipv6Addr,
    prefix_len: u32,
}

impl Ipv6Net {
    const fn new(network: Ipv6Addr, prefix_len: u32) -> Self {
        Self {
            network,
            prefix_len,
        }
    }

    /// `address in network`, as `ipaddress` tests it.
    pub(crate) fn contains(self, address: Ipv6Addr) -> bool {
        let host_bits = u128::BITS.saturating_sub(self.prefix_len);
        let mask = u128::MAX.checked_shl(host_bits).unwrap_or(0);
        (address.to_bits() ^ self.network.to_bits()) & mask == 0
    }
}

/// `_IPv4Constants._linklocal_network`: `169.254.0.0/16`.
pub(crate) const V4_LINK_LOCAL: Ipv4Net = Ipv4Net::new(Ipv4Addr::new(169, 254, 0, 0), 16);

/// `_IPv4Constants._loopback_network`: `127.0.0.0/8`. `is_loopback_url` also names this block
/// (`ipaddress.ip_network("127.0.0.0/8")`).
pub(crate) const V4_LOOPBACK: Ipv4Net = Ipv4Net::new(Ipv4Addr::new(127, 0, 0, 0), 8);

/// `_IPv4Constants._multicast_network`: `224.0.0.0/4`.
pub(crate) const V4_MULTICAST: Ipv4Net = Ipv4Net::new(Ipv4Addr::new(224, 0, 0, 0), 4);

/// `_IPv4Constants._public_network`: `100.64.0.0/10`, the shared address space, which is neither
/// private nor global.
pub(crate) const V4_SHARED: Ipv4Net = Ipv4Net::new(Ipv4Addr::new(100, 64, 0, 0), 10);

/// `_IPv4Constants._reserved_network`: `240.0.0.0/4`.
pub(crate) const V4_RESERVED: Ipv4Net = Ipv4Net::new(Ipv4Addr::new(240, 0, 0, 0), 4);

/// `_IPv4Constants._unspecified_address`: `0.0.0.0`.
pub(crate) const V4_UNSPECIFIED: Ipv4Addr = Ipv4Addr::UNSPECIFIED;

/// `_IPv4Constants._private_networks`: the blocks the IANA registry lists as not globally
/// reachable.
pub(crate) const V4_PRIVATE: [Ipv4Net; 14] = [
    Ipv4Net::new(Ipv4Addr::UNSPECIFIED, 8),
    Ipv4Net::new(Ipv4Addr::new(10, 0, 0, 0), 8),
    Ipv4Net::new(Ipv4Addr::new(127, 0, 0, 0), 8),
    Ipv4Net::new(Ipv4Addr::new(169, 254, 0, 0), 16),
    Ipv4Net::new(Ipv4Addr::new(172, 16, 0, 0), 12),
    Ipv4Net::new(Ipv4Addr::new(192, 0, 0, 0), 24),
    Ipv4Net::new(Ipv4Addr::new(192, 0, 0, 170), 31),
    Ipv4Net::new(Ipv4Addr::new(192, 0, 2, 0), 24),
    Ipv4Net::new(Ipv4Addr::new(192, 168, 0, 0), 16),
    Ipv4Net::new(Ipv4Addr::new(198, 18, 0, 0), 15),
    Ipv4Net::new(Ipv4Addr::new(198, 51, 100, 0), 24),
    Ipv4Net::new(Ipv4Addr::new(203, 0, 113, 0), 24),
    Ipv4Net::new(Ipv4Addr::new(240, 0, 0, 0), 4),
    Ipv4Net::new(Ipv4Addr::BROADCAST, 32),
];

/// `_IPv4Constants._private_networks_exceptions`: globally reachable blocks inside
/// [`V4_PRIVATE`].
pub(crate) const V4_PRIVATE_EXCEPTIONS: [Ipv4Net; 2] = [
    Ipv4Net::new(Ipv4Addr::new(192, 0, 0, 9), 32),
    Ipv4Net::new(Ipv4Addr::new(192, 0, 0, 10), 32),
];

/// `_THIS_NETWORK` in `gateway.py`: `0.0.0.0/8`, "this network", which reaches no single peer.
pub(crate) const V4_THIS_NETWORK: Ipv4Net = Ipv4Net::new(Ipv4Addr::UNSPECIFIED, 8);

/// `_IPv6Constants._linklocal_network`: `fe80::/10`.
pub(crate) const V6_LINK_LOCAL: Ipv6Net =
    Ipv6Net::new(Ipv6Addr::new(0xfe80, 0, 0, 0, 0, 0, 0, 0), 10);

/// `_IPv6Constants._multicast_network`: `ff00::/8`.
pub(crate) const V6_MULTICAST: Ipv6Net =
    Ipv6Net::new(Ipv6Addr::new(0xff00, 0, 0, 0, 0, 0, 0, 0), 8);

/// `_IPv6Constants._private_networks`: the blocks the IANA registry lists as not globally
/// reachable, plus `2002::/16` (6to4), which Python treats as not reachable to be safe.
pub(crate) const V6_PRIVATE: [Ipv6Net; 11] = [
    Ipv6Net::new(Ipv6Addr::LOCALHOST, 128),
    Ipv6Net::new(Ipv6Addr::UNSPECIFIED, 128),
    Ipv6Net::new(Ipv6Addr::new(0, 0, 0, 0, 0, 0xffff, 0, 0), 96),
    Ipv6Net::new(Ipv6Addr::new(0x64, 0xff9b, 1, 0, 0, 0, 0, 0), 48),
    Ipv6Net::new(Ipv6Addr::new(0x100, 0, 0, 0, 0, 0, 0, 0), 64),
    Ipv6Net::new(Ipv6Addr::new(0x2001, 0, 0, 0, 0, 0, 0, 0), 23),
    Ipv6Net::new(Ipv6Addr::new(0x2001, 0xdb8, 0, 0, 0, 0, 0, 0), 32),
    Ipv6Net::new(Ipv6Addr::new(0x2002, 0, 0, 0, 0, 0, 0, 0), 16),
    Ipv6Net::new(Ipv6Addr::new(0x3fff, 0, 0, 0, 0, 0, 0, 0), 20),
    Ipv6Net::new(Ipv6Addr::new(0xfc00, 0, 0, 0, 0, 0, 0, 0), 7),
    Ipv6Net::new(Ipv6Addr::new(0xfe80, 0, 0, 0, 0, 0, 0, 0), 10),
];

/// `_IPv6Constants._private_networks_exceptions`: globally reachable blocks inside
/// [`V6_PRIVATE`].
pub(crate) const V6_PRIVATE_EXCEPTIONS: [Ipv6Net; 6] = [
    Ipv6Net::new(Ipv6Addr::new(0x2001, 1, 0, 0, 0, 0, 0, 1), 128),
    Ipv6Net::new(Ipv6Addr::new(0x2001, 1, 0, 0, 0, 0, 0, 2), 128),
    Ipv6Net::new(Ipv6Addr::new(0x2001, 3, 0, 0, 0, 0, 0, 0), 32),
    Ipv6Net::new(Ipv6Addr::new(0x2001, 4, 0x112, 0, 0, 0, 0, 0), 48),
    Ipv6Net::new(Ipv6Addr::new(0x2001, 0x20, 0, 0, 0, 0, 0, 0), 28),
    Ipv6Net::new(Ipv6Addr::new(0x2001, 0x30, 0, 0, 0, 0, 0, 0), 28),
];

/// `_IPv6Constants._reserved_networks`: the blocks RFC 4291 leaves unassigned.
pub(crate) const V6_RESERVED: [Ipv6Net; 15] = [
    Ipv6Net::new(Ipv6Addr::UNSPECIFIED, 8),
    Ipv6Net::new(Ipv6Addr::new(0x100, 0, 0, 0, 0, 0, 0, 0), 8),
    Ipv6Net::new(Ipv6Addr::new(0x200, 0, 0, 0, 0, 0, 0, 0), 7),
    Ipv6Net::new(Ipv6Addr::new(0x400, 0, 0, 0, 0, 0, 0, 0), 6),
    Ipv6Net::new(Ipv6Addr::new(0x800, 0, 0, 0, 0, 0, 0, 0), 5),
    Ipv6Net::new(Ipv6Addr::new(0x1000, 0, 0, 0, 0, 0, 0, 0), 4),
    Ipv6Net::new(Ipv6Addr::new(0x4000, 0, 0, 0, 0, 0, 0, 0), 3),
    Ipv6Net::new(Ipv6Addr::new(0x6000, 0, 0, 0, 0, 0, 0, 0), 3),
    Ipv6Net::new(Ipv6Addr::new(0x8000, 0, 0, 0, 0, 0, 0, 0), 3),
    Ipv6Net::new(Ipv6Addr::new(0xa000, 0, 0, 0, 0, 0, 0, 0), 3),
    Ipv6Net::new(Ipv6Addr::new(0xc000, 0, 0, 0, 0, 0, 0, 0), 3),
    Ipv6Net::new(Ipv6Addr::new(0xe000, 0, 0, 0, 0, 0, 0, 0), 4),
    Ipv6Net::new(Ipv6Addr::new(0xf000, 0, 0, 0, 0, 0, 0, 0), 5),
    Ipv6Net::new(Ipv6Addr::new(0xf800, 0, 0, 0, 0, 0, 0, 0), 6),
    Ipv6Net::new(Ipv6Addr::new(0xfe00, 0, 0, 0, 0, 0, 0, 0), 9),
];

/// `_NAT64` in `gateway.py`: `64:ff9b::/96`, whose last 32 bits are an IPv4 address.
pub(crate) const V6_NAT64: Ipv6Net =
    Ipv6Net::new(Ipv6Addr::new(0x64, 0xff9b, 0, 0, 0, 0, 0, 0), 96);

#[cfg(test)]
mod tests {
    use super::*;

    fn all_v4() -> Vec<Ipv4Net> {
        let singles = [
            V4_LINK_LOCAL,
            V4_LOOPBACK,
            V4_MULTICAST,
            V4_SHARED,
            V4_RESERVED,
            V4_THIS_NETWORK,
        ];
        [&singles[..], &V4_PRIVATE[..], &V4_PRIVATE_EXCEPTIONS[..]].concat()
    }

    fn all_v6() -> Vec<Ipv6Net> {
        let singles = [V6_LINK_LOCAL, V6_MULTICAST, V6_NAT64];
        [
            &singles[..],
            &V6_PRIVATE[..],
            &V6_PRIVATE_EXCEPTIONS[..],
            &V6_RESERVED[..],
        ]
        .concat()
    }

    /// Python builds these with `strict=True`, which refuses host bits below the prefix.
    #[test]
    fn no_table_entry_has_host_bits() {
        for net in all_v4() {
            assert!(net.prefix_len <= 32);
            let host_mask = u32::MAX.checked_shr(net.prefix_len).unwrap_or(0);
            assert_eq!(net.network.to_bits() & host_mask, 0, "{net:?}");
        }
        for net in all_v6() {
            assert!(net.prefix_len <= 128);
            let host_mask = u128::MAX.checked_shr(net.prefix_len).unwrap_or(0);
            assert_eq!(net.network.to_bits() & host_mask, 0, "{net:?}");
        }
    }

    #[test]
    fn contains_checks_the_prefix_only() {
        let net = Ipv4Net::new(Ipv4Addr::new(192, 0, 0, 170), 31);
        assert!(net.contains(Ipv4Addr::new(192, 0, 0, 170)));
        assert!(net.contains(Ipv4Addr::new(192, 0, 0, 171)));
        assert!(!net.contains(Ipv4Addr::new(192, 0, 0, 169)));
        assert!(!net.contains(Ipv4Addr::new(192, 0, 0, 172)));
        let everything = Ipv6Net::new(Ipv6Addr::UNSPECIFIED, 0);
        assert!(everything.contains(Ipv6Addr::new(0xffff, 1, 2, 3, 4, 5, 6, 7)));
        assert!(V6_NAT64.contains(Ipv6Addr::new(0x64, 0xff9b, 0, 0, 0, 0, 0x808, 0x808)));
        assert!(!V6_NAT64.contains(Ipv6Addr::new(0x64, 0xff9b, 0, 0, 0, 1, 0x808, 0x808)));
    }
}
