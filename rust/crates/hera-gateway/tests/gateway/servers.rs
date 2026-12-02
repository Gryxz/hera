//! Local test servers written with std and rustls: plain HTTP, TLS with a leaf signed by the
//! invented test CA, and worker mutual TLS. Each connection gets its own thread; every server
//! counts its connections and keeps every request byte it received.

use std::fmt::Write as _;
use std::io::{Read, Write};
use std::net::{SocketAddr, TcpListener, TcpStream};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::Duration;

use rustls::{ServerConfig, ServerConnection, StreamOwned};

/// What a server does with each connection.
#[derive(Debug, Clone)]
pub(crate) enum Behaviour {
    /// Reads the request, writes these bytes, and closes.
    Respond(Vec<u8>),
    /// Reads the request, waits, then writes the bytes and closes.
    RespondAfter(Duration, Vec<u8>),
    /// Accepts the TCP connection and neither reads nor writes for this long.
    #[cfg(feature = "test-seams")]
    Stall(Duration),
}

/// What a server saw.
#[derive(Debug, Default)]
pub(crate) struct Log {
    connections: AtomicUsize,
    /// Connections whose handling has ended.
    finished: AtomicUsize,
    received: Mutex<Vec<u8>>,
    client_certificates: Mutex<Vec<Vec<u8>>>,
}

impl Log {
    /// Every request byte received, over all connections.
    pub(crate) fn received(&self) -> Vec<u8> {
        self.received.lock().unwrap().clone()
    }
}

/// A server on a free loopback port, serving until the test process ends.
pub(crate) struct Server {
    address: SocketAddr,
    log: Arc<Log>,
}

impl Server {
    /// A cleartext HTTP server.
    pub(crate) fn plain(behaviour: Behaviour) -> Self {
        Self::spawn(None, behaviour)
    }

    /// A server whose TLS settings are `config`.
    #[cfg(feature = "test-seams")]
    pub(crate) fn tls(config: ServerConfig, behaviour: Behaviour) -> Self {
        Self::spawn(Some(Arc::new(config)), behaviour)
    }

    fn spawn(config: Option<Arc<ServerConfig>>, behaviour: Behaviour) -> Self {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let address = listener.local_addr().unwrap();
        let log = Arc::new(Log::default());
        let server_log = Arc::clone(&log);
        thread::spawn(move || {
            for stream in listener.incoming() {
                let Ok(stream) = stream else { continue };
                server_log.connections.fetch_add(1, Ordering::SeqCst);
                let (config, behaviour, log) =
                    (config.clone(), behaviour.clone(), Arc::clone(&server_log));
                thread::spawn(move || {
                    serve_connection(stream, config, &behaviour, &log);
                    log.finished.fetch_add(1, Ordering::SeqCst);
                });
            }
        });
        Self { address, log }
    }

    /// The loopback socket address it listens on.
    pub(crate) fn address(&self) -> SocketAddr {
        self.address
    }

    /// Its log, to hand to [`crate::support::Gateway::track`].
    pub(crate) fn log(&self) -> Arc<Log> {
        Arc::clone(&self.log)
    }

    /// How many TCP connections it accepted.
    pub(crate) fn connections(&self) -> usize {
        self.log.connections.load(Ordering::SeqCst)
    }

    /// Every request byte it received.
    pub(crate) fn received(&self) -> Vec<u8> {
        self.log.received()
    }

    /// Waits until every accepted connection has been handled to its end, so that what the
    /// server received is complete. Fails the test after ten seconds.
    pub(crate) fn wait_until_idle(&self) {
        for _ in 0..1_000 {
            let finished = self.log.finished.load(Ordering::SeqCst);
            if finished == self.connections() {
                return;
            }
            thread::sleep(Duration::from_millis(10));
        }
        panic!("the server is still handling a connection");
    }

    /// The client certificates presented to it, one per TLS connection that had one.
    #[cfg(feature = "test-seams")]
    pub(crate) fn client_certificates(&self) -> Vec<Vec<u8>> {
        self.log.client_certificates.lock().unwrap().clone()
    }
}

/// A response with a `Content-Length` body.
pub(crate) fn response(status_line: &str, headers: &[(&str, &str)], body: &[u8]) -> Vec<u8> {
    let mut head = format!(
        "HTTP/1.1 {status_line}\r\nContent-Length: {}\r\n",
        body.len()
    );
    for (name, value) in headers {
        write!(head, "{name}: {value}\r\n").unwrap();
    }
    head.push_str("\r\n");
    let mut bytes = head.into_bytes();
    bytes.extend_from_slice(body);
    bytes
}

fn serve_connection(
    stream: TcpStream,
    config: Option<Arc<ServerConfig>>,
    behaviour: &Behaviour,
    log: &Log,
) {
    #[cfg(feature = "test-seams")]
    if let Behaviour::Stall(duration) = behaviour {
        thread::sleep(*duration);
        return;
    }
    stream
        .set_read_timeout(Some(Duration::from_secs(10)))
        .unwrap();
    let Some(config) = config else {
        let mut stream = stream;
        exchange(&mut stream, behaviour, log);
        return;
    };
    let connection = ServerConnection::new(config).unwrap();
    let mut tls = StreamOwned::new(connection, stream);
    exchange(&mut tls, behaviour, log);
    if let Some(certificate) = tls.conn.peer_certificates().and_then(|chain| chain.first()) {
        let der = certificate.as_ref().to_vec();
        log.client_certificates.lock().unwrap().push(der);
    }
    tls.conn.send_close_notify();
    let _ = tls.flush();
}

/// Reads one request and answers it as `behaviour` says. Nothing is written if no request
/// byte arrived.
fn exchange(stream: &mut (impl Read + Write), behaviour: &Behaviour, log: &Log) {
    let request = read_request(stream);
    log.received.lock().unwrap().extend_from_slice(&request);
    if request.is_empty() {
        return;
    }
    let reply = match behaviour {
        Behaviour::Respond(bytes) => bytes,
        Behaviour::RespondAfter(delay, bytes) => {
            thread::sleep(*delay);
            bytes
        }
        #[cfg(feature = "test-seams")]
        Behaviour::Stall(_) => return,
    };
    let _ = stream.write_all(reply);
    let _ = stream.flush();
}

/// Reads a request head and its `Content-Length` body, or whatever arrived before an error or
/// the end of the connection.
fn read_request(stream: &mut impl Read) -> Vec<u8> {
    let mut request = Vec::new();
    let mut buffer = [0u8; 4096];
    loop {
        if let Some(head_end) = find(&request, b"\r\n\r\n") {
            let wanted = head_end + 4 + content_length(&request[..head_end]);
            if request.len() >= wanted {
                return request;
            }
        }
        match stream.read(&mut buffer) {
            Ok(0) | Err(_) => return request,
            Ok(count) => request.extend_from_slice(&buffer[..count]),
        }
    }
}

fn content_length(head: &[u8]) -> usize {
    String::from_utf8_lossy(head)
        .lines()
        .find_map(|line| {
            let (name, value) = line.split_once(':')?;
            name.eq_ignore_ascii_case("content-length")
                .then(|| value.trim().parse().ok())?
        })
        .unwrap_or(0)
}

/// The position of `needle` in `haystack`.
pub(crate) fn find(haystack: &[u8], needle: &[u8]) -> Option<usize> {
    haystack
        .windows(needle.len())
        .position(|window| window == needle)
}

/// TLS settings of the test servers, from the invented certificates in `tests/fixtures`.
#[cfg(feature = "test-seams")]
pub(crate) mod tls {
    use std::sync::Arc;

    use rustls::crypto::{CryptoProvider, WebPkiSupportedAlgorithms};
    use rustls::server::danger::{ClientCertVerified, ClientCertVerifier};
    use rustls::{DigitallySignedStruct, DistinguishedName, ServerConfig, SignatureScheme};
    use rustls_pki_types::pem::PemObject;
    use rustls_pki_types::{CertificateDer, PrivateKeyDer, UnixTime};

    use crate::support::fixture;

    fn provider() -> Arc<CryptoProvider> {
        Arc::new(rustls::crypto::ring::default_provider())
    }

    fn certificate(name: &str) -> CertificateDer<'static> {
        CertificateDer::from_pem_file(fixture(name)).unwrap()
    }

    fn key(name: &str) -> PrivateKeyDer<'static> {
        PrivateKeyDer::from_pem_file(fixture(name)).unwrap()
    }

    /// The DER of a fixture certificate.
    pub(crate) fn der(name: &str) -> Vec<u8> {
        certificate(name).as_ref().to_vec()
    }

    /// A server for `tool.hera.test` presenting `cert`, TLS 1.2 and 1.3, no client certificate.
    pub(crate) fn web(cert: &str, key_file: &str) -> ServerConfig {
        ServerConfig::builder_with_provider(provider())
            .with_safe_default_protocol_versions()
            .unwrap()
            .with_no_client_auth()
            .with_single_cert(vec![certificate(cert)], key(key_file))
            .unwrap()
    }

    /// A worker: `worker.pem`, a client certificate required (any is accepted, as the worker
    /// pins it itself), and only the given TLS versions.
    pub(crate) fn worker(versions: &[&'static rustls::SupportedProtocolVersion]) -> ServerConfig {
        let provider = provider();
        let verifier = Arc::new(AnyClient {
            algorithms: provider.signature_verification_algorithms,
        });
        ServerConfig::builder_with_provider(provider)
            .with_protocol_versions(versions)
            .unwrap()
            .with_client_cert_verifier(verifier)
            .with_single_cert(vec![certificate("worker.pem")], key("worker.key"))
            .unwrap()
    }

    /// Requires a client certificate and accepts any, checking only the handshake signature.
    #[derive(Debug)]
    struct AnyClient {
        algorithms: WebPkiSupportedAlgorithms,
    }

    impl ClientCertVerifier for AnyClient {
        fn root_hint_subjects(&self) -> &[DistinguishedName] {
            &[]
        }

        fn verify_client_cert(
            &self,
            _end_entity: &CertificateDer<'_>,
            _intermediates: &[CertificateDer<'_>],
            _now: UnixTime,
        ) -> Result<ClientCertVerified, rustls::Error> {
            Ok(ClientCertVerified::assertion())
        }

        fn verify_tls12_signature(
            &self,
            message: &[u8],
            cert: &CertificateDer<'_>,
            dss: &DigitallySignedStruct,
        ) -> Result<rustls::client::danger::HandshakeSignatureValid, rustls::Error> {
            rustls::crypto::verify_tls12_signature(message, cert, dss, &self.algorithms)
        }

        fn verify_tls13_signature(
            &self,
            message: &[u8],
            cert: &CertificateDer<'_>,
            dss: &DigitallySignedStruct,
        ) -> Result<rustls::client::danger::HandshakeSignatureValid, rustls::Error> {
            rustls::crypto::verify_tls13_signature(message, cert, dss, &self.algorithms)
        }

        fn supported_verify_schemes(&self) -> Vec<SignatureScheme> {
            self.algorithms.supported_schemes()
        }
    }
}
