//! Opening a connection to a judged address (stages `connect` and `handshake`).
//!
//! Mirrors `_PinnedHTTPSConnection.connect` and the worker part of `_post_worker` in
//! `gateway.py`: the TCP connection goes to an address that was already checked, so there is no
//! second resolution, while the TLS server name stays the destination's host. No proxy is ever
//! used, whatever the environment says.

use std::io::{self, Read, Write};
use std::net::{IpAddr, TcpStream};

use hera_ipc::{Destination, DestinationKind, FailureCode, Scheme, Stage};

use crate::deadline::{Deadline, DeadlineStream};
use crate::failure::Failure;
use crate::seams::Seams;
use crate::tls::{self, TlsStream, WebPki};

/// An open connection: plain TCP for `http`, TLS for `https`. Every read and write is bounded by
/// the connection's deadline.
#[derive(Debug)]
pub(crate) enum Connection {
    /// Cleartext, only ever to a loopback host.
    Plain(DeadlineStream),
    /// TLS. Boxed because a TLS connection is much larger than a TCP stream.
    Tls(Box<TlsStream>),
}

impl Connection {
    /// Replaces the deadline every later read and write is bounded by.
    pub(crate) fn set_deadline(&mut self, deadline: Deadline) {
        match self {
            Self::Plain(stream) => stream.set_deadline(deadline),
            Self::Tls(tls) => tls.sock.set_deadline(deadline),
        }
    }
}

impl Read for Connection {
    fn read(&mut self, buffer: &mut [u8]) -> io::Result<usize> {
        match self {
            Self::Plain(stream) => stream.read(buffer),
            Self::Tls(tls) => tls::read_suppressing_ragged_eof(tls, buffer),
        }
    }
}

impl Write for Connection {
    fn write(&mut self, bytes: &[u8]) -> io::Result<usize> {
        match self {
            Self::Plain(stream) => stream.write(bytes),
            Self::Tls(tls) => tls.write(bytes),
        }
    }

    fn flush(&mut self) -> io::Result<()> {
        match self {
            Self::Plain(stream) => stream.flush(),
            Self::Tls(tls) => tls.flush(),
        }
    }
}

/// A connection that passed every step up to the request: connect, handshake and, for a
/// worker, the pin check.
#[derive(Debug)]
pub(crate) struct OpenConnection {
    /// The connection itself.
    pub(crate) connection: Connection,
    /// The judged address it was made to, as reported in `opened` and `response`.
    pub(crate) address: IpAddr,
    /// The peer's leaf certificate in DER; `None` for `http`.
    pub(crate) peer_certificate: Option<Vec<u8>>,
}

/// What opening a connection needs besides the destination: the test seams and the cached TLS
/// configuration.
#[derive(Debug, Default)]
pub(crate) struct Network {
    /// The test seams of the current `configure`; empty in a release build.
    pub(crate) seams: Seams,
    web_pki: WebPki,
}

impl Network {
    /// Connects to the first of `addresses` that accepts, completes TLS for `https` and, for a
    /// worker, the pin check, all within `deadline`.
    ///
    /// The addresses must already be judged. Tool and worker callers pass one address, as
    /// Python connects to the first checked answer only (`_checked_address`,
    /// `_checked_worker_address`); a model caller passes every answer, which are tried in order
    /// as `socket.create_connection` tries them. A worker's client certificate is read before
    /// any connection is made, as `_post_worker` builds its TLS context first.
    ///
    /// Fails at stage `check` (TLS settings), `connect` (the last address's error), or
    /// `handshake` (TLS, the pin, or the deadline right after, as `_call_tool` checks it).
    pub(crate) fn open(
        &mut self,
        destination: &Destination,
        addresses: &[IpAddr],
        deadline: Deadline,
    ) -> Result<OpenConnection, Failure> {
        let tls_config = match (destination.scheme, &destination.worker) {
            (Scheme::Http, _) => None,
            (Scheme::Https, Some(worker)) => Some(tls::worker_config(worker)?),
            (Scheme::Https, None) => Some(self.web_pki.config()?),
        };
        let (stream, address) = self.connect_any(addresses, destination.port, deadline)?;
        let stream = DeadlineStream::new(stream, deadline);
        let Some(config) = tls_config else {
            deadline.check(Stage::Connect)?;
            return Ok(OpenConnection {
                connection: Connection::Plain(stream),
                address,
                peer_certificate: None,
            });
        };
        let (tls_stream, leaf) = tls::handshake(config, &destination.host, stream)?;
        if let Some(worker) = &destination.worker {
            tls::check_pin(&leaf, &worker.pin_sha256)?;
        }
        deadline.check(Stage::Handshake)?;
        Ok(OpenConnection {
            connection: Connection::Tls(Box::new(tls_stream)),
            address,
            peer_certificate: Some(leaf),
        })
    }

    /// Tries each address in order with the time left, and reports the last error, as
    /// `socket.create_connection` does. Returns the stream and the address it reached.
    fn connect_any(
        &self,
        addresses: &[IpAddr],
        port: u16,
        deadline: Deadline,
    ) -> Result<(TcpStream, IpAddr), Failure> {
        let mut last = Failure::new(FailureCode::ConnectFailed, Stage::Connect);
        for &address in addresses {
            match self.connect_one(address, port, deadline) {
                Ok(stream) => return Ok((stream, address)),
                Err(failure) => last = failure,
            }
        }
        Err(last)
    }

    /// One TCP connect to `address`, or to its `test_connect` target in a test build, waiting
    /// at most for the time left.
    fn connect_one(
        &self,
        address: IpAddr,
        port: u16,
        deadline: Deadline,
    ) -> Result<TcpStream, Failure> {
        let target = self.seams.connect_target(address, port);
        let left = deadline.time_left(Stage::Connect)?;
        TcpStream::connect_timeout(&target, left)
            .map_err(|error| Failure::from_io(&error, Stage::Connect))
    }
}

/// The addresses to try for a destination of `kind`, out of the judged answers: all of them for
/// a model, only the first for a tool or a worker (`_checked_address` and
/// `_checked_worker_address` return `answers[0]`).
pub(crate) fn candidates(kind: DestinationKind, addresses: &[IpAddr]) -> &[IpAddr] {
    match kind {
        DestinationKind::Model => addresses,
        DestinationKind::Tool | DestinationKind::Worker => addresses.get(..1).unwrap_or_default(),
    }
}

#[cfg(test)]
mod tests {
    use std::net::{IpAddr, TcpListener};
    use std::time::Instant;

    use hera_ipc::{DestinationKind, FailureCode, Stage};

    use super::{Network, candidates};
    use crate::deadline::Deadline;
    use crate::failure::Failure;

    fn ip(text: &str) -> IpAddr {
        text.parse().unwrap()
    }

    #[test]
    fn only_models_try_every_address() {
        let answers = [ip("192.0.2.1"), ip("192.0.2.2")];
        assert_eq!(candidates(DestinationKind::Model, &answers), &answers);
        assert_eq!(candidates(DestinationKind::Tool, &answers), &answers[..1]);
        assert_eq!(candidates(DestinationKind::Worker, &answers), &answers[..1]);
        assert!(candidates(DestinationKind::Tool, &[]).is_empty());
    }

    #[test]
    fn the_last_error_is_reported_and_a_later_address_can_succeed() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let open_port = listener.local_addr().unwrap().port();
        let closed_port = {
            let closed = TcpListener::bind("127.0.0.1:0").unwrap();
            closed.local_addr().unwrap().port()
        };
        let network = Network::default();
        let deadline = Deadline::start(Instant::now(), 5_000, 5_000);

        let refused = network.connect_any(&[ip("127.0.0.1")], closed_port, deadline);
        assert_eq!(
            refused.unwrap_err(),
            Failure::new(FailureCode::ConnectRefused, Stage::Connect)
        );
        let (_, reached) = network
            .connect_any(&[ip("127.0.0.1")], open_port, deadline)
            .unwrap();
        assert_eq!(reached, ip("127.0.0.1"));
    }

    #[test]
    fn no_address_and_a_passed_deadline_fail_at_connect() {
        let network = Network::default();
        let deadline = Deadline::start(Instant::now(), 5_000, 5_000);
        assert_eq!(
            network.connect_any(&[], 80, deadline).unwrap_err(),
            Failure::new(FailureCode::ConnectFailed, Stage::Connect)
        );
        let passed = Deadline::start(Instant::now(), 0, 0);
        assert_eq!(
            network
                .connect_any(&[ip("127.0.0.1")], 80, passed)
                .unwrap_err(),
            Failure::new(FailureCode::Deadline, Stage::Connect)
        );
    }
}
