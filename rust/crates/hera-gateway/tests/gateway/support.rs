//! Drives the built `hera-gateway` binary over its three pipes, as the Python client will.

use std::io::{self, Read, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, ChildStdout, Command, Stdio};
use std::sync::Arc;
use std::thread::{self, JoinHandle};

use hera_ipc::{ChildFrame, ChildMessage, read_child_frame, write_frame};
use serde_json::{Value, json};

use crate::servers::Log;

/// The secret header value every test destination carries. It must reach the test servers and
/// never appear on the child's stdout or stderr.
pub(crate) const SECRET: &str = "Bearer hera-invented-secret-Zq7Kp2-do-not-leak";

/// The proxy variables a child must never see (DR-RUST-2 section 3.4); removed in case the
/// test environment sets them.
const PROXY_VARIABLES: [&str; 7] = [
    "HTTPS_PROXY",
    "https_proxy",
    "HTTP_PROXY",
    "http_proxy",
    "ALL_PROXY",
    "all_proxy",
    "HERA_HTTPS_PROXY",
];

/// A file under `tests/fixtures`.
pub(crate) fn fixture(name: &str) -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("tests/fixtures")
        .join(name)
}

/// A running child and everything it has said so far.
pub(crate) struct Gateway {
    child: Child,
    stdin: Option<ChildStdin>,
    stdout: ChildStdout,
    /// Every byte read from stdout, for the leak check.
    stdout_seen: Vec<u8>,
    stderr: Option<JoinHandle<Vec<u8>>>,
    /// The logs of the servers started through [`Gateway::track`]: what they received.
    servers: Vec<Arc<Log>>,
}

impl Gateway {
    /// Starts the child. It trusts only the invented test CA (`SSL_CERT_FILE`).
    pub(crate) fn start() -> Self {
        let mut command = Command::new(env!("CARGO_BIN_EXE_hera-gateway"));
        command
            .env("SSL_CERT_FILE", fixture("ca.pem"))
            .env_remove("SSL_CERT_DIR")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());
        for variable in PROXY_VARIABLES {
            command.env_remove(variable);
        }
        let mut child = command.spawn().expect("the gateway binary starts");
        let stdin = child.stdin.take().unwrap();
        let stdout = child.stdout.take().unwrap();
        let mut stderr = child.stderr.take().unwrap();
        let stderr = thread::spawn(move || {
            let mut bytes = Vec::new();
            stderr.read_to_end(&mut bytes).unwrap();
            bytes
        });
        Self {
            child,
            stdin: Some(stdin),
            stdout,
            stdout_seen: Vec::new(),
            stderr: Some(stderr),
            servers: Vec::new(),
        }
    }

    /// Starts the child and completes `hello`.
    pub(crate) fn started() -> Self {
        let mut gateway = Self::start();
        let reply = gateway.call(&json!({"type": "hello", "proto": 1}), b"");
        assert!(
            matches!(reply.message, ChildMessage::HelloOk { proto: 1, .. }),
            "{reply:?}"
        );
        gateway
    }

    /// Remembers a server's log, so [`Finished::server_received`] covers it.
    pub(crate) fn track(&mut self, log: Arc<Log>) {
        self.servers.push(log);
    }

    /// Writes raw bytes to the child's stdin.
    pub(crate) fn send_bytes(&mut self, bytes: &[u8]) {
        let stdin = self.stdin.as_mut().expect("stdin is open");
        stdin.write_all(bytes).unwrap();
        stdin.flush().unwrap();
    }

    /// Writes one frame.
    pub(crate) fn send(&mut self, header: &Value, body: &[u8]) {
        let mut frame = Vec::new();
        write_frame(&mut frame, header.to_string().as_bytes(), body).unwrap();
        self.send_bytes(&frame);
    }

    /// Reads one frame; fails the test at the end of stdout.
    pub(crate) fn recv(&mut self) -> ChildFrame {
        self.next_frame().expect("the child answered")
    }

    /// Sends one frame and reads the answer.
    pub(crate) fn call(&mut self, header: &Value, body: &[u8]) -> ChildFrame {
        self.send(header, body);
        self.recv()
    }

    /// Sends `configure` and checks the answer.
    pub(crate) fn configure(&mut self, configure: Value) {
        let mut header = configure;
        header["type"] = json!("configure");
        let reply = self.call(&header, b"");
        assert!(
            matches!(reply.message, ChildMessage::Configured { .. }),
            "{reply:?}"
        );
    }

    fn next_frame(&mut self) -> Option<ChildFrame> {
        let mut tee = Tee {
            inner: &mut self.stdout,
            seen: &mut self.stdout_seen,
        };
        read_child_frame(&mut tee).unwrap()
    }

    /// Closes stdin, reads every frame left, waits for the exit, and checks that the secret
    /// appeared neither on stdout nor on stderr.
    pub(crate) fn finish(mut self) -> Finished {
        drop(self.stdin.take());
        let mut frames = Vec::new();
        while let Some(frame) = self.next_frame() {
            frames.push(frame);
        }
        let status = self.child.wait().unwrap().code();
        let stderr = self.stderr.take().unwrap().join().unwrap();
        let received = self.servers.iter().flat_map(|log| log.received()).collect();
        let finished = Finished {
            status,
            frames,
            stdout: std::mem::take(&mut self.stdout_seen),
            stderr,
            received,
        };
        finished.assert_no_secret();
        finished
    }
}

/// What a child said after its stdin was closed, and how it ended.
pub(crate) struct Finished {
    /// The exit status.
    pub(crate) status: Option<i32>,
    /// The frames read after stdin was closed.
    pub(crate) frames: Vec<ChildFrame>,
    stdout: Vec<u8>,
    stderr: Vec<u8>,
    received: Vec<u8>,
}

impl Finished {
    /// The secret's bytes are nowhere on stdout or stderr.
    fn assert_no_secret(&self) {
        let secret = SECRET.as_bytes();
        let key = &secret[secret.len() - 20..];
        for (name, bytes) in [("stdout", &self.stdout), ("stderr", &self.stderr)] {
            for needle in [secret, key] {
                assert!(
                    !bytes.windows(needle.len()).any(|window| window == needle),
                    "the secret appeared on {name}"
                );
            }
        }
    }

    /// Whether any tracked server received the secret.
    pub(crate) fn servers_saw_secret(&self) -> bool {
        let secret = SECRET.as_bytes();
        self.received
            .windows(secret.len())
            .any(|window| window == secret)
    }

    /// stderr as text.
    pub(crate) fn stderr(&self) -> String {
        String::from_utf8_lossy(&self.stderr).into_owned()
    }

    /// Asserts a clean exit (status 0) with no frame after stdin was closed.
    pub(crate) fn assert_clean_exit(&self) {
        assert_eq!(self.status, Some(0), "stderr: {}", self.stderr());
        assert!(self.frames.is_empty(), "{:?}", self.frames);
    }
}

/// A reader that keeps a copy of every byte it passes on.
struct Tee<'a, R> {
    inner: &'a mut R,
    seen: &'a mut Vec<u8>,
}

impl<R: Read> Read for Tee<'_, R> {
    fn read(&mut self, buffer: &mut [u8]) -> io::Result<usize> {
        let count = self.inner.read(buffer)?;
        self.seen.extend_from_slice(&buffer[..count]);
        Ok(count)
    }
}
