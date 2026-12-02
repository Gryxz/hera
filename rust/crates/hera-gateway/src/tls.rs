//! TLS for `https` destinations (stage `handshake`), with `rustls` on the `ring` provider.
//!
//! Two client configurations, mirroring `gateway.py`:
//!
//! - model and tool destinations: the system trust store, the server name pinned to the
//!   destination's host, normal certificate and host name verification, TLS 1.2 and 1.3
//!   (`_PinnedHTTPSConnection` with `ssl.create_default_context()`);
//! - worker destinations: TLS 1.3 only, this member's client certificate, no CA and no host name
//!   check, and the worker's leaf certificate compared with its pin after the handshake and
//!   before any request byte (`worker_tls_context` and `_post_worker`).

use std::fmt::Write as _;
use std::io;
use std::sync::Arc;

use hera_ipc::{FailureCode, Stage, WorkerTls};
use rustls::client::danger::{HandshakeSignatureValid, ServerCertVerified, ServerCertVerifier};
use rustls::crypto::{CryptoProvider, WebPkiSupportedAlgorithms};
use rustls::{ClientConfig, ClientConnection, DigitallySignedStruct, RootCertStore, StreamOwned};
use rustls_pki_types::pem::PemObject;
use rustls_pki_types::{CertificateDer, PrivateKeyDer, ServerName, UnixTime};
use sha2::{Digest, Sha256};

use crate::deadline::DeadlineStream;
use crate::failure::Failure;

/// A TLS connection over a deadline-bounded TCP stream.
pub(crate) type TlsStream = StreamOwned<ClientConnection, DeadlineStream>;

/// The `ring` provider, the only one the workspace allows (DR-RUST-2 section 4.7).
fn provider() -> Arc<CryptoProvider> {
    Arc::new(rustls::crypto::ring::default_provider())
}

/// Builds and caches the client configuration of model and tool destinations.
///
/// The trust store is read from the system once, on the first `https` connection, as
/// `ssl.create_default_context()` reads it once per context. `rustls-native-certs` honours
/// `SSL_CERT_FILE` and `SSL_CERT_DIR`, as OpenSSL does for Python.
#[derive(Debug, Default)]
pub(crate) struct WebPki {
    config: Option<Arc<ClientConfig>>,
}

impl WebPki {
    /// The configuration, built on first use. Fails with `tls_failed` at stage `check` if
    /// rustls refuses the provider's protocol versions, which only a broken build could cause.
    /// A trust store that is empty or unreadable is not an error here: every certificate then
    /// fails verification with `certificate_invalid`, as it would in Python.
    pub(crate) fn config(&mut self) -> Result<Arc<ClientConfig>, Failure> {
        if let Some(config) = &self.config {
            return Ok(Arc::clone(config));
        }
        let mut roots = RootCertStore::empty();
        roots.add_parsable_certificates(rustls_native_certs::load_native_certs().certs);
        let config = ClientConfig::builder_with_provider(provider())
            .with_safe_default_protocol_versions()
            .map_err(|_| setup_failed())?
            .with_root_certificates(roots)
            .with_no_client_auth();
        let config = Arc::new(config);
        self.config = Some(Arc::clone(&config));
        Ok(config)
    }
}

/// The client configuration of a worker. Mirrors `worker_tls_context`: TLS 1.3 only, the client
/// certificate chain and key read from their PEM files now (at every `open`, as Python builds
/// the context per call), and [`AnyServerCertificate`] in place of CA and host name checks.
///
/// Fails with `tls_failed` at stage `check` when a file cannot be read or holds no usable
/// certificate or key, as `load_cert_chain` raising makes `_post_worker` refuse the call.
pub(crate) fn worker_config(worker: &WorkerTls) -> Result<Arc<ClientConfig>, Failure> {
    let chain: Vec<CertificateDer<'static>> =
        CertificateDer::pem_file_iter(&worker.client_cert_path)
            .map_err(|_| setup_failed())?
            .collect::<Result<_, _>>()
            .map_err(|_| setup_failed())?;
    if chain.is_empty() {
        return Err(setup_failed());
    }
    let key = PrivateKeyDer::from_pem_file(&worker.client_key_path).map_err(|_| setup_failed())?;
    let provider = provider();
    let verifier = Arc::new(AnyServerCertificate {
        algorithms: provider.signature_verification_algorithms,
    });
    let config = ClientConfig::builder_with_provider(provider)
        .with_protocol_versions(&[&rustls::version::TLS13])
        .map_err(|_| setup_failed())?
        .dangerous()
        .with_custom_certificate_verifier(verifier)
        .with_client_auth_cert(chain, key)
        .map_err(|_| setup_failed())?;
    Ok(Arc::new(config))
}

/// Runs the TLS handshake with `host` as the server name, bounded by the stream's deadline.
/// Mirrors `_PinnedHTTPSConnection.connect` and `_handshake`. Returns the connection and the
/// peer's leaf certificate in DER.
///
/// Fails at stage `check` (`tls_failed`) when `host` is neither a DNS name nor an address, and
/// at stage `handshake` as [`Failure::from_io`] classifies the error otherwise; a server that
/// sends no certificate is `certificate_invalid`.
pub(crate) fn handshake(
    config: Arc<ClientConfig>,
    host: &str,
    stream: DeadlineStream,
) -> Result<(TlsStream, Vec<u8>), Failure> {
    let server_name = ServerName::try_from(host.to_owned()).map_err(|_| setup_failed())?;
    let connection = ClientConnection::new(config, server_name).map_err(|_| setup_failed())?;
    let mut tls = StreamOwned::new(connection, stream);
    while tls.conn.is_handshaking() {
        tls.conn
            .complete_io(&mut tls.sock)
            .map_err(|error| Failure::from_io(&error, Stage::Handshake))?;
    }
    let leaf = tls
        .conn
        .peer_certificates()
        .and_then(<[CertificateDer<'_>]>::first)
        .map(|leaf| leaf.as_ref().to_vec())
        .ok_or(Failure::new(
            FailureCode::CertificateInvalid,
            Stage::Handshake,
        ))?;
    Ok((tls, leaf))
}

/// Reads from a TLS stream, treating a close without `close_notify` as the end of the input.
///
/// Python's `ssl` sockets do the same (`suppress_ragged_eofs=True`), so a body that runs to the
/// end of the connection ends there, and a `Content-Length` body cut short is `incomplete_body`
/// rather than a TLS error.
pub(crate) fn read_suppressing_ragged_eof(
    tls: &mut TlsStream,
    buffer: &mut [u8],
) -> io::Result<usize> {
    match io::Read::read(tls, buffer) {
        Err(error) if error.kind() == io::ErrorKind::UnexpectedEof => Ok(0),
        result => result,
    }
}

/// Lower-case hex SHA-256 of a certificate in DER: the `peer_cert_sha256` field, and the form of
/// a worker's `pin_sha256` (`content_hash` in Python).
pub(crate) fn sha256_hex(der: &[u8]) -> String {
    let mut hex = String::with_capacity(64);
    for byte in Sha256::digest(der) {
        // Writing to a `String` cannot fail.
        let _ = write!(hex, "{byte:02x}");
    }
    hex
}

/// Compares a worker's leaf certificate with its pin. Mirrors the pin check of `_post_worker`:
/// on a mismatch the caller closes the connection before any request byte, and the failure is
/// `pin_mismatch` at stage `handshake`.
pub(crate) fn check_pin(leaf: &[u8], pin_sha256: &str) -> Result<(), Failure> {
    if !leaf.is_empty() && sha256_hex(leaf) == pin_sha256 {
        Ok(())
    } else {
        Err(Failure::new(FailureCode::PinMismatch, Stage::Handshake))
    }
}

/// `tls_failed` at stage `check`: the TLS settings could not be prepared.
fn setup_failed() -> Failure {
    Failure::new(FailureCode::TlsFailed, Stage::Check)
}

/// The server certificate verifier of a worker connection: any certificate is accepted, because
/// the worker's identity is its pinned fingerprint, which the gateway compares after the
/// handshake (`verify_mode = CERT_NONE` and `check_hostname = False` in `worker_tls_context`).
///
/// The handshake signature is still verified with the provider's algorithms, so the peer must
/// hold the private key of the certificate it shows: a pinned certificate cannot be replayed.
#[derive(Debug)]
struct AnyServerCertificate {
    algorithms: WebPkiSupportedAlgorithms,
}

impl ServerCertVerifier for AnyServerCertificate {
    fn verify_server_cert(
        &self,
        _end_entity: &CertificateDer<'_>,
        _intermediates: &[CertificateDer<'_>],
        _server_name: &ServerName<'_>,
        _ocsp_response: &[u8],
        _now: UnixTime,
    ) -> Result<ServerCertVerified, rustls::Error> {
        Ok(ServerCertVerified::assertion())
    }

    fn verify_tls12_signature(
        &self,
        message: &[u8],
        cert: &CertificateDer<'_>,
        dss: &DigitallySignedStruct,
    ) -> Result<HandshakeSignatureValid, rustls::Error> {
        rustls::crypto::verify_tls12_signature(message, cert, dss, &self.algorithms)
    }

    fn verify_tls13_signature(
        &self,
        message: &[u8],
        cert: &CertificateDer<'_>,
        dss: &DigitallySignedStruct,
    ) -> Result<HandshakeSignatureValid, rustls::Error> {
        rustls::crypto::verify_tls13_signature(message, cert, dss, &self.algorithms)
    }

    fn supported_verify_schemes(&self) -> Vec<rustls::SignatureScheme> {
        self.algorithms.supported_schemes()
    }
}

#[cfg(test)]
mod tests {
    use std::path::{Path, PathBuf};

    use hera_ipc::{FailureCode, Stage, WorkerTls};

    use super::{WebPki, check_pin, sha256_hex, worker_config};
    use crate::failure::Failure;

    fn fixture(name: &str) -> PathBuf {
        Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("tests/fixtures")
            .join(name)
    }

    fn worker(cert: &str, key: &str) -> WorkerTls {
        WorkerTls {
            client_cert_path: fixture(cert),
            client_key_path: fixture(key),
            pin_sha256: "00".repeat(32),
        }
    }

    #[test]
    fn sha256_hex_is_lower_case_hex() {
        assert_eq!(
            sha256_hex(b"abc"),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        );
    }

    #[test]
    fn the_pin_must_match_a_non_empty_leaf() {
        let pin = sha256_hex(b"leaf");
        assert_eq!(check_pin(b"leaf", &pin), Ok(()));
        let mismatch = Err(Failure::new(FailureCode::PinMismatch, Stage::Handshake));
        assert_eq!(check_pin(b"other", &pin), mismatch);
        assert_eq!(check_pin(b"", &sha256_hex(b"")), mismatch);
    }

    #[test]
    fn worker_config_reads_the_client_certificate_and_key() {
        let config = worker_config(&worker("client.pem", "client.key")).unwrap();
        assert!(config.client_auth_cert_resolver.has_certs());
    }

    #[test]
    fn worker_config_refuses_unusable_files() {
        let setup_failed = Failure::new(FailureCode::TlsFailed, Stage::Check);
        let cases = [
            ("missing.pem", "client.key"),
            ("client.pem", "missing.key"),
            ("client.key", "client.key"),
            ("client.pem", "client.pem"),
            ("client.pem", "worker.key"),
        ];
        for (cert, key) in cases {
            assert_eq!(
                worker_config(&worker(cert, key)).err(),
                Some(setup_failed),
                "{cert} {key}"
            );
        }
    }

    #[test]
    fn the_web_pki_config_is_built_once() {
        let mut web_pki = WebPki::default();
        let first = web_pki.config().unwrap();
        let second = web_pki.config().unwrap();
        assert!(std::sync::Arc::ptr_eq(&first, &second));
    }
}
