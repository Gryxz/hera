//! Name resolution and the judgement of addresses by destination kind (stage `resolve`).
//!
//! Mirrors `_system_resolve`, `_checked_address` and `_checked_worker_address` in `gateway.py`:
//! one resolution per call, every answer judged, and the connection made to a judged address,
//! so the address checked is the address connected to.

use std::net::{IpAddr, ToSocketAddrs};

use hera_ipc::{DestinationKind, FailureCode, Stage};
use hera_netcheck::{NetcheckError, is_global_address, is_local_address, is_loopback_host};

use crate::failure::Failure;
use crate::seams::Seams;

/// Every address `host` resolves to, in resolver order.
///
/// An address literal answers itself, as in `_checked_worker_address`; a name goes once through
/// the system resolver (`socket.getaddrinfo` in `_system_resolve`), or through `test_resolve`
/// when that seam has entries for the name. Resolution has no timeout of its own, as in Python;
/// the caller checks the deadline right after.
///
/// Fails with `resolve_failed` when resolution fails or finds nothing. A scoped IPv6 literal
/// (`fe80::1%eth0`) is `address_not_global`: Python's checks refuse it for tools and workers,
/// and the child has no way to connect to a scope.
pub(crate) fn resolve_host(host: &str, port: u16, seams: &Seams) -> Result<Vec<IpAddr>, Failure> {
    match hera_netcheck::parse_address(host) {
        Ok(literal) => return Ok(vec![literal]),
        Err(NetcheckError::Scoped) => {
            return Err(Failure::new(FailureCode::AddressNotGlobal, Stage::Resolve));
        }
        Err(NetcheckError::NotAnAddress) => {}
    }
    let answers = match seams.resolve(host) {
        Some(answers) => answers,
        None => system_resolve(host, port)?,
    };
    if answers.is_empty() {
        return Err(Failure::new(FailureCode::ResolveFailed, Stage::Resolve));
    }
    Ok(answers)
}

/// One call to the system resolver. Mirrors `_system_resolve`.
fn system_resolve(host: &str, port: u16) -> Result<Vec<IpAddr>, Failure> {
    let answers = (host, port)
        .to_socket_addrs()
        .map_err(|_| Failure::new(FailureCode::ResolveFailed, Stage::Resolve))?;
    Ok(answers.map(|socket| socket.ip()).collect())
}

/// Refuses the whole answer unless every address passes the rule of `kind`.
///
/// - `tool`: every address must be global, as in `_checked_address` (`is_global_address`);
/// - `worker`: no address may be local, as in `_checked_worker_address` (`is_local_address`);
/// - `model`: no judgement, as urllib has none.
///
/// In a `test-seams` build with `test_allow_loopback`, a loopback address passes the tool and
/// worker rules; nothing else changes. Fails with `address_not_global` at stage `resolve`.
pub(crate) fn judge_all(
    kind: DestinationKind,
    addresses: &[IpAddr],
    seams: &Seams,
) -> Result<(), Failure> {
    let texts: Vec<String> = addresses.iter().map(IpAddr::to_string).collect();
    if texts.iter().all(|text| passes(kind, text, seams)) {
        Ok(())
    } else {
        Err(Failure::new(FailureCode::AddressNotGlobal, Stage::Resolve))
    }
}

/// Judges the `address` text of an `open` by the rule of `kind` (see [`judge_all`]) and parses
/// it. Text that is not a plain address fails the rule; it is never a `fatal`.
pub(crate) fn judge_text(
    kind: DestinationKind,
    address: &str,
    seams: &Seams,
) -> Result<IpAddr, Failure> {
    let refused = Failure::new(FailureCode::AddressNotGlobal, Stage::Resolve);
    if !passes(kind, address, seams) {
        return Err(refused);
    }
    hera_netcheck::parse_address(address).map_err(|_| refused)
}

/// Whether one address text passes the rule of `kind`.
fn passes(kind: DestinationKind, address: &str, seams: &Seams) -> bool {
    let loopback_allowed = seams.allow_loopback() && is_loopback_address(address);
    match kind {
        DestinationKind::Tool => is_global_address(address) || loopback_allowed,
        DestinationKind::Worker => !is_local_address(address) || loopback_allowed,
        DestinationKind::Model => true,
    }
}

/// A plain (unscoped) loopback address; the name `localhost` is not one.
fn is_loopback_address(address: &str) -> bool {
    hera_netcheck::parse_address(address).is_ok() && is_loopback_host(address)
}

#[cfg(test)]
mod tests {
    use std::net::IpAddr;

    use hera_ipc::{DestinationKind, FailureCode, Stage};

    use super::{judge_all, judge_text, resolve_host};
    use crate::failure::Failure;
    use crate::seams::Seams;

    fn ip(text: &str) -> IpAddr {
        text.parse().unwrap()
    }

    fn refused() -> Failure {
        Failure::new(FailureCode::AddressNotGlobal, Stage::Resolve)
    }

    #[test]
    fn a_literal_answers_itself() {
        let seams = Seams::default();
        assert_eq!(
            resolve_host("203.0.113.7", 443, &seams),
            Ok(vec![ip("203.0.113.7")])
        );
        assert_eq!(resolve_host("::1", 443, &seams), Ok(vec![ip("::1")]));
        assert_eq!(resolve_host("fe80::1%eth0", 443, &seams), Err(refused()));
    }

    #[test]
    fn a_name_that_does_not_resolve_fails() {
        let failure = resolve_host("no-such-host.invalid", 443, &Seams::default());
        assert_eq!(
            failure,
            Err(Failure::new(FailureCode::ResolveFailed, Stage::Resolve))
        );
    }

    #[test]
    fn tools_need_every_address_global() {
        let seams = Seams::default();
        let tool = DestinationKind::Tool;
        assert!(judge_all(tool, &[ip("8.8.8.8"), ip("2001:4860::8888")], &seams).is_ok());
        assert_eq!(
            judge_all(tool, &[ip("8.8.8.8"), ip("10.0.0.5")], &seams),
            Err(refused())
        );
        assert_eq!(judge_all(tool, &[ip("127.0.0.1")], &seams), Err(refused()));
    }

    #[test]
    fn workers_refuse_only_local_addresses() {
        let seams = Seams::default();
        let worker = DestinationKind::Worker;
        assert!(judge_all(worker, &[ip("192.168.1.20"), ip("10.0.0.5")], &seams).is_ok());
        assert_eq!(
            judge_all(worker, &[ip("192.168.1.20"), ip("127.0.0.1")], &seams),
            Err(refused())
        );
        assert_eq!(judge_all(worker, &[ip("0.0.0.0")], &seams), Err(refused()));
    }

    #[test]
    fn models_are_not_judged() {
        let seams = Seams::default();
        assert!(judge_all(DestinationKind::Model, &[ip("127.0.0.1")], &seams).is_ok());
    }

    #[test]
    fn open_addresses_are_judged_and_parsed() {
        let seams = Seams::default();
        assert_eq!(
            judge_text(DestinationKind::Tool, "8.8.8.8", &seams),
            Ok(ip("8.8.8.8"))
        );
        assert_eq!(
            judge_text(DestinationKind::Tool, "10.0.0.5", &seams),
            Err(refused())
        );
        for text in ["not an address", "localhost", "fe80::1%eth0", ""] {
            assert_eq!(
                judge_text(DestinationKind::Worker, text, &seams),
                Err(refused()),
                "{text}"
            );
        }
    }
}
