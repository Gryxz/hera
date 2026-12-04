//! One total deadline per step, and a TCP stream that never waits past it.
//!
//! Mirrors `_DeadlineSocket` and `_PinnedHTTPSConnection._handshake` in `gateway.py`: a plain
//! socket timeout bounds each operation alone, so a reply dripped one byte at a time could
//! outlast it. Here the time left is re-armed before every read and write, and an operation
//! that starts after the deadline fails at once.

use std::io::{self, Read, Write};
use std::net::TcpStream;
use std::time::{Duration, Instant};

use hera_ipc::{FailureCode, Stage};

use crate::failure::Failure;

/// The moment a step must be over by.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) struct Deadline {
    expires: Instant,
}

impl Deadline {
    /// The deadline of a message received at `received`: the smaller of the message's
    /// `deadline_ms` and the destination's `timeout_ms` (DR-RUST-2 section 3.5).
    ///
    /// A limit too far ahead for the clock to represent expires at once, which can only fail
    /// safe; no `u32` of milliseconds is that far.
    pub(crate) fn start(received: Instant, deadline_ms: u32, timeout_ms: u32) -> Self {
        let limit = Duration::from_millis(u64::from(deadline_ms.min(timeout_ms)));
        Self {
            expires: received.checked_add(limit).unwrap_or(received),
        }
    }

    /// Whichever of the two deadlines comes first. An `exchange` on a held connection is bounded
    /// by its own deadline and by the one of the `open` that made the connection.
    pub(crate) fn earliest(self, other: Self) -> Self {
        Self {
            expires: self.expires.min(other.expires),
        }
    }

    /// The time left, or `None` once the deadline has passed.
    fn left(self) -> Option<Duration> {
        self.expires
            .checked_duration_since(Instant::now())
            .filter(|left| !left.is_zero())
    }

    /// The time left, or a `deadline` failure at `stage` once it has passed.
    pub(crate) fn time_left(self, stage: Stage) -> Result<Duration, Failure> {
        self.left()
            .ok_or(Failure::new(FailureCode::Deadline, stage))
    }

    /// `Ok` while time is left, else a `deadline` failure at `stage`. Mirrors the
    /// `self.monotonic() >= deadline` checks after the connect and after the read in
    /// `_call_tool` and `_post_worker`.
    pub(crate) fn check(self, stage: Stage) -> Result<(), Failure> {
        self.time_left(stage).map(|_| ())
    }

    /// The time left as an I/O result, for [`DeadlineStream`]. Python raises `TimeoutError`.
    fn io_time_left(self) -> io::Result<Duration> {
        self.left()
            .ok_or_else(|| io::Error::new(io::ErrorKind::TimedOut, "deadline passed"))
    }
}

/// A connected TCP stream whose every read and write may wait only for what is left of one
/// deadline. Mirrors `_DeadlineSocket` in `gateway.py`.
///
/// When the time runs out during an operation the operating system ends it with `WouldBlock` or
/// `TimedOut`, which [`Failure::from_io`] reports as `deadline`.
#[derive(Debug)]
pub(crate) struct DeadlineStream {
    stream: TcpStream,
    deadline: Deadline,
}

impl DeadlineStream {
    /// Wraps a connected stream.
    pub(crate) fn new(stream: TcpStream, deadline: Deadline) -> Self {
        Self { stream, deadline }
    }

    /// Replaces the deadline, for an `exchange` on a held connection.
    pub(crate) fn set_deadline(&mut self, deadline: Deadline) {
        self.deadline = deadline;
    }
}

impl Read for DeadlineStream {
    fn read(&mut self, buffer: &mut [u8]) -> io::Result<usize> {
        let left = self.deadline.io_time_left()?;
        self.stream.set_read_timeout(Some(left))?;
        self.stream.read(buffer)
    }
}

impl Write for DeadlineStream {
    fn write(&mut self, bytes: &[u8]) -> io::Result<usize> {
        let left = self.deadline.io_time_left()?;
        self.stream.set_write_timeout(Some(left))?;
        self.stream.write(bytes)
    }

    fn flush(&mut self) -> io::Result<()> {
        self.stream.flush()
    }
}

#[cfg(test)]
mod tests {
    use std::io::{ErrorKind, Read, Write};
    use std::net::{TcpListener, TcpStream};
    use std::time::{Duration, Instant};

    use hera_ipc::{FailureCode, Stage};

    use super::{Deadline, DeadlineStream};
    use crate::failure::Failure;

    #[test]
    fn the_smaller_limit_applies() {
        let now = Instant::now();
        let deadline = Deadline::start(now, 5_000, 60_000);
        assert_eq!(deadline.expires, now + Duration::from_secs(5));
        let deadline = Deadline::start(now, 60_000, 2_000);
        assert_eq!(deadline.expires, now + Duration::from_secs(2));
    }

    #[test]
    fn earliest_takes_the_sooner_one() {
        let now = Instant::now();
        let soon = Deadline::start(now, 10, 10);
        let late = Deadline::start(now, 10_000, 10_000);
        assert_eq!(soon.earliest(late), soon);
        assert_eq!(late.earliest(soon), soon);
    }

    #[test]
    fn a_passed_deadline_fails_at_the_given_stage() {
        let passed = Deadline::start(Instant::now(), 0, 1_000);
        assert_eq!(
            passed.check(Stage::Read),
            Err(Failure::new(FailureCode::Deadline, Stage::Read))
        );
        let open = Deadline::start(Instant::now(), 60_000, 60_000);
        assert!(open.check(Stage::Connect).is_ok());
        assert!(open.time_left(Stage::Connect).unwrap() > Duration::from_secs(59));
    }

    fn connected_pair() -> (TcpStream, TcpStream) {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let client = TcpStream::connect(listener.local_addr().unwrap()).unwrap();
        let (server, _) = listener.accept().unwrap();
        (client, server)
    }

    #[test]
    fn reads_and_writes_while_time_is_left() {
        let (client, mut server) = connected_pair();
        let deadline = Deadline::start(Instant::now(), 10_000, 10_000);
        let mut stream = DeadlineStream::new(client, deadline);
        stream.write_all(b"ping").unwrap();
        let mut got = [0u8; 4];
        server.read_exact(&mut got).unwrap();
        server.write_all(b"pong").unwrap();
        stream.read_exact(&mut got).unwrap();
        assert_eq!(&got, b"pong");
    }

    #[test]
    fn a_silent_peer_ends_the_read_at_the_deadline() {
        let (client, _server) = connected_pair();
        let started = Instant::now();
        let mut stream = DeadlineStream::new(client, Deadline::start(started, 200, 10_000));
        let error = stream.read(&mut [0u8; 1]).unwrap_err();
        assert!(matches!(
            error.kind(),
            ErrorKind::WouldBlock | ErrorKind::TimedOut
        ));
        assert!(started.elapsed() >= Duration::from_millis(200));
        assert!(started.elapsed() < Duration::from_secs(5));
        let after = stream.read(&mut [0u8; 1]).unwrap_err();
        assert_eq!(after.kind(), ErrorKind::TimedOut);
    }

    #[test]
    fn a_new_deadline_replaces_the_old_one() {
        let (client, _server) = connected_pair();
        let passed = Deadline::start(Instant::now(), 0, 0);
        let mut stream = DeadlineStream::new(client, passed);
        assert_eq!(stream.write(b"x").unwrap_err().kind(), ErrorKind::TimedOut);
        stream.set_deadline(Deadline::start(Instant::now(), 10_000, 10_000));
        assert_eq!(stream.write(b"x").unwrap(), 1);
    }
}
