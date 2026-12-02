# Test certificates for the `hera-gateway` integration tests

Invented for tests; trusts nothing. Every certificate and key here was made with the commands
below for the local test servers in `tests/`, and is trusted only by a gateway child that a test
starts with `SSL_CERT_FILE` pointing at `ca.pem`. They are EC P-256 and valid for 100 years, as
in `tests/test_gateway_worker.py`. The CA key was deleted after signing `tool.pem`, so nothing
new can be issued under `ca.pem`.

| File | What it is | Used by |
|---|---|---|
| `ca.pem` | Self-signed test CA | The child's trust store (`SSL_CERT_FILE`) |
| `tool.pem`, `tool.key` | Leaf for `DNS:tool.hera.test`, signed by `ca.pem` | The TLS server behind a `tool` destination |
| `worker.pem`, `worker.key` | Self-signed worker certificate | The mutual-TLS worker server; the tests pin its SHA-256 |
| `client.pem`, `client.key` | Self-signed client certificate | The worker destination's `client_cert_path` and `client_key_path` |

Commands (OpenSSL 3.0), run in this directory:

```sh
openssl req -x509 -new -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes \
  -keyout ca.key -out ca.pem -days 36500 -subj "/CN=HERA invented test CA" \
  -addext "basicConstraints=critical,CA:TRUE" -addext "keyUsage=critical,keyCertSign,cRLSign"
openssl req -new -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes \
  -keyout tool.key -out tool.csr -subj "/CN=tool.hera.test"
printf 'basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\nsubjectAltName=DNS:tool.hera.test\n' > tool.ext
openssl x509 -req -in tool.csr -CA ca.pem -CAkey ca.key -set_serial 2 -days 36500 \
  -extfile tool.ext -out tool.pem
rm tool.csr tool.ext ca.key
openssl req -x509 -new -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes \
  -keyout worker.key -out worker.pem -days 36500 -subj "/CN=worker.hera.test"
openssl req -x509 -new -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes \
  -keyout client.key -out client.pem -days 36500 -subj "/CN=HERA invented client"
```
