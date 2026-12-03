//! The test seams of a `test-seams` build (DR-RUST-2 section 4.6 item 4 and section 12.1 item
//! 6): a resolver override, permission to reach loopback, and a connect redirect, so that local
//! test servers can stand in for remote ones.
//!
//! A release build has the same type, always empty: `hera-ipc` refuses the three `configure`
//! fields there, so nothing can fill it, and every method answers as if no seam existed.

use std::net::{IpAddr, SocketAddr};

use hera_ipc::Configure;

/// The seams of the current `configure`. Empty in a release build.
#[derive(Debug, Default)]
pub(crate) struct Seams {
    /// `test_resolve`: `[host, address]` pairs answered instead of the system resolver.
    resolve: Vec<(String, IpAddr)>,
    /// `test_allow_loopback`: loopback addresses pass the tool and worker address checks.
    allow_loopback: bool,
    /// `test_connect`: a TCP connection to the first address goes to the second instead.
    connect: Vec<(IpAddr, SocketAddr)>,
}

impl Seams {
    /// Takes the seam fields out of a `configure` message.
    #[cfg(feature = "test-seams")]
    pub(crate) fn take_from(configure: &mut Configure) -> Self {
        Self {
            resolve: std::mem::take(&mut configure.test_resolve),
            allow_loopback: configure.test_allow_loopback,
            connect: std::mem::take(&mut configure.test_connect),
        }
    }

    /// A release build has no seam fields to take.
    #[cfg(not(feature = "test-seams"))]
    pub(crate) fn take_from(_configure: &mut Configure) -> Self {
        Self::default()
    }

    /// The addresses `test_resolve` gives for `host` (compared ignoring ASCII case), or `None`
    /// when it has none and the system resolver must answer.
    pub(crate) fn resolve(&self, host: &str) -> Option<Vec<IpAddr>> {
        let answers: Vec<IpAddr> = self
            .resolve
            .iter()
            .filter(|(name, _)| name.eq_ignore_ascii_case(host))
            .map(|&(_, address)| address)
            .collect();
        (!answers.is_empty()).then_some(answers)
    }

    /// Whether `test_allow_loopback` is set.
    pub(crate) fn allow_loopback(&self) -> bool {
        self.allow_loopback
    }

    /// Where a TCP connection to `address` and `port` really goes: the `test_connect` target
    /// for `address` if there is one, else `address` and `port` themselves.
    pub(crate) fn connect_target(&self, address: IpAddr, port: u16) -> SocketAddr {
        self.connect
            .iter()
            .find(|&&(from, _)| from == address)
            .map_or(SocketAddr::new(address, port), |&(_, to)| to)
    }
}

#[cfg(test)]
mod tests {
    use std::net::{IpAddr, Ipv4Addr, SocketAddr};

    use super::Seams;

    #[test]
    fn empty_seams_change_nothing() {
        let seams = Seams::default();
        let address = IpAddr::V4(Ipv4Addr::new(203, 0, 113, 10));
        assert_eq!(seams.resolve("example.com"), None);
        assert!(!seams.allow_loopback());
        assert_eq!(
            seams.connect_target(address, 443),
            SocketAddr::new(address, 443)
        );
    }

    #[test]
    fn filled_seams_answer_and_redirect() {
        let first = IpAddr::V4(Ipv4Addr::new(203, 0, 113, 10));
        let second = IpAddr::V4(Ipv4Addr::new(203, 0, 113, 11));
        let local: SocketAddr = "127.0.0.1:4000".parse().unwrap();
        let seams = Seams {
            resolve: vec![
                ("Tool.Hera.Test".to_owned(), first),
                ("other.test".to_owned(), second),
                ("tool.hera.test".to_owned(), second),
            ],
            allow_loopback: true,
            connect: vec![(first, local)],
        };
        assert_eq!(seams.resolve("tool.hera.test"), Some(vec![first, second]));
        assert_eq!(seams.resolve("unknown.test"), None);
        assert!(seams.allow_loopback());
        assert_eq!(seams.connect_target(first, 443), local);
        assert_eq!(
            seams.connect_target(second, 443),
            SocketAddr::new(second, 443)
        );
    }
}
