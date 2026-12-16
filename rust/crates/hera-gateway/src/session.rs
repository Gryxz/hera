//! The child's state between messages, and one handler per parent message (DR-RUST-2 sections
//! 3.4, 3.5 and 12.1).
//!
//! Messages are handled one at a time, in order. `hello` must come first and only once. The
//! child holds at most one connection, made by `open` and used by the `exchange` with the same
//! `id` and `dest`; the rules for dropping it are those of `hera_ipc::Open`.

use std::io::Write;
use std::time::Instant;

use hera_ipc::{
    ChildMessage, Configure, Destination, Exchange, ExchangeFailure, ExchangeResponse, FatalCode,
    IpcError, Open, Opened, PROTOCOL_VERSION, ParentFrame, ParentMessage, Resolve, Stage,
    TEST_SEAMS, write_child_frame,
};

use crate::connect::{self, Network, OpenConnection};
use crate::deadline::Deadline;
use crate::exchange::{self, RESPONSE_TOO_LARGE};
use crate::failure::Failure;
use crate::log;
use crate::policy::{self, Purpose};
use crate::resolve;
use crate::seams::Seams;
use crate::tls::sha256_hex;

/// What the main loop does after a message.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum Flow {
    /// Read the next message.
    Continue,
    /// Exit with status 0: the parent sent `shutdown`.
    Exit,
}

/// Why the child must stop: answered by one `fatal` frame and exit status 2.
#[derive(Debug, thiserror::Error)]
pub(crate) enum Fatal {
    /// A frame could not be read, decoded or written.
    #[error(transparent)]
    Frame(#[from] IpcError),
    /// A valid message that is not allowed now: anything before `hello`, or a second `hello`.
    #[error("a message arrived that is not allowed at this point")]
    UnexpectedMessage,
    /// `hello` asked for a protocol version other than 1.
    #[error("hello asked for an unsupported protocol version")]
    UnsupportedProto,
}

impl Fatal {
    /// The `fatal.code` to send.
    pub(crate) fn code(&self) -> FatalCode {
        match self {
            Self::Frame(error) => error.fatal_code(),
            Self::UnexpectedMessage => FatalCode::UnexpectedMessage,
            Self::UnsupportedProto => FatalCode::UnsupportedProto,
        }
    }

    /// The frame error behind this, for the log line.
    pub(crate) fn cause(&self) -> Option<&IpcError> {
        match self {
            Self::Frame(error) => Some(error),
            Self::UnexpectedMessage | Self::UnsupportedProto => None,
        }
    }
}

/// One successful answer: a message and its body.
#[derive(Debug)]
struct Reply {
    message: ChildMessage,
    body: Vec<u8>,
}

impl Reply {
    /// An answer whose body is empty.
    fn bare(message: ChildMessage) -> Self {
        Self {
            message,
            body: Vec::new(),
        }
    }
}

/// The connection an `open` made, waiting for its `exchange`.
#[derive(Debug)]
struct Held {
    /// The `id` of the `open`.
    id: u64,
    /// The `dest` of the `open`.
    dest: String,
    /// The connection, past the handshake and the pin check.
    open: OpenConnection,
    /// The deadline of the `open`, which also bounds the `exchange`.
    deadline: Deadline,
}

/// Everything the child remembers between messages.
#[derive(Debug, Default)]
pub(crate) struct Session {
    hello_seen: bool,
    destinations: Vec<Destination>,
    network: Network,
    held: Option<Held>,
}

impl Session {
    /// Handles one message from the parent and writes its answer to `out`.
    ///
    /// # Errors
    ///
    /// [`Fatal`] for a message out of order, an unsupported protocol version, or a reply that
    /// cannot be written. Every other problem is answered with a `failure` frame.
    pub(crate) fn handle(
        &mut self,
        frame: ParentFrame,
        out: &mut impl Write,
    ) -> Result<Flow, Fatal> {
        let received = Instant::now();
        let ParentFrame { message, body } = frame;
        match message {
            ParentMessage::Hello { proto } => self.on_hello(proto, out),
            _ if !self.hello_seen => Err(Fatal::UnexpectedMessage),
            ParentMessage::Configure(configure) => self.on_configure(configure, out),
            ParentMessage::Resolve(resolve) => {
                let result = self.on_resolve(&resolve);
                self.answer(out, "resolve", resolve.id, &resolve.dest, result)
            }
            ParentMessage::Open(open) => {
                let result = self.on_open(&open, received);
                self.answer(out, "open", open.id, &open.dest, result)
            }
            ParentMessage::Exchange(exchange) => {
                let result = self.on_exchange(&exchange, &body, received);
                self.answer(out, "exchange", exchange.id, &exchange.dest, result)
            }
            ParentMessage::Close { id } => {
                self.held = None;
                write(out, &Reply::bare(ChildMessage::Closed { id }))
            }
            ParentMessage::Shutdown {} => Ok(Flow::Exit),
        }
    }

    /// `hello`: accepted once, for protocol version 1, and answered with `hello_ok`, whose
    /// `features` list `test-seams` exactly when `hera-ipc` accepts the seam fields
    /// ([`TEST_SEAMS`]).
    fn on_hello(&mut self, proto: u32, out: &mut impl Write) -> Result<Flow, Fatal> {
        if self.hello_seen {
            return Err(Fatal::UnexpectedMessage);
        }
        if proto != PROTOCOL_VERSION {
            return Err(Fatal::UnsupportedProto);
        }
        self.hello_seen = true;
        let features = if TEST_SEAMS {
            vec!["test-seams".to_owned()]
        } else {
            Vec::new()
        };
        let hello_ok = ChildMessage::HelloOk {
            proto: PROTOCOL_VERSION,
            version: env!("CARGO_PKG_VERSION").to_owned(),
            features,
        };
        write(out, &Reply::bare(hello_ok))
    }

    /// `configure`: drops a held connection, replaces the destinations and the test seams, and
    /// answers `configured` with the names in order.
    fn on_configure(
        &mut self,
        mut configure: Configure,
        out: &mut impl Write,
    ) -> Result<Flow, Fatal> {
        self.held = None;
        self.network.seams = Seams::take_from(&mut configure);
        self.destinations = configure.destinations;
        let names = self
            .destinations
            .iter()
            .map(|destination| destination.name.clone())
            .collect();
        write(out, &Reply::bare(ChildMessage::Configured { names }))
    }

    /// `resolve`: every address of the destination's host, unjudged. Leaves a held connection
    /// as it is.
    fn on_resolve(&self, resolve: &Resolve) -> Result<Reply, Failure> {
        let destination = policy::find(&self.destinations, &resolve.dest)?;
        policy::check_destination(destination, Purpose::Resolve)?;
        let addresses =
            resolve::resolve_host(&destination.host, destination.port, &self.network.seams)?;
        Ok(Reply::bare(ChildMessage::Resolved {
            id: resolve.id,
            addresses: addresses.iter().map(ToString::to_string).collect(),
        }))
    }

    /// `open`: drops a held connection, judges the address, connects, completes TLS and the
    /// pin check, then holds the connection and answers `opened` with the leaf certificate.
    fn on_open(&mut self, open: &Open, received: Instant) -> Result<Reply, Failure> {
        self.held = None;
        let destination = policy::find(&self.destinations, &open.dest)?;
        policy::check_destination(destination, Purpose::Open)?;
        let deadline = Deadline::start(received, open.deadline_ms, destination.timeout_ms);
        let address = resolve::judge_text(destination.kind, &open.address, &self.network.seams)?;
        let connection = self.network.open(destination, &[address], deadline)?;
        let opened = Opened {
            id: open.id,
            address: connection.address.to_string(),
            peer_cert_sha256: connection.peer_certificate.as_deref().map(sha256_hex),
        };
        let leaf = connection.peer_certificate.clone().unwrap_or_default();
        self.held = Some(Held {
            id: open.id,
            dest: destination.name.clone(),
            open: connection,
            deadline,
        });
        Ok(Reply {
            message: ChildMessage::Opened(opened),
            body: leaf,
        })
    }

    /// `exchange`: on the held connection if its `id` and `dest` match (any other held
    /// connection is dropped first), else one-shot. The connection is closed when it ends.
    fn on_exchange(
        &mut self,
        exchange: &Exchange,
        body: &[u8],
        received: Instant,
    ) -> Result<Reply, Failure> {
        let held = self
            .held
            .take()
            .filter(|held| held.id == exchange.id && held.dest == exchange.dest);
        let destination = policy::find(&self.destinations, &exchange.dest)?;
        policy::check_destination(destination, Purpose::Exchange)?;
        let request = exchange::prepare(destination, exchange, body)?;
        let own_deadline = Deadline::start(received, exchange.deadline_ms, destination.timeout_ms);
        let (mut open, deadline) = match held {
            Some(held) => {
                let deadline = own_deadline.earliest(held.deadline);
                let mut open = held.open;
                open.connection.set_deadline(deadline);
                (open, deadline)
            }
            None => (
                one_shot_open(&mut self.network, destination, own_deadline)?,
                own_deadline,
            ),
        };
        let response = exchange::send(&mut open.connection, &request)?;
        deadline.check(Stage::Read)?;
        let header = ExchangeResponse {
            id: exchange.id,
            status: response.status,
            headers: response.headers,
            address: open.address.to_string(),
            peer_cert_sha256: open.peer_certificate.as_deref().map(sha256_hex),
        };
        Ok(Reply {
            message: ChildMessage::Response(header),
            body: response.body,
        })
    }

    /// Writes the answer of a `resolve`, `open` or `exchange`: its reply, or a `failure` that
    /// is also logged. A response whose headers do not fit in a frame header becomes
    /// `response_too_large` at stage `read`; nothing has been written when that is found.
    fn answer(
        &self,
        out: &mut impl Write,
        message_type: &'static str,
        id: u64,
        dest: &str,
        result: Result<Reply, Failure>,
    ) -> Result<Flow, Fatal> {
        let failure = match result.map(|reply| write(out, &reply)) {
            Ok(Err(Fatal::Frame(IpcError::HeaderLength { .. }))) => RESPONSE_TOO_LARGE,
            Ok(written) => return written,
            Err(failure) => failure,
        };
        let configured = self
            .destinations
            .iter()
            .any(|destination| destination.name == dest);
        log::failed(message_type, id, configured.then_some(dest), failure);
        let header = ExchangeFailure {
            id,
            code: failure.code,
            stage: failure.stage,
            may_have_arrived: failure.may_have_arrived(),
        };
        write(out, &Reply::bare(ChildMessage::Failure(header)))
    }
}

/// The one-shot path's network steps: resolve, check the deadline, judge every address, then
/// connect to the first (tool, worker) or to the first that accepts (model).
fn one_shot_open(
    network: &mut Network,
    destination: &Destination,
    deadline: Deadline,
) -> Result<OpenConnection, Failure> {
    let addresses = resolve::resolve_host(&destination.host, destination.port, &network.seams)?;
    deadline.check(Stage::Resolve)?;
    resolve::judge_all(destination.kind, &addresses, &network.seams)?;
    network.open(
        destination,
        connect::candidates(destination.kind, &addresses),
        deadline,
    )
}

/// Writes one reply frame.
fn write(out: &mut impl Write, reply: &Reply) -> Result<Flow, Fatal> {
    write_child_frame(out, &reply.message, &reply.body)?;
    Ok(Flow::Continue)
}
