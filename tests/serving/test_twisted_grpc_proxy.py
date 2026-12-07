"""Tests for ``GrpcStreamProxy``, with grpcio clients and upstreams, and raw HTTP/2 where the tests compare frames."""

import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import grpc
import h2.config
import h2.connection
import h2.events
import pytest

from rolo import Request, Router, route
from rolo.gateway import Gateway
from rolo.gateway.handlers import RouterHandler
from rolo.grpc import GrpcRequest, StatusCode
from rolo.grpc.protocol import encode_message
from rolo.routing import handler_dispatcher
from rolo.serving.twisted import TwistedGateway
from rolo.serving.twisted_grpc_proxy import GrpcStreamProxy
from rolo.testing.pytest import get_random_tcp_port

from .test_twisted_grpc import RawH2Client

UNLIMITED = [
    ("grpc.max_receive_message_length", -1),
    ("grpc.max_send_message_length", -1),
]


class UpstreamServicer:
    """A grpcio upstream that records what it saw."""

    def __init__(self):
        self.cancelled = threading.Event()
        self.release = threading.Event()
        self.metadata = {}
        self.time_remaining = None
        self.peers = []
        self.lock = threading.Lock()

    def unary(self, request, context):
        self.metadata = dict(context.invocation_metadata())
        self.time_remaining = context.time_remaining()
        context.send_initial_metadata([("x-initial", "from upstream")])
        context.set_trailing_metadata([("x-trailing-bin", b"\x00\x01")])
        return request[::-1]

    def server_streaming(self, request, context):
        context.add_callback(self.cancelled.set)
        for _ in range(int(request)):
            yield b"x" * 1024
        # an endless stream, until the client cancels
        while context.is_active():
            yield b"y" * 1024

    def download(self, request, context):
        yield b"d" * int(request)

    def client_streaming(self, request_iterator, context):
        return b",".join(str(len(m)).encode() for m in request_iterator)

    def bidi(self, request_iterator, context):
        for message in request_iterator:
            yield message

    def abort(self, request, context):
        context.abort(grpc.StatusCode.NOT_FOUND, "no such thing")

    def wait(self, request, context):
        with self.lock:
            self.peers.append(context.peer())
        self.release.wait(10)
        return context.peer().encode()


@pytest.fixture
def grpcio_upstream():
    servers = []

    def _start(options: list[tuple] = None) -> tuple[str, UpstreamServicer]:
        servicer = UpstreamServicer()
        server = grpc.server(
            ThreadPoolExecutor(max_workers=20), options=UNLIMITED + (options or [])
        )
        handlers = {
            "Unary": grpc.unary_unary_rpc_method_handler(servicer.unary),
            "ServerStreaming": grpc.unary_stream_rpc_method_handler(servicer.server_streaming),
            "Download": grpc.unary_stream_rpc_method_handler(servicer.download),
            "ClientStreaming": grpc.stream_unary_rpc_method_handler(servicer.client_streaming),
            "Bidi": grpc.stream_stream_rpc_method_handler(servicer.bidi),
            "Abort": grpc.unary_unary_rpc_method_handler(servicer.abort),
            "Wait": grpc.unary_unary_rpc_method_handler(servicer.wait),
        }
        server.add_generic_rpc_handlers(
            [grpc.method_handlers_generic_handler("test.Upstream", handlers)]
        )
        port = server.add_insecure_port("127.0.0.1:0")
        server.start()
        servers.append((server, servicer))
        return f"http://127.0.0.1:{port}", servicer

    yield _start

    for server, servicer in servers:
        servicer.release.set()
        server.stop(0)


@pytest.fixture
def serve_proxy(serve_twisted_tcp_server):
    """Serves a gateway that forwards all gRPC calls to the given upstream, and returns the server and the proxy."""
    proxies = []

    def _serve(upstream: str, on_done=None):
        proxy = GrpcStreamProxy(upstream, connect_timeout=2)
        proxies.append(proxy)
        router = Router(handler_dispatcher())

        @route("/<path:path>", methods=["GRPC"])
        def forward(request: GrpcRequest, path: str):
            if on_done:
                request.call.add_done_callback(on_done)
            proxy.forward(request)

        @route("/http", methods=["GET"])
        def http(request: Request):
            return "http"

        router.add([forward, http])
        site = TwistedGateway(Gateway(request_handlers=[RouterHandler(router)]), grpc=True)
        return serve_twisted_tcp_server(site), proxy

    yield _serve

    for _proxy in proxies:
        _proxy.close()


@pytest.fixture
def channel_to():
    channels = []

    def _channel(server, options: list[tuple] = None) -> grpc.Channel:
        channel = grpc.insecure_channel(
            f"127.0.0.1:{server.port}", options=UNLIMITED + (options or [])
        )
        channels.append(channel)
        return channel

    yield _channel

    for _channel in channels:
        _channel.close()


@pytest.fixture
def raw_client():
    clients = []

    def _connect(port: int) -> RawH2Client:
        client = RawH2Client(port)
        clients.append(client)
        return client

    yield _connect

    for _client in clients:
        _client.close()


def _wait(event: threading.Event, timeout: float = 5):
    assert event.wait(timeout), "timed out"


class TestStreamingModes:
    def test_unary(self, grpcio_upstream, serve_proxy, channel_to):
        upstream, servicer = grpcio_upstream()
        server, _ = serve_proxy(upstream)

        response, call = (
            channel_to(server)
            .unary_unary("/test.Upstream/Unary")
            .with_call(b"hello", timeout=5, metadata=[("x-custom", "value")])
        )

        assert response == b"olleh"
        assert ("x-initial", "from upstream") in [(m.key, m.value) for m in call.initial_metadata()]
        assert ("x-trailing-bin", b"\x00\x01") in [
            (m.key, m.value) for m in call.trailing_metadata()
        ]
        assert servicer.metadata["x-custom"] == "value"
        # the client's deadline reaches the upstream
        assert 0 < servicer.time_remaining <= 5

    def test_server_streaming_with_early_cancel(self, grpcio_upstream, serve_proxy, channel_to):
        """The client's cancellation reaches the upstream, which stops streaming."""
        upstream, servicer = grpcio_upstream()
        server, _ = serve_proxy(upstream)

        call = channel_to(server).unary_stream("/test.Upstream/ServerStreaming")(b"3", timeout=10)
        for _ in range(3):
            assert next(call) == b"x" * 1024
        call.cancel()

        _wait(servicer.cancelled)

    def test_client_streaming_large(self, grpcio_upstream, serve_proxy, channel_to):
        """No message size limits beyond HTTP/2: a 33 MiB message goes through."""
        upstream, _ = grpcio_upstream()
        server, _ = serve_proxy(upstream)
        messages = [b"a" * 10, b"b" * (33 * 1024 * 1024), b"c" * 100_000]

        response = channel_to(server).stream_unary("/test.Upstream/ClientStreaming")(
            iter(messages), timeout=60
        )

        assert response == b"10,34603008,100000"

    def test_server_streaming_large(self, grpcio_upstream, serve_proxy, channel_to):
        upstream, _ = grpcio_upstream()
        server, _ = serve_proxy(upstream)

        responses = list(
            channel_to(server).unary_stream("/test.Upstream/Download")(
                str(33 * 1024 * 1024).encode(), timeout=60
            )
        )

        assert [len(r) for r in responses] == [33 * 1024 * 1024]

    def test_bidi(self, grpcio_upstream, serve_proxy, channel_to):
        upstream, _ = grpcio_upstream()
        server, _ = serve_proxy(upstream)
        received = threading.Event()

        def requests():
            for message in [b"one", b"two", b"x" * 200_000]:
                received.clear()
                yield message
                _wait(received)

        responses = []
        for response in channel_to(server).stream_stream("/test.Upstream/Bidi")(
            requests(), timeout=10
        ):
            responses.append(response)
            received.set()

        assert responses == [b"one", b"two", b"x" * 200_000]

    def test_status_and_outcome(self, grpcio_upstream, serve_proxy, channel_to):
        upstream, _ = grpcio_upstream()
        outcomes = []
        done = threading.Event()

        def on_done(call):
            outcomes.append((call.code, call.details, call.stream.reset_code))
            done.set()

        server, _ = serve_proxy(upstream, on_done=on_done)

        with pytest.raises(grpc.RpcError) as e:
            channel_to(server).unary_unary("/test.Upstream/Abort")(b"", timeout=5)

        assert e.value.code() == grpc.StatusCode.NOT_FOUND
        assert e.value.details() == "no such thing"
        _wait(done)
        assert outcomes == [(StatusCode.NOT_FOUND, "no such thing", None)]


class TestVerbatim:
    def test_same_frames_as_direct(self, grpcio_upstream, serve_proxy, raw_client):
        """The client sees exactly what the upstream sends, through the proxy and directly."""
        upstream, _ = grpcio_upstream()
        server, _ = serve_proxy(upstream)
        upstream_port = int(upstream.rpartition(":")[2])

        def call(port: int):
            client = raw_client(port)
            stream_id = client.start(b"/test.Upstream/Unary", [(b"grpc-timeout", b"5S")])
            client.send(stream_id, encode_message(b"hello"), end_stream=True)
            response = client.response(stream_id)
            return response.headers, response.data, response.trailers

        direct, proxied = call(upstream_port), call(server.port)

        assert proxied == direct
        assert proxied[1] == encode_message(b"olleh")

    def test_custom_spellings(self, serve_twisted_tcp_server, serve_proxy, raw_client):
        """Headers the upstream spells its own way, and request headers, are forwarded byte for byte."""
        seen = {}
        router = Router(handler_dispatcher())

        @route("/test.Custom/Headers", methods=["GRPC"])
        def headers(request: GrpcRequest):
            stream = request.grpc_stream
            seen["headers"] = stream.headers
            while stream.receive() is not None:
                pass
            stream.send_headers(
                [
                    (b":status", b"200"),
                    (b"content-type", b"application/grpc"),
                    (b"grpc-accept-encoding", b"identity, deflate, gzip"),
                    (b"date", b"Mon, 07 Dec 2026 10:00:00 GMT"),
                    (b"alt-svc", b'h3=":443"; ma=2592000,h3-29=":443"; ma=2592000'),
                    (b"content-disposition", b"attachment"),
                ]
            )
            stream.send_data(encode_message(b"payload"))
            stream.send_trailers(
                [
                    (b"grpc-status", b"0"),
                    (b"grpc-status-details-bin", b"CAASBG5vbmU"),
                    (b"content-disposition", b"attachment"),
                ]
            )

        @route("/test.Custom/TrailersOnly", methods=["GRPC"])
        def trailers_only(request: GrpcRequest):
            request.grpc_stream.send_trailers(
                [
                    (b":status", b"200"),
                    (b"content-type", b"application/grpc"),
                    (b"grpc-status", b"5"),
                    (b"grpc-message", b"Secret%20not%20found"),
                    (b"content-length", b"0"),
                    (b"content-disposition", b"attachment"),
                ]
            )

        router.add([headers, trailers_only])
        upstream = serve_twisted_tcp_server(
            TwistedGateway(Gateway(request_handlers=[RouterHandler(router)]), grpc=True)
        )
        server, _ = serve_proxy(f"http://127.0.0.1:{upstream.port}")
        client = raw_client(server.port)

        request_headers = [
            (b":method", b"POST"),
            (b":scheme", b"http"),
            (b":path", b"/test.Custom/Headers"),
            (b":authority", b"secretmanager.gcp.localhost.localstack.cloud:4566"),
            (b"content-type", b"application/grpc"),
            (b"te", b"trailers"),
            (b"x-goog-request-params", b"parent=projects%2Fp"),
            (b"authorization", b"Bearer token"),
            (b"grpc-timeout", b"9999999u"),
            (b"user-agent", b"grpc-go/1.70.0"),
        ]
        stream_id = client.conn.get_next_available_stream_id()
        client.conn.send_headers(stream_id, request_headers)
        client.send(stream_id, encode_message(b"request"), end_stream=True)
        response = client.response(stream_id)

        assert seen["headers"] == request_headers
        assert response.headers == [
            (b":status", b"200"),
            (b"content-type", b"application/grpc"),
            (b"grpc-accept-encoding", b"identity, deflate, gzip"),
            (b"date", b"Mon, 07 Dec 2026 10:00:00 GMT"),
            (b"alt-svc", b'h3=":443"; ma=2592000,h3-29=":443"; ma=2592000'),
            (b"content-disposition", b"attachment"),
        ]
        assert response.data == encode_message(b"payload")
        assert response.trailers == [
            (b"grpc-status", b"0"),
            (b"grpc-status-details-bin", b"CAASBG5vbmU"),
            (b"content-disposition", b"attachment"),
        ]

        stream_id = client.start(b"/test.Custom/TrailersOnly", end_stream=True)
        response = client.response(stream_id)

        assert response.headers == [
            (b":status", b"200"),
            (b"content-type", b"application/grpc"),
            (b"grpc-status", b"5"),
            (b"grpc-message", b"Secret%20not%20found"),
            (b"content-length", b"0"),
            (b"content-disposition", b"attachment"),
        ]
        assert response.trailers is None
        assert response.data == b""

    def test_upstream_reset_is_forwarded(self, serve_twisted_tcp_server, serve_proxy, raw_client):
        router = Router(handler_dispatcher())

        @route("/test.Reset/Reset", methods=["GRPC"])
        def reset(request: GrpcRequest):
            request.grpc_stream.send_headers([(b":status", b"200")])
            request.grpc_stream.reset(0x7)  # REFUSED_STREAM

        router.add(reset)
        upstream = serve_twisted_tcp_server(
            TwistedGateway(Gateway(request_handlers=[RouterHandler(router)]), grpc=True)
        )
        server, _ = serve_proxy(f"http://127.0.0.1:{upstream.port}")
        client = raw_client(server.port)

        stream_id = client.start(b"/test.Reset/Reset", end_stream=True)
        response = client.response(stream_id)

        assert response.headers == [(b":status", b"200")]
        assert response.reset == 0x7


class FakeUpstream:
    """An HTTP/2 server that closes the connection when a request arrives, before or after the response headers."""

    def __init__(self, send_headers: bool):
        self.send_headers = send_headers
        self.port = get_random_tcp_port()
        self.sock = socket.create_server(("127.0.0.1", self.port))
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        while True:
            try:
                connection, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(connection,), daemon=True).start()

    def _handle(self, sock: socket.socket):
        conn = h2.connection.H2Connection(
            h2.config.H2Configuration(client_side=False, header_encoding=None)
        )
        conn.initiate_connection()
        sock.sendall(conn.data_to_send())
        with sock:
            while data := sock.recv(65535):
                for event in conn.receive_data(data):
                    if isinstance(event, h2.events.RequestReceived):
                        if self.send_headers:
                            conn.send_headers(
                                event.stream_id,
                                [(b":status", b"200"), (b"content-type", b"application/grpc")],
                            )
                            sock.sendall(conn.data_to_send())
                            time.sleep(0.2)
                        return
                sock.sendall(conn.data_to_send())

    def close(self):
        self.sock.close()


class TestFailures:
    def test_upstream_unreachable(self, serve_proxy, channel_to):
        server, _ = serve_proxy(f"http://127.0.0.1:{get_random_tcp_port()}")

        with pytest.raises(grpc.RpcError) as e:
            channel_to(server).unary_unary("/test.Upstream/Unary")(b"", timeout=5)

        assert e.value.code() == grpc.StatusCode.UNAVAILABLE
        assert "unavailable" in e.value.details()

    @pytest.mark.parametrize(
        "send_headers, code",
        [(False, grpc.StatusCode.UNAVAILABLE), (True, grpc.StatusCode.CANCELLED)],
        ids=["before-headers", "after-headers"],
    )
    def test_upstream_connection_lost(self, serve_proxy, channel_to, send_headers, code):
        upstream = FakeUpstream(send_headers)
        try:
            server, _ = serve_proxy(f"http://127.0.0.1:{upstream.port}")

            with pytest.raises(grpc.RpcError) as e:
                channel_to(server).unary_unary("/test.Upstream/Unary")(b"", timeout=5)

            assert e.value.code() == code
        finally:
            upstream.close()


class TestConnections:
    def test_max_concurrent_streams(self, grpcio_upstream, serve_proxy, channel_to):
        """An upstream that allows one stream per connection gets a connection for each concurrent call."""
        upstream, servicer = grpcio_upstream([("grpc.max_concurrent_streams", 1)])
        server, _ = serve_proxy(upstream)
        channel = channel_to(server)

        futures = [
            channel.unary_unary("/test.Upstream/Wait").future(b"", timeout=10) for _ in range(3)
        ]
        deadline = time.monotonic() + 5
        while len(servicer.peers) < 3 and time.monotonic() < deadline:
            time.sleep(0.05)
        servicer.release.set()
        peers = {f.result() for f in futures}

        assert len(servicer.peers) == 3
        assert len(peers) == 3

    def test_forwarded_calls_hold_no_threads(self, grpcio_upstream, serve_proxy, channel_to):
        """More long-lived calls than the reactor's threadpool has threads, and regular requests still work."""
        upstream, servicer = grpcio_upstream()
        server, _ = serve_proxy(upstream)
        channel = channel_to(server)

        futures = [
            channel.unary_unary("/test.Upstream/Wait").future(b"", timeout=20) for _ in range(15)
        ]
        deadline = time.monotonic() + 10
        while len(servicer.peers) < 15 and time.monotonic() < deadline:
            time.sleep(0.05)
        assert len(servicer.peers) == 15

        with grpc.insecure_channel(f"127.0.0.1:{server.port}") as other:
            assert other.unary_unary("/test.Upstream/Unary")(b"abc", timeout=5) == b"cba"

        servicer.release.set()
        for future in futures:
            future.result()
