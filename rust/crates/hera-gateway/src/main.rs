//! `hera-gateway`: the child process that holds the keys and opens every outbound connection.
//!
//! Python starts it with three pipes and speaks the frame protocol of `hera-ipc` on stdin and
//! stdout (DR-RUST-2 sections 3.4, 3.5 and 12). Messages are handled one at a time, with
//! blocking I/O: resolve once, judge every address, connect to the judged address, TLS with the
//! server name pinned to the destination's host (and, for a worker, mutual TLS and the pin),
//! write the request with the secret headers added, read the response. No proxy, no redirect,
//! no retry. Policy (labels, grants, scanners, the transmission log) stays in Python.
//!
//! Exit status: 0 at the end of stdin or after `shutdown`; 2 after a single `fatal` frame.
//! stderr carries log lines that never hold a key, a header value, a target or a body byte.

#![forbid(unsafe_code)]

mod connect;
mod deadline;
mod exchange;
mod failure;
mod log;
mod policy;
mod resolve;
mod seams;
mod session;
mod tls;

use std::io::{self, BufWriter, Read, Write};
use std::process::ExitCode;

#[cfg(not(feature = "test-seams"))]
use hera_ipc::message::read_production_parent_frame as read_parent_frame;
#[cfg(feature = "test-seams")]
use hera_ipc::read_parent_frame;
use hera_ipc::{ChildMessage, write_child_frame};

use crate::session::{Fatal, Flow, Session};

fn main() -> ExitCode {
    let mut input = io::stdin().lock();
    let mut output = BufWriter::new(io::stdout().lock());
    ExitCode::from(serve(&mut input, &mut output))
}

/// Answers parent frames until the input ends or `shutdown` arrives (status 0), or until a
/// fatal error (status 2).
fn serve(input: &mut impl Read, output: &mut impl Write) -> u8 {
    let mut session = Session::default();
    loop {
        let flow = match read_parent_frame(input) {
            Ok(None) => return 0,
            Ok(Some(frame)) => session.handle(frame, output),
            Err(error) => Err(Fatal::from(error)),
        };
        match flow {
            Ok(Flow::Continue) => {}
            Ok(Flow::Exit) => return 0,
            Err(fatal) => return stop(&fatal, output),
        }
    }
}

/// The one place an error becomes a frame and an exit code: logs the cause, sends one `fatal`
/// frame (best effort: the pipe may be what failed) and returns status 2.
fn stop(fatal: &Fatal, output: &mut impl Write) -> u8 {
    let code = fatal.code();
    log::fatal(code, fatal.cause());
    let _ = write_child_frame(output, &ChildMessage::Fatal { code }, &[]);
    2
}

#[cfg(test)]
mod tests {
    use hera_ipc::{ChildMessage, FatalCode, read_child_frame, write_frame};
    use serde_json::{Value, json};

    use super::serve;

    fn frames(headers: &[Value]) -> Vec<u8> {
        let mut input = Vec::new();
        for header in headers {
            write_frame(&mut input, header.to_string().as_bytes(), b"").unwrap();
        }
        input
    }

    /// Runs the loop over `input` and returns the exit status and every reply.
    fn run(input: &[u8]) -> (u8, Vec<ChildMessage>) {
        let mut output = Vec::new();
        let status = serve(&mut &input[..], &mut output);
        let mut replies = Vec::new();
        let mut rest = &output[..];
        while let Some(frame) = read_child_frame(&mut rest).unwrap() {
            replies.push(frame.message);
        }
        (status, replies)
    }

    fn hello() -> Value {
        json!({"type": "hello", "proto": 1})
    }

    fn fatal(code: FatalCode) -> ChildMessage {
        ChildMessage::Fatal { code }
    }

    #[test]
    fn empty_input_exits_cleanly() {
        assert_eq!(run(b""), (0, vec![]));
    }

    #[test]
    fn hello_then_shutdown() {
        let (status, replies) = run(&frames(&[hello(), json!({"type": "shutdown"}), hello()]));
        assert_eq!(status, 0);
        let [
            ChildMessage::HelloOk {
                proto,
                version,
                features,
            },
        ] = &replies[..]
        else {
            panic!("{replies:?}");
        };
        assert_eq!(*proto, 1);
        assert_eq!(version, env!("CARGO_PKG_VERSION"));
        assert_eq!(features.is_empty(), cfg!(not(feature = "test-seams")));
    }

    #[test]
    fn configure_answers_the_names_in_order() {
        let configure = json!({"type": "configure", "destinations": []});
        let (status, replies) = run(&frames(&[hello(), configure]));
        assert_eq!(status, 0);
        assert_eq!(replies[1], ChildMessage::Configured { names: vec![] });
    }

    #[test]
    fn hello_must_come_first_and_once() {
        let close = json!({"type": "close", "id": 1});
        assert_eq!(
            run(&frames(&[close])),
            (2, vec![fatal(FatalCode::UnexpectedMessage)])
        );
        let (status, replies) = run(&frames(&[hello(), hello()]));
        assert_eq!(status, 2);
        assert_eq!(replies[1], fatal(FatalCode::UnexpectedMessage));
    }

    #[test]
    fn only_protocol_1() {
        let hello_2 = json!({"type": "hello", "proto": 2});
        assert_eq!(
            run(&frames(&[hello_2])),
            (2, vec![fatal(FatalCode::UnsupportedProto)])
        );
    }

    #[test]
    fn frame_errors_are_fatal() {
        let mut bad_json = Vec::new();
        write_frame(&mut bad_json, b"{not json", b"").unwrap();
        assert_eq!(run(&bad_json), (2, vec![fatal(FatalCode::InvalidJson)]));
        assert_eq!(run(&[0, 0, 0]), (2, vec![fatal(FatalCode::TruncatedFrame)]));
    }

    #[test]
    fn close_answers_closed_even_when_nothing_is_held() {
        let close = json!({"type": "close", "id": 9});
        let (status, replies) = run(&frames(&[hello(), close.clone(), close]));
        assert_eq!(status, 0);
        assert_eq!(
            replies[1..],
            [
                ChildMessage::Closed { id: 9 },
                ChildMessage::Closed { id: 9 }
            ]
        );
    }
}
