//! HTTP/1.1 request writer and response reader for the HERA gateway child.
//!
//! Pure: works on byte buffers and any `std::io::Read` or `std::io::Write`, never opens a socket.
//! This crate is a placeholder created by ticket R1; ticket R2 implements it (DR-RUST-2 sections
//! 4.7 and 9).
//!
//! # Scope (section 4.7)
//!
//! HTTP/1.1 only, `Connection: close`, bodies framed by `Content-Length`, by chunked encoding or by
//! the end of the connection, and size caps on the response head and body. No keep-alive, no
//! compression, no HTTP/2. A 3xx status is returned to the caller like any other status; the
//! gateway crate turns it into `redirect_refused`.
//!
//! # Planned public interface
//!
//! Ticket R3 codes against these signatures until R2 is merged.
//!
//! - `pub fn write_request(out: &mut impl std::io::Write, request: &Request<'_>) -> Result<(), Http1Error>`
//!   writes one request: method, target, `Host`, the caller's headers, `Content-Length`,
//!   `Connection: close`, then the body. Refuses a header name or value containing CR, LF or NUL.
//! - `pub fn read_response(input: &mut impl std::io::Read, limits: Limits) -> Result<Response, Http1Error>`
//!   reads one response head and body. Refuses a head over `limits.max_head_bytes` and a body over
//!   `limits.max_body_bytes` without reading past either cap.
//! - `Request<'a>` holds `method`, `host`, `target`, `headers: &'a [(String, String)]` and
//!   `body: &'a [u8]`; `Response` holds `status: u16`, `headers: Vec<(String, String)>` and
//!   `body: Vec<u8>`; `Limits` holds the two caps.
//! - `Http1Error` is the crate's single `thiserror` enum. It separates a malformed response
//!   (`malformed_response`) from a response over a cap (`response_too_large`) and from an I/O
//!   error, so the gateway can map each to a `hera_ipc::FailureCode`.

#![forbid(unsafe_code)]
#![deny(clippy::arithmetic_side_effects)]
