"""Tests for ``GrpcStreamProxy``, with grpcio clients and upstreams, and raw HTTP/2 where the tests compare frames."""

import contextlib
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import grpc
import h2.config
import h2.connection
import h2.errors
import h2.events
import h2.settings
import pytest
from hyperframe.frame import GoAwayFrame
from twisted.internet.error import ConnectionDone
from twisted.internet.task import Clock
from twisted.internet.testing import StringTransport
from twisted.python.failure import Failure

from rolo import Request, Router, route
from rolo.gateway import Gateway
from rolo.gateway.handlers import RouterHandler
from rolo.grpc import GrpcRequest, StatusCode
from rolo.grpc.protocol import encode_message
from rolo.routing import handler_dispatcher
from rolo.serving.twisted import TwistedGateway
from rolo.serving.twisted_grpc import DEFAULT_CONNECTION_WINDOW_SIZE, DEFAULT_STREAM_WINDOW_SIZE
from rolo.serving.twisted_grpc_proxy import (
    MAX_REPLAY_BYTES,
    MAX_REPLAYS,
    GrpcStreamProxy,
    _UpstreamConnection,
    _UpstreamPool,
)
from rolo.testing.pytest import get_random_tcp_port, poll_condition

from .test_twisted_grpc import (
    GRPCIO_TIMEOUT_ROUNDING,
    LARGE,
    ConnectionsGateway,
    RawH2Client,
    _wait_for_windows,
    _window_updates,
    set_estimate,
)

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

    def _serve(
        upstream: str,
        on_done=None,
        timeout: float = None,
        site_class: type[TwistedGateway] = TwistedGateway,
        **proxy_options,
    ):
        proxy = GrpcStreamProxy(upstream, connect_timeout=2, **proxy_options)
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
        site = site_class(Gateway(request_handlers=[RouterHandler(router)]), grpc=True)
        if timeout is not None:
            site.timeOut = timeout
        server = serve_twisted_tcp_server(site)
        server.site = site
        return server, proxy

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
        # the client's deadline reaches the upstream, which grpcio rounded up when it encoded it
        assert 0 < servicer.time_remaining <= 5 * GRPCIO_TIMEOUT_ROUNDING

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

    def test_silent_bidi_survives_idle_timeout(self, grpcio_upstream, serve_proxy, channel_to):
        """A forwarded stream that stays silent for longer than the site's idle timeout stays open."""
        upstream, _ = grpcio_upstream()
        server, _ = serve_proxy(upstream, timeout=1)
        echoed = threading.Event()

        def requests():
            yield b"one"
            _wait(echoed)
            time.sleep(3)
            yield b"two"

        responses = []
        for response in channel_to(server).stream_stream("/test.Upstream/Bidi")(
            requests(), timeout=10
        ):
            responses.append(response)
            echoed.set()

        assert responses == [b"one", b"two"]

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

    def test_forward_after_close(self, scripted_upstream, serve_proxy, channel_to):
        """A call forwarded after the proxy was closed fails, without a connection to the upstream."""
        upstream = scripted_upstream(lambda *args: None)
        server, proxy = serve_proxy(f"http://127.0.0.1:{upstream.port}")
        proxy.close()

        with pytest.raises(grpc.RpcError) as e:
            channel_to(server).unary_unary("/test.Upstream/Unary")(b"", timeout=5)

        assert e.value.code() == grpc.StatusCode.UNAVAILABLE
        assert e.value.details() == "Proxy closed"
        assert upstream.connections == 0


class TestConnections:
    def test_connection_made_after_close(self):
        """A connection to the upstream that was still being established when the proxy was closed has no
        transport to close yet, so it closes itself once it's made."""
        pool = _UpstreamPool("127.0.0.1", 1, Clock(), connectTimeout=1)
        connection = _UpstreamConnection(pool)
        pool.connecting.append(connection)
        pool.close()
        transport = StringTransport()

        connection.makeConnection(transport)

        assert transport.disconnecting
        assert transport.value() == b""
        connection.connectionLost(Failure(ConnectionDone()))
        assert pool.connecting == []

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


class ScriptedUpstream:
    """
    An HTTP/2 server for scenarios grpcio can't produce. ``on_event(upstream, conn, sock, event)`` is called for each
    h2 event. ``goAway`` sends a GOAWAY frame without telling h2, which would refuse to send anything after it. The
    server acknowledges the data it receives as it arrives, unless ``acknowledge`` is turned off.
    """

    def __init__(self, on_event, settings: dict = None):
        self.on_event = on_event
        self.settings = settings
        self.acknowledge = True
        self.port = get_random_tcp_port()
        self.sock = socket.create_server(("127.0.0.1", self.port), backlog=100)
        self.connections = 0
        self.closed_connections = 0
        self.events = []
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                connection, _ = self.sock.accept()
            except OSError:
                return
            self.connections += 1
            threading.Thread(target=self._handle, args=(connection,), daemon=True).start()

    def _handle(self, sock: socket.socket):
        conn = h2.connection.H2Connection(
            h2.config.H2Configuration(client_side=False, header_encoding=None)
        )
        if self.settings:
            conn.local_settings = h2.settings.Settings(client=False, initial_values=self.settings)
        conn.initiate_connection()
        sock.sendall(conn.data_to_send())
        with sock:
            try:
                while data := sock.recv(65535):
                    for event in conn.receive_data(data):
                        self.events.append(event)
                        if isinstance(event, h2.events.DataReceived) and self.acknowledge:
                            conn.acknowledge_received_data(
                                event.flow_controlled_length, event.stream_id
                            )
                        self.on_event(self, conn, sock, event)
                    sock.sendall(conn.data_to_send())
            except OSError:
                pass
        self.closed_connections += 1

    @staticmethod
    def goAway(sock: socket.socket, last_stream_id: int):
        frame = GoAwayFrame(0)
        frame.last_stream_id = last_stream_id
        frame.error_code = 0
        sock.sendall(frame.serialize())

    def close(self):
        self.sock.close()


GRPC_RESPONSE_HEADERS = [(b":status", b"200"), (b"content-type", b"application/grpc")]


@pytest.fixture
def scripted_upstream():
    upstreams = []

    def _start(on_event, settings: dict = None) -> ScriptedUpstream:
        upstream = ScriptedUpstream(on_event, settings)
        upstreams.append(upstream)
        return upstream

    yield _start

    for _upstream in upstreams:
        _upstream.close()


def _ping(client: RawH2Client) -> bool:
    """Whether the server answers a PING, which tells the connection is still alive."""
    client.conn.ping(b"12345678")
    client._flush()
    end = time.monotonic() + 3
    while time.monotonic() < end:
        try:
            client.read(1)
        except (ConnectionError, OSError):
            return False
        if any(isinstance(e, h2.events.PingAckReceived) for e in client.events[0]):
            return True
    return False


class TestUpstreamBehaviour:
    def test_response_without_trailers_while_client_streams(
        self, scripted_upstream, serve_proxy, raw_client
    ):
        """The upstream ends its response without trailers while the client keeps sending: the client's data
        still in flight must not break its connection."""

        def on_event(upstream, conn, sock, event):
            if isinstance(event, h2.events.RequestReceived):
                conn.send_headers(event.stream_id, GRPC_RESPONSE_HEADERS)
                conn.send_data(event.stream_id, encode_message(b"bye"), end_stream=True)

        upstream = scripted_upstream(on_event)
        server, _ = serve_proxy(f"http://127.0.0.1:{upstream.port}")
        client = raw_client(server.port)

        stream_id = client.start(b"/test.Scripted/ClientStreaming")
        client.send(stream_id, encode_message(b"one"))
        time.sleep(0.3)
        # the client hasn't read the end of the response yet, so it still sends
        client.send(stream_id, encode_message(b"two"))
        response = client.response(stream_id)

        assert response.data == encode_message(b"bye")
        assert any(isinstance(e, h2.events.StreamEnded) for e in response.events)
        assert _ping(client)

    def test_goaway_lets_calls_in_flight_finish(self, scripted_upstream, serve_proxy, raw_client):
        """A graceful GOAWAY lets the calls in flight finish on the connection, and new calls get a new one."""

        went_away = []

        def on_event(upstream, conn, sock, event):
            if isinstance(event, h2.events.StreamEnded) and not went_away:
                # the first call, on the first connection
                went_away.append(True)
                conn.send_headers(1, GRPC_RESPONSE_HEADERS)
                sock.sendall(conn.data_to_send())
                upstream.goAway(sock, last_stream_id=1)
                time.sleep(0.2)
                conn.send_data(1, encode_message(b"result"))
                conn.send_headers(1, [(b"grpc-status", b"0")], end_stream=True)
            elif isinstance(event, h2.events.StreamEnded):
                conn.send_headers(event.stream_id, GRPC_RESPONSE_HEADERS)
                conn.send_headers(event.stream_id, [(b"grpc-status", b"0")], end_stream=True)

        upstream = scripted_upstream(on_event)
        server, _ = serve_proxy(f"http://127.0.0.1:{upstream.port}")
        client = raw_client(server.port)

        stream_id = client.start(b"/test.Scripted/Unary")
        client.send(stream_id, encode_message(b"request"), end_stream=True)
        response = client.response(stream_id)

        assert response.data == encode_message(b"result")
        assert response.trailers == [(b"grpc-status", b"0")]

        stream_id = client.start(b"/test.Scripted/Unary")
        client.send(stream_id, encode_message(b"request"), end_stream=True)
        response = client.response(stream_id)

        assert response.trailers == [(b"grpc-status", b"0")]
        assert upstream.connections == 2
        # the proxy closed the connection that went away once its last call finished
        deadline = time.monotonic() + 3
        while upstream.closed_connections < 1 and time.monotonic() < deadline:
            time.sleep(0.05)
        assert upstream.closed_connections == 1
        assert _ping(client)

    @pytest.mark.parametrize("goaway", [False, True], ids=["open", "draining"])
    def test_close_resets_calls_in_flight(self, scripted_upstream, serve_proxy, raw_client, goaway):
        """Closing the proxy resets the calls it forwards, also those that still finish on a connection the upstream
        sent a GOAWAY on."""

        def on_event(upstream, conn, sock, event):
            if isinstance(event, h2.events.RequestReceived):
                if goaway:
                    # twice, like grpc-go's graceful shutdown, and before the response headers, so the proxy has
                    # handled them once the client has the headers
                    upstream.goAway(sock, last_stream_id=event.stream_id)
                    upstream.goAway(sock, last_stream_id=event.stream_id)
                conn.send_headers(event.stream_id, GRPC_RESPONSE_HEADERS)

        upstream = scripted_upstream(on_event)
        server, proxy = serve_proxy(f"http://127.0.0.1:{upstream.port}")
        client = raw_client(server.port)

        stream_id = client.start(b"/test.Scripted/Long")
        client.send(stream_id, encode_message(b"request"))
        deadline = time.monotonic() + 5
        while not any(isinstance(e, h2.events.ResponseReceived) for e in client.events[stream_id]):
            assert time.monotonic() < deadline, "no response headers"
            client.read(1)
        proxy.close()

        response = client.response(stream_id)
        assert response.reset == h2.errors.ErrorCodes.CANCEL
        deadline = time.monotonic() + 3
        while upstream.closed_connections < 1 and time.monotonic() < deadline:
            time.sleep(0.05)
        assert upstream.closed_connections == 1
        assert _ping(client)

    def test_client_data_after_goaway(self, scripted_upstream, serve_proxy, raw_client):
        received = []

        def on_event(upstream, conn, sock, event):
            if isinstance(event, h2.events.RequestReceived):
                conn.send_headers(event.stream_id, GRPC_RESPONSE_HEADERS)
                sock.sendall(conn.data_to_send())
                upstream.goAway(sock, last_stream_id=event.stream_id)
            elif isinstance(event, h2.events.DataReceived):
                received.append(event.data)
            elif isinstance(event, h2.events.StreamEnded):
                conn.send_headers(event.stream_id, [(b"grpc-status", b"0")], end_stream=True)

        upstream = scripted_upstream(on_event)
        server, _ = serve_proxy(f"http://127.0.0.1:{upstream.port}")
        client = raw_client(server.port)

        stream_id = client.start(b"/test.Scripted/ClientStreaming")
        client.send(stream_id, encode_message(b"one"))
        time.sleep(0.3)
        client.send(stream_id, encode_message(b"two"), end_stream=True)
        response = client.response(stream_id)

        assert response.trailers == [(b"grpc-status", b"0")]
        assert b"".join(received) == encode_message(b"one") + encode_message(b"two")
        assert _ping(client)

    def test_upstream_accepting_no_streams(self, scripted_upstream, serve_proxy, raw_client):
        upstream = scripted_upstream(
            lambda *args: None, {h2.settings.SettingCodes.MAX_CONCURRENT_STREAMS: 0}
        )
        server, _ = serve_proxy(f"http://127.0.0.1:{upstream.port}")
        client = raw_client(server.port)

        stream_id = client.start(b"/test.Scripted/Unary", end_stream=True)
        response = client.response(stream_id)

        assert (b"grpc-status", b"14") in response.headers
        time.sleep(0.5)
        assert upstream.connections == 1

    def test_no_error_reset_after_upstream_trailers(
        self, scripted_upstream, serve_proxy, raw_client
    ):
        """When the upstream ends the call before the client ended the request, the proxy ends the upstream stream
        with NO_ERROR, not as cancelled."""

        def on_event(upstream, conn, sock, event):
            if isinstance(event, h2.events.RequestReceived):
                conn.send_headers(event.stream_id, GRPC_RESPONSE_HEADERS)
                conn.send_headers(event.stream_id, [(b"grpc-status", b"0")], end_stream=True)

        upstream = scripted_upstream(on_event)
        server, _ = serve_proxy(f"http://127.0.0.1:{upstream.port}")
        client = raw_client(server.port)

        stream_id = client.start(b"/test.Scripted/ClientStreaming")
        client.send(stream_id, encode_message(b"one"))
        response = client.response(stream_id)
        time.sleep(0.3)

        assert response.trailers == [(b"grpc-status", b"0")]
        resets = [e.error_code for e in upstream.events if isinstance(e, h2.events.StreamReset)]
        assert resets == [0]

    def test_client_reset_code_is_forwarded(self, scripted_upstream, serve_proxy, raw_client):
        reset = threading.Event()

        def on_event(upstream, conn, sock, event):
            if isinstance(event, h2.events.RequestReceived):
                conn.send_headers(event.stream_id, GRPC_RESPONSE_HEADERS)
            elif isinstance(event, h2.events.StreamReset):
                reset.set()

        upstream = scripted_upstream(on_event)
        server, _ = serve_proxy(f"http://127.0.0.1:{upstream.port}")
        client = raw_client(server.port)

        stream_id = client.start(b"/test.Scripted/Bidi")
        while not any(isinstance(e, h2.events.ResponseReceived) for e in client.events[stream_id]):
            client.read()
        client.conn.reset_stream(stream_id, error_code=0x5)
        client._flush()

        _wait(reset)
        resets = [e.error_code for e in upstream.events if isinstance(e, h2.events.StreamReset)]
        assert resets == [0x5]


def _refuse(upstream: ScriptedUpstream, conn, sock, stream_id: int, refusal: str):
    """Refuses the call on the stream: with a GOAWAY that leaves out the stream, or a REFUSED_STREAM reset."""
    # what h2 queued goes out first, like the WINDOW_UPDATE frames for the data received so far
    sock.sendall(conn.data_to_send())
    if refusal == "goaway":
        # the client stream before, if any
        upstream.goAway(sock, last_stream_id=max(0, stream_id - 2))
    else:
        conn.reset_stream(stream_id, h2.errors.ErrorCodes.REFUSED_STREAM)


class TestRefusedCalls:
    """A call the upstream refused without processing it is safe to replay (RFC 9113, section 8.7)."""

    @pytest.mark.parametrize("refusal", ["goaway", "refused-stream"])
    def test_refused_call_is_replayed(self, scripted_upstream, serve_proxy, raw_client, refusal):
        refused = set()
        received = {}

        def on_event(upstream, conn, sock, event):
            key = (id(conn), getattr(event, "stream_id", None))
            if isinstance(event, h2.events.DataReceived):
                received[key] = received.get(key, b"") + event.data
            elif isinstance(event, h2.events.StreamEnded):
                if not refused:
                    # the first attempt, after the upstream received the whole request
                    refused.add(key)
                    _refuse(upstream, conn, sock, event.stream_id, refusal)
                elif key not in refused:
                    conn.send_headers(event.stream_id, GRPC_RESPONSE_HEADERS)
                    conn.send_data(event.stream_id, received[key])
                    conn.send_headers(event.stream_id, [(b"grpc-status", b"0")], end_stream=True)

        upstream = scripted_upstream(on_event)
        server, _ = serve_proxy(f"http://127.0.0.1:{upstream.port}")
        client = raw_client(server.port)

        stream_id = client.start(b"/test.Scripted/Unary")
        client.send(stream_id, encode_message(b"request"), end_stream=True)
        response = client.response(stream_id)

        # the upstream echoes the request it got on the second attempt
        assert response.data == encode_message(b"request")
        assert response.trailers == [(b"grpc-status", b"0")]
        # a GOAWAY replays the call on a new connection, a REFUSED_STREAM reset on the same one
        assert upstream.connections == (2 if refusal == "goaway" else 1)
        assert _ping(client)

    def test_client_data_after_refusal(self, scripted_upstream, serve_proxy, raw_client):
        """The data the client sends after the upstream refused the call follows the data sent before."""
        refused = set()
        received = {}

        def on_event(upstream, conn, sock, event):
            key = (id(conn), getattr(event, "stream_id", None))
            if isinstance(event, h2.events.DataReceived):
                if not refused:
                    refused.add(key)
                    _refuse(upstream, conn, sock, event.stream_id, "goaway")
                elif key not in refused:
                    received[key] = received.get(key, b"") + event.data
            elif isinstance(event, h2.events.StreamEnded) and key not in refused:
                conn.send_headers(event.stream_id, GRPC_RESPONSE_HEADERS)
                conn.send_data(event.stream_id, received[key])
                conn.send_headers(event.stream_id, [(b"grpc-status", b"0")], end_stream=True)

        upstream = scripted_upstream(on_event)
        server, _ = serve_proxy(f"http://127.0.0.1:{upstream.port}")
        client = raw_client(server.port)

        stream_id = client.start(b"/test.Scripted/ClientStreaming")
        client.send(stream_id, encode_message(b"one"))
        # the proxy connects again to replay the call
        deadline = time.monotonic() + 5
        while upstream.connections < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        client.send(stream_id, encode_message(b"two"), end_stream=True)
        response = client.response(stream_id)

        assert response.data == encode_message(b"one") + encode_message(b"two")
        assert response.trailers == [(b"grpc-status", b"0")]

    def test_refused_while_the_request_waits_for_the_window(
        self, scripted_upstream, serve_proxy, raw_client
    ):
        """The upstream opens the connection's window and refuses the call at once, while the rest of the request
        waits for the connection's window: the proxy tries to send it on the stream h2 already closed, before it sees
        the reset, and keeps it for the replay."""
        refused = set()
        received = {}

        def on_event(upstream, conn, sock, event):
            key = (id(conn), getattr(event, "stream_id", None))
            if isinstance(event, h2.events.DataReceived):
                received[key] = received.get(key, b"") + event.data
                if not refused and len(received[key]) == 65535:
                    # the connection's window is used up, the stream's isn't. both frames go out together
                    refused.add(key)
                    conn.increment_flow_control_window(1024 * 1024)
                    conn.reset_stream(event.stream_id, h2.errors.ErrorCodes.REFUSED_STREAM)
                    upstream.acknowledge = True
            elif isinstance(event, h2.events.StreamEnded) and key not in refused:
                conn.send_headers(event.stream_id, GRPC_RESPONSE_HEADERS)
                conn.send_data(event.stream_id, encode_message(str(len(received[key])).encode()))
                conn.send_headers(event.stream_id, [(b"grpc-status", b"0")], end_stream=True)

        upstream = scripted_upstream(
            on_event, settings={h2.settings.SettingCodes.INITIAL_WINDOW_SIZE: 1024 * 1024}
        )
        upstream.acknowledge = False
        server, _ = serve_proxy(f"http://127.0.0.1:{upstream.port}")
        client = raw_client(server.port)
        # the client sends the whole request at once, so the rest is queued in the proxy when the upstream refuses
        _wait_for_windows(client)
        request = encode_message(b"x" * 100_000)

        stream_id = client.start(b"/test.Scripted/Unary")
        client.send(stream_id, request, end_stream=True)
        response = client.response(stream_id)

        # the upstream got the whole request on the second attempt
        assert response.data == encode_message(str(len(request)).encode())
        assert response.trailers == [(b"grpc-status", b"0")]

    def test_not_replayed_after_response_headers(self, scripted_upstream, serve_proxy, raw_client):
        def on_event(upstream, conn, sock, event):
            if isinstance(event, h2.events.StreamEnded):
                conn.send_headers(event.stream_id, GRPC_RESPONSE_HEADERS)
                _refuse(upstream, conn, sock, event.stream_id, "goaway")

        upstream = scripted_upstream(on_event)
        server, _ = serve_proxy(f"http://127.0.0.1:{upstream.port}")
        client = raw_client(server.port)

        stream_id = client.start(b"/test.Scripted/Unary")
        client.send(stream_id, encode_message(b"request"), end_stream=True)
        response = client.response(stream_id)

        assert (b":status", b"200") in response.headers
        assert response.reset == h2.errors.ErrorCodes.CANCEL
        assert upstream.connections == 1

    @pytest.mark.parametrize("refusal", ["goaway", "refused-stream"])
    def test_replays_are_limited(self, scripted_upstream, serve_proxy, raw_client, refusal):
        def on_event(upstream, conn, sock, event):
            if isinstance(event, h2.events.StreamEnded):
                _refuse(upstream, conn, sock, event.stream_id, refusal)

        upstream = scripted_upstream(on_event)
        server, _ = serve_proxy(f"http://127.0.0.1:{upstream.port}")
        client = raw_client(server.port)

        stream_id = client.start(b"/test.Scripted/Unary")
        client.send(stream_id, encode_message(b"request"), end_stream=True)
        response = client.response(stream_id)

        attempts = [e for e in upstream.events if isinstance(e, h2.events.RequestReceived)]
        assert len(attempts) == 1 + MAX_REPLAYS
        if refusal == "goaway":
            assert (b"grpc-status", str(StatusCode.UNAVAILABLE.value).encode()) in response.headers
            assert upstream.connections == 1 + MAX_REPLAYS
        else:
            # the REFUSED_STREAM reset is forwarded, like any other reset
            assert response.reset == h2.errors.ErrorCodes.REFUSED_STREAM
            assert upstream.connections == 1

    def test_not_replayed_with_too_much_data(self, scripted_upstream, serve_proxy, raw_client):
        """The proxy keeps at most MAX_REPLAY_BYTES of a call's request data to replay it."""

        def on_event(upstream, conn, sock, event):
            if isinstance(event, h2.events.StreamEnded):
                _refuse(upstream, conn, sock, event.stream_id, "goaway")

        # a stream window large enough that the upstream doesn't open it for the request
        upstream = scripted_upstream(
            on_event, settings={h2.settings.SettingCodes.INITIAL_WINDOW_SIZE: 4 * MAX_REPLAY_BYTES}
        )
        server, _ = serve_proxy(f"http://127.0.0.1:{upstream.port}")
        client = raw_client(server.port)

        stream_id = client.start(b"/test.Scripted/Unary")
        client.send(stream_id, encode_message(b"x" * MAX_REPLAY_BYTES), end_stream=True, timeout=10)
        response = client.response(stream_id)

        assert (b"grpc-status", str(StatusCode.UNAVAILABLE.value).encode()) in response.headers
        assert upstream.connections == 1

    def test_not_replayed_after_the_upstream_opened_the_window(
        self, scripted_upstream, serve_proxy, raw_client
    ):
        """An upstream that opened the stream's window consumed the call's data, so the proxy no longer keeps it."""

        def on_event(upstream, conn, sock, event):
            if isinstance(event, h2.events.StreamEnded):
                _refuse(upstream, conn, sock, event.stream_id, "goaway")

        upstream = scripted_upstream(on_event)
        server, _ = serve_proxy(f"http://127.0.0.1:{upstream.port}")
        client = raw_client(server.port)

        stream_id = client.start(b"/test.Scripted/Unary")
        # more than half of the upstream's 64 KiB window, which it opens again
        client.send(stream_id, encode_message(b"x" * 100_000), end_stream=True)
        response = client.response(stream_id)

        assert (b"grpc-status", str(StatusCode.UNAVAILABLE.value).encode()) in response.headers
        assert upstream.connections == 1


def _open_client_windows(client: RawH2Client, size: int):
    """Has a raw client receive with stream windows of ``size`` bytes, and a connection window twice as large."""
    client.conn.update_settings({h2.settings.SettingCodes.INITIAL_WINDOW_SIZE: size})
    client.conn.increment_flow_control_window(2 * size)
    client._flush()
    end = time.monotonic() + 5
    while not any(isinstance(e, h2.events.SettingsAcknowledged) for e in client.events[0]):
        client.read(max(0.01, end - time.monotonic()))


class TestUpstreamWindows:
    @pytest.mark.parametrize(
        "options, connection_window",
        [
            ({}, DEFAULT_CONNECTION_WINDOW_SIZE),
            ({"stream_window_size": 256 * 1024, "connection_window_size": 65535}, 65535),
        ],
        ids=["defaults", "configured"],
    )
    def test_receive_windows(
        self, scripted_upstream, serve_proxy, raw_client, options, connection_window
    ):
        """The connections to the upstream receive like the connections that serve gRPC: every stream starts with
        HTTP/2's default window, and the connection's window is opened with a WINDOW_UPDATE frame."""

        def on_event(upstream, conn, sock, event):
            if isinstance(event, h2.events.RequestReceived):
                conn.send_headers(event.stream_id, GRPC_RESPONSE_HEADERS)
                conn.send_headers(event.stream_id, [(b"grpc-status", b"0")], end_stream=True)

        upstream = scripted_upstream(on_event)
        server, _ = serve_proxy(f"http://127.0.0.1:{upstream.port}", **options)
        client = raw_client(server.port)

        stream_id = client.start(b"/test.Scripted/Unary", end_stream=True)
        response = client.response(stream_id)

        assert response.trailers == [(b"grpc-status", b"0")]
        settings = [e for e in upstream.events if isinstance(e, h2.events.RemoteSettingsChanged)]
        initial_window = settings[0].changed_settings.get(
            h2.settings.SettingCodes.INITIAL_WINDOW_SIZE
        )
        assert (initial_window.new_value if initial_window else 65535) == 65535
        updates = [
            e.delta
            for e in upstream.events
            if isinstance(e, h2.events.WindowUpdated) and e.stream_id == 0
        ]
        assert 65535 + sum(updates) == connection_window

    @staticmethod
    def _responding_upstream(scripted_upstream, proxy: list, size: int):
        """An upstream that responds to a call with ``size`` bytes, as fast as the proxy's window allows, with the
        estimate of the bandwidth-delay product of the proxy's connection to it at the limit. It records how much
        it sent, and the sizes of the call's window in the proxy whenever the proxy opened it."""
        state = {"stream": None, "sent": 0, "ended": False, "windows": []}

        def send(conn):
            stream_id = state["stream"]
            if stream_id is None or state["ended"]:
                return
            call = proxy[0]._pool.connections[0].calls.get(stream_id)
            if call is not None:
                state["windows"].append(call._window.size)
            while state["sent"] < size:
                window = min(
                    conn.local_flow_control_window(stream_id), conn.max_outbound_frame_size
                )
                if window <= 0:
                    return
                chunk = min(window, size - state["sent"])
                conn.send_data(stream_id, b"x" * chunk)
                state["sent"] += chunk
            conn.send_headers(stream_id, [(b"grpc-status", b"0")], end_stream=True)
            state["ended"] = True

        def on_event(upstream, conn, sock, event):
            if isinstance(event, h2.events.RequestReceived):
                set_estimate(proxy[0]._pool.connections[0].bdpEstimator, DEFAULT_STREAM_WINDOW_SIZE)
                state["stream"] = event.stream_id
                conn.send_headers(event.stream_id, GRPC_RESPONSE_HEADERS)
                send(conn)
            elif isinstance(event, h2.events.WindowUpdated):
                send(conn)

        return scripted_upstream(on_event), state

    @pytest.mark.parametrize(
        "client_window", [65535, DEFAULT_STREAM_WINDOW_SIZE], ids=["default", "large"]
    )
    def test_response_window_of_a_client_that_doesnt_read(
        self, scripted_upstream, serve_proxy, raw_client, client_window
    ):
        """The window of a call's response grows only by what the client acknowledged, even with the estimate of the
        connection to the upstream at the limit: a client that doesn't read gets no more than its own window, and the
        proxy holds no more than HTTP/2's default window of the response, also when the client's window is large."""
        proxy = []
        upstream, state = self._responding_upstream(scripted_upstream, proxy, 4 * LARGE)
        server, forwarder = serve_proxy(f"http://127.0.0.1:{upstream.port}")
        proxy.append(forwarder)
        client = raw_client(server.port)
        client.acknowledge = False
        if client_window > 65535:
            _open_client_windows(client, client_window)

        client.start(b"/test.Scripted/Download", end_stream=True)
        assert poll_condition(lambda: state["sent"] > 0, timeout=5)
        # wait until the upstream is held back
        sent = -1
        while sent != state["sent"]:
            sent = state["sent"]
            time.sleep(0.5)

        assert client_window < state["sent"] <= client_window + 65535
        call = forwarder._pool.connections[0].calls[1]
        assert call._window.size == 65535

    def test_response_window_of_a_client_that_enlarges_its_window(
        self, scripted_upstream, serve_proxy, raw_client
    ):
        """A client that doesn't read, but enlarges the window of its stream after it received data, can't be told
        from one that acknowledges that data: the window of the call's response may grow for it, depending on when
        the client enlarges its window, but never beyond the proxy's ``stream_window_size``, and the proxy holds no
        more than that window of the response."""
        enlargement = 512 * 1024
        proxy = []
        upstream, state = self._responding_upstream(scripted_upstream, proxy, 4 * LARGE)
        server, forwarder = serve_proxy(f"http://127.0.0.1:{upstream.port}")
        proxy.append(forwarder)
        client = raw_client(server.port)
        client.acknowledge = False
        # the connection's window never holds the response back
        client.conn.increment_flow_control_window(8 * LARGE)

        def received() -> int:
            """Reads until the proxy sends no more, returns how much of the response arrived."""
            with contextlib.suppress(TimeoutError):
                while True:
                    client.read(0.5)
            return sum(
                e.flow_controlled_length
                for e in client.events[stream_id]
                if isinstance(e, h2.events.DataReceived)
            )

        stream_id = client.start(b"/test.Scripted/Download", end_stream=True)
        assert poll_condition(lambda: state["sent"] > 0, timeout=5)
        assert received() == 65535
        call = forwarder._pool.connections[0].calls[1]
        assert call._window.size == 65535

        # more than twice the largest window, without reading anything
        steps = 5
        for _ in range(steps):
            client.conn.increment_flow_control_window(enlargement, stream_id)
            client._flush()
            arrived = received()

        assert arrived == 65535 + steps * enlargement
        assert 65535 <= call._window.size <= DEFAULT_STREAM_WINDOW_SIZE
        assert 0 < state["sent"] - arrived <= call._window.size

    def test_response_window_grows_while_the_client_keeps_up(
        self, scripted_upstream, serve_proxy, raw_client
    ):
        """The window of a call's response grows while the client takes the data as soon as it arrives, by what the
        client acknowledged, up to the estimate of the bandwidth-delay product of the connection to the upstream. The
        client receives with windows large enough for the whole response, so they don't hold the proxy back, and
        acknowledges every DATA frame once it read it, which is slower than the proxy forwards the data: the window
        grows as fast as the client reads, not as fast as the client's window takes the data."""
        proxy = []
        upstream, state = self._responding_upstream(scripted_upstream, proxy, LARGE)
        server, forwarder = serve_proxy(f"http://127.0.0.1:{upstream.port}")
        proxy.append(forwarder)
        client = raw_client(server.port)
        _open_client_windows(client, 2 * LARGE)
        client.acknowledge = "each"

        stream_id = client.start(b"/test.Scripted/Download", end_stream=True)
        response = client.response(stream_id, timeout=10)

        assert len(response.data) == LARGE
        assert response.trailers == [(b"grpc-status", b"0")]
        assert 4 * 65535 < max(state["windows"]) <= DEFAULT_STREAM_WINDOW_SIZE

    @pytest.mark.parametrize(
        "upstream_reads, upstream_window",
        [(False, 65535), (False, DEFAULT_STREAM_WINDOW_SIZE), (True, 65535)],
        ids=["stalled", "stalled-large-window", "reading"],
    )
    def test_request_window_grows_only_while_the_upstream_keeps_up(
        self, scripted_upstream, serve_proxy, raw_client, upstream_reads, upstream_window
    ):
        """The window of a call's request grows while the upstream takes the data as soon as it arrives, by what the
        upstream acknowledged, up to the estimate of the bandwidth-delay product of the client's connection. An
        upstream that doesn't read gets no more than its own window, so the client can send no more than that and
        HTTP/2's default window, also when the upstream's window is large."""

        def on_event(upstream, conn, sock, event):
            if isinstance(event, h2.events.RequestReceived) and upstream_window > 65535:
                conn.increment_flow_control_window(4 * upstream_window)
            elif isinstance(event, h2.events.StreamEnded):
                conn.send_headers(event.stream_id, GRPC_RESPONSE_HEADERS)
                conn.send_headers(event.stream_id, [(b"grpc-status", b"0")], end_stream=True)

        upstream = scripted_upstream(
            on_event, settings={h2.settings.SettingCodes.INITIAL_WINDOW_SIZE: upstream_window}
        )
        upstream.acknowledge = upstream_reads
        server, _ = serve_proxy(f"http://127.0.0.1:{upstream.port}", site_class=ConnectionsGateway)
        client = raw_client(server.port)
        _wait_for_windows(client)
        set_estimate(server.site.connections[0].conn.bdpEstimator, DEFAULT_STREAM_WINDOW_SIZE)
        stream_id = client.start(b"/test.Scripted/Upload")
        body = encode_message(b"x" * 4 * LARGE)

        if upstream_reads:
            client.send(stream_id, body, end_stream=True, timeout=10)
            assert client.response(stream_id, timeout=10).trailers == [(b"grpc-status", b"0")]
            assert max(_window_updates(client, stream_id)) > 65535
            return

        # send until the window stays closed
        sent = 0
        while True:
            window = min(
                client.conn.local_flow_control_window(stream_id),
                client.conn.max_outbound_frame_size,
            )
            if window > 0:
                client.conn.send_data(stream_id, body[sent : sent + window])
                client._flush()
                sent += window
                continue
            client._read_pending()
            if client.conn.local_flow_control_window(stream_id) <= 0:
                time.sleep(0.5)
                client._read_pending()
                if client.conn.local_flow_control_window(stream_id) <= 0:
                    break

        assert upstream_window < sent <= upstream_window + 65535
        assert server.site.connections[0].streams[stream_id]._window.size == 65535

    def test_connection_window_ack_threshold(self):
        """Like a connection that serves gRPC, the proxy opens the connection's window once a quarter of it arrived."""
        pool = _UpstreamPool(
            "127.0.0.1", 1, Clock(), connectTimeout=1, connectionWindowSize=8 * 1024 * 1024
        )

        assert _UpstreamConnection(pool).connectionWindowAckThreshold == 2 * 1024 * 1024

    @pytest.mark.parametrize("size", [65534, 2**31])
    def test_window_size_out_of_range(self, size):
        with pytest.raises(ValueError, match="stream_window_size"):
            GrpcStreamProxy("http://127.0.0.1:1", stream_window_size=size)
        with pytest.raises(ValueError, match="connection_window_size"):
            GrpcStreamProxy("http://127.0.0.1:1", connection_window_size=size)
