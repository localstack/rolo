import datetime
import queue
import socket
import threading
import time

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from twisted.internet import ssl
from twisted.protocols.tls import TLSMemoryBIOFactory


@pytest.fixture(scope="module")
def self_signed_cert() -> tuple[bytes, bytes]:
    """A self-signed certificate and private key for ``localhost``, both PEM encoded."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
        .sign(key, hashes.SHA256())
    )
    key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    return cert.public_bytes(serialization.Encoding.PEM), key_pem


@pytest.fixture
def serve_twisted_tls_server(serve_twisted_tcp_server, self_signed_cert):
    """Like ``serve_twisted_tcp_server``, but serves the protocol factory over TLS. The server accepts ``h2`` and
    ``http/1.1`` via ALPN."""

    def _create(protocol_factory, scheme: str = "https"):
        cert_pem, key_pem = self_signed_cert
        certificate = ssl.PrivateCertificate.loadPEM(cert_pem + key_pem)
        options = ssl.CertificateOptions(
            privateKey=certificate.privateKey.original,
            certificate=certificate.original,
            acceptableProtocols=[b"h2", b"http/1.1"],
        )
        srv = serve_twisted_tcp_server(TLSMemoryBIOFactory(options, False, protocol_factory))
        srv.url = f"{scheme}://{srv.host}:{srv.port}"
        return srv

    return _create


class LatencyRelay:
    """
    A TCP relay on ``127.0.0.1`` that delays everything it forwards by half a round-trip time in each direction,
    without limiting the bandwidth, for tests that need a connection with a round trip.
    """

    def __init__(self, target_port: int, rtt: float):
        self.target_port = target_port
        self.delay = rtt / 2
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.sockets: list[socket.socket] = []
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                client, _ = self.sock.accept()
            except OSError:
                return
            upstream = socket.create_connection(("127.0.0.1", self.target_port))
            for s in (client, upstream):
                s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                self.sockets.append(s)
            self._pump(client, upstream)
            self._pump(upstream, client)

    def _pump(self, source: socket.socket, target: socket.socket):
        chunks = queue.SimpleQueue()

        def receive():
            while True:
                try:
                    data = source.recv(256 * 1024)
                except OSError:
                    data = b""
                chunks.put((time.monotonic() + self.delay, data))
                if not data:
                    return

        def send():
            while True:
                due, data = chunks.get()
                wait = due - time.monotonic()
                if wait > 0:
                    time.sleep(wait)
                try:
                    if not data:
                        target.shutdown(socket.SHUT_WR)
                        return
                    target.sendall(data)
                except OSError:
                    return

        threading.Thread(target=receive, daemon=True).start()
        threading.Thread(target=send, daemon=True).start()

    def close(self):
        self.sock.close()
        for s in self.sockets:
            s.close()


@pytest.fixture
def latency_relay():
    """Factory fixture for a ``LatencyRelay`` to a port, with a round-trip time in seconds."""
    relays = []

    def _start(target_port: int, rtt: float) -> LatencyRelay:
        relay = LatencyRelay(target_port, rtt)
        relays.append(relay)
        return relay

    yield _start

    for _relay in relays:
        _relay.close()
